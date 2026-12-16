"""Persistent task, session, and preflight state for a single execution service."""

import json
import sqlite3
import time
import threading
from contextlib import contextmanager
from pathlib import Path

ACTIVE = ("queued", "running", "needs_attention")
_stores = {}
_stores_lock = threading.RLock()


def get_store(path):
    """Share repository initialization, keeping connections scoped per operation."""
    key = str(Path(path).resolve())
    with _stores_lock:
        if key not in _stores:
            _stores[key] = Store(key)
        return _stores[key]


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS device_plans (serial TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS equipment_records (
                    bucket TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(bucket, id)
                );
                CREATE TABLE IF NOT EXISTS equipment_planning (
                    id TEXT PRIMARY KEY, serial TEXT NOT NULL UNIQUE, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS install_profiles (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS device_plan_versions (revision TEXT PRIMARY KEY, serial TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, device TEXT NOT NULL, status TEXT NOT NULL,
                    data TEXT NOT NULL, created REAL NOT NULL, request_key TEXT UNIQUE NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_device ON tasks(device)
                    WHERE status IN ('queued','running','needs_attention');
                CREATE TABLE IF NOT EXISTS preflights (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, expires REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL,
                    request_key TEXT UNIQUE NOT NULL
                );
                CREATE TABLE IF NOT EXISTS installer_events (
                    task_id TEXT NOT NULL, attempt TEXT NOT NULL, stage TEXT NOT NULL,
                    payload TEXT NOT NULL, received REAL NOT NULL,
                    PRIMARY KEY (task_id,attempt,stage)
                );
                CREATE TABLE IF NOT EXISTS topology_layout (
                    id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS action_ledger (
                    id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL, task_id TEXT,
                    serial TEXT, action_type TEXT NOT NULL, purpose TEXT, state TEXT NOT NULL,
                    data TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS action_ledger_key ON action_ledger(idempotency_key);
                CREATE INDEX IF NOT EXISTS action_ledger_task ON action_ledger(task_id, action_type);
                CREATE INDEX IF NOT EXISTS action_ledger_state ON action_ledger(state);
                CREATE TABLE IF NOT EXISTS action_grants (
                    grant_id TEXT PRIMARY KEY, kind TEXT NOT NULL, task_id TEXT,
                    action_type TEXT NOT NULL, mode_revision TEXT, expires REAL NOT NULL,
                    max_uses INTEGER NOT NULL DEFAULT 1, uses INTEGER NOT NULL DEFAULT 0,
                    data TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS boot_claims (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, serial TEXT NOT NULL,
                    state TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL,
                    updated REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS boot_claims_serial ON boot_claims(serial, state);
                CREATE TABLE IF NOT EXISTS boot_tokens (
                    token_hash TEXT PRIMARY KEY, claim_id TEXT NOT NULL, task_id TEXT NOT NULL,
                    expires REAL NOT NULL, used REAL, data TEXT NOT NULL DEFAULT '{}'
                );
            """)
            db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version,applied) VALUES(1,?)",
                (time.time(),),
            )
            db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version,applied) VALUES(2,?)",
                (time.time(),),
            )
            # v3 is purely additive: action ledger/grants and HTTP boot claims/tokens.
            db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version,applied) VALUES(3,?)",
                (time.time(),),
            )

        Path(self.path).chmod(0o600)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def tasks(self):
        with self.db() as db:
            return [
                json.loads(x["data"])
                for x in db.execute("SELECT data FROM tasks ORDER BY created DESC LIMIT 100")
            ]

    def topology_layout(self):
        with self.db() as db:
            row = db.execute("SELECT data,updated FROM topology_layout WHERE id=1").fetchone()
            if not row:
                return {"racks": [], "updated_at": None}
            result = json.loads(row["data"])
            result["updated_at"] = row["updated"]
            return result

    def save_topology_layout(self, layout):
        saved = {"racks": layout["racks"]}
        updated = time.time()
        with self.db() as db:
            db.execute(
                """INSERT INTO topology_layout(id,data,updated) VALUES(1,?,?)
                          ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated=excluded.updated""",
                (json.dumps(saved, ensure_ascii=False), updated),
            )
        return {"racks": saved["racks"], "updated_at": updated}

    def get(self, task_id):
        with self.db() as db:
            row = db.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
            return json.loads(row["data"]) if row else None

    def save(self, data):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM tasks WHERE id=?", (data["id"],)).fetchone()
            if row:
                current = json.loads(row["data"])
                # Operator skips are monotonic and may arrive while a worker holds an older task.
                skips = current.get("acceptance_skips", {})
                if skips:
                    data["acceptance_skips"] = skips
                    if data.get("receipt"):
                        data["receipt"]["acceptance_skips"] = skips
                # Closing is also monotonic.  A running worker may hold an older
                # in-memory copy when the operator asks it to stop.
                saved_close = current.get("close_request")
                incoming_close = data.get("close_request")
                if saved_close and (
                    not incoming_close
                    or saved_close.get("at", 0) > incoming_close.get("at", 0)
                    or (
                        saved_close.get("at") == incoming_close.get("at")
                        and {"requested": 0, "closing": 1, "failed": 2, "completed": 2}.get(
                            saved_close.get("state"), 0
                        )
                        > {"requested": 0, "closing": 1, "failed": 2, "completed": 2}.get(
                            incoming_close.get("state"), 0
                        )
                    )
                ):
                    data["close_request"] = saved_close
            db.execute(
                "UPDATE tasks SET status=?,data=? WHERE id=?",
                (data["status"], json.dumps(data), data["id"]),
            )

    def active(self, device):
        with self.db() as db:
            row = db.execute(
                "SELECT data FROM tasks WHERE device=? AND status IN ('queued','running','needs_attention')",
                (device,),
            ).fetchone()
            return json.loads(row["data"]) if row else None

    def batch(self, key):
        with self.db() as db:
            row = db.execute(
                "SELECT data FROM batches WHERE id=? OR request_key=?", (key, key)
            ).fetchone()
            if not row:
                return None
            result = json.loads(row["data"])
            children = [
                json.loads(r["data"])
                for r in db.execute(
                    "SELECT data FROM tasks WHERE id IN ("
                    + ",".join("?" for _ in result["task_ids"])
                    + ")",
                    result["task_ids"],
                )
            ]
        by_id = {t["id"]: t for t in children}
        result["tasks"] = [by_id[k] for k in result["task_ids"]]
        result["counts"] = {
            status: sum(t["status"] == status for t in children)
            for status in ACTIVE + ("completed", "cancelled")
        }
        result["status"] = (
            "running"
            if result["counts"]["running"] or result["counts"]["queued"]
            else "needs_attention"
            if result["counts"]["needs_attention"]
            else "cancelled"
            if result["counts"]["cancelled"] and not result["counts"]["completed"]
            else "completed"
        )
        return result

    def batches(self):
        with self.db() as db:
            ids = [
                r["id"]
                for r in db.execute("SELECT id FROM batches ORDER BY created DESC LIMIT 100")
            ]
        return [self.batch(key) for key in ids]

    def queued(self):
        with self.db() as db:
            return [
                json.loads(r["data"])
                for r in db.execute(
                    "SELECT data FROM tasks WHERE status='queued' ORDER BY created,id"
                )
            ]

    def incomplete(self):
        with self.db() as db:
            return [
                json.loads(r["data"])
                for r in db.execute(
                    "SELECT data FROM tasks WHERE status IN ('queued','running','needs_attention')"
                )
            ]

    def claim_batch(self, check_id, batch, tasks, request_key, owner):
        """Persist every child and its reservations atomically before any remote action."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT id FROM batches WHERE request_key=?", (request_key,)
            ).fetchone()
            if existing:
                return existing["id"], False
            row = db.execute("SELECT * FROM preflights WHERE id=?", (check_id,)).fetchone()
            if not row or row["used"] or row["expires"] < time.time():
                raise ValueError("批量预检已失效，请重新检查。")
            check = json.loads(row["data"])
            if (
                check["owner"] != owner
                or not check["passed"]
                or check["mode"] != batch["mode"]
                or len(check["checks"]) != len(tasks)
            ):
                raise ValueError("批量预检与提交内容不匹配或存在阻断项。")
            try:
                for index, (candidate, task) in enumerate(zip(check["checks"], tasks)):
                    if any(
                        candidate[k] != task[k] for k in ("device", "hostname", "installation_plan")
                    ):
                        raise ValueError("逐机配置或规划在预检后发生变化。")
                    task["preflight"] = candidate
                    db.execute(
                        "INSERT INTO tasks VALUES (?,?,?,?,?,?)",
                        (
                            task["id"],
                            task["device"],
                            task["status"],
                            json.dumps(task),
                            time.time() + index / 1000,
                            request_key + ":" + str(index),
                        ),
                    )
                db.execute(
                    "INSERT INTO batches VALUES (?,?,?,?)",
                    (batch["id"], json.dumps(batch), time.time(), request_key),
                )
            except sqlite3.IntegrityError:
                raise ValueError("至少一台设备已有任务；本批未提交，请刷新。") from None
            db.execute("UPDATE preflights SET used=1 WHERE id=?", (check_id,))
            return batch["id"], True

    def preflight(self, key, data, lifetime=300):
        with self.db() as db:
            db.execute(
                "INSERT INTO preflights(id,data,expires) VALUES (?,?,?)",
                (key, json.dumps(data), time.time() + lifetime),
            )

    def claim(self, check_id, task, request_key):
        """Consume the check and claim a device in one transaction; duplicates do not reboot."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT data FROM tasks WHERE request_key=?", (request_key,)
            ).fetchone()
            if old:
                return json.loads(old["data"]), False
            row = db.execute("SELECT * FROM preflights WHERE id=?", (check_id,)).fetchone()
            if not row or row["used"] or row["expires"] < time.time():
                raise ValueError("预检已失效或已提交，请重新检查。")
            check = json.loads(row["data"])
            if check["device"] != task["device"] or check["hostname"] != task["hostname"]:
                raise ValueError("设备或 hostname 与预检不一致。")
            if not check["passed"]:
                raise ValueError("存在预检阻断项。")
            if task.get("installation_plan") != check.get("installation_plan"):
                raise ValueError("设备或网络规划在预检后发生变化，请重新检查。")
            task["preflight"] = check
            try:
                db.execute(
                    "INSERT INTO tasks VALUES (?,?,?,?,?,?)",
                    (
                        task["id"],
                        task["device"],
                        task["status"],
                        json.dumps(task),
                        time.time(),
                        request_key,
                    ),
                )
            except sqlite3.IntegrityError:
                raise ValueError("设备已有活动任务；不能重复提交。") from None
            db.execute("UPDATE preflights SET used=1 WHERE id=?", (check_id,))
            return task, True

    # ---- v3: action ledger ------------------------------------------------------------
    # Idempotency semantics of ledger_begin: a row with the same key in confirmed state is
    # returned (created=False, never resend); intended/sent/unknown blocks (created=False);
    # denied/failed_not_sent/ungated rows do not block a fresh attempt.
    _SETTLED = ("denied", "failed_not_sent", "ungated_write")

    @staticmethod
    def _ledger(row):
        entry = json.loads(row["data"])
        entry.update(id=row["id"], state=row["state"])
        return entry

    def ledger_begin(self, entry):
        """Insert an intent row. Returns ``(entry, created)``; see semantics above."""
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute(
                "SELECT * FROM action_ledger WHERE idempotency_key=? ORDER BY created DESC",
                (entry["idempotency_key"],),
            ):
                if row["state"] not in self._SETTLED:
                    return self._ledger(row), False
            db.execute(
                "INSERT INTO action_ledger(id,idempotency_key,task_id,serial,action_type,purpose,"
                "state,data,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    entry["id"],
                    entry["idempotency_key"],
                    entry.get("task_id"),
                    entry.get("serial"),
                    entry["action_type"],
                    entry.get("purpose"),
                    entry["state"],
                    json.dumps(entry, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return entry, True

    def ledger_update(self, ledger_id, state, **fields):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM action_ledger WHERE id=?", (ledger_id,)).fetchone()
            if not row:
                raise KeyError(ledger_id)
            entry = json.loads(row["data"])
            entry.update(fields, state=state)
            db.execute(
                "UPDATE action_ledger SET state=?,data=?,updated=? WHERE id=?",
                (state, json.dumps(entry, ensure_ascii=False), time.time(), ledger_id),
            )
        return entry | {"id": ledger_id}

    def ledger_get(self, ledger_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM action_ledger WHERE id=?", (ledger_id,)).fetchone()
            return self._ledger(row) if row else None

    def ledger_list(self, *, task_id=None, serial=None, state=None, limit=200):
        clauses, args = [], []
        for column, value in (("task_id", task_id), ("serial", serial), ("state", state)):
            if value is not None:
                clauses.append(column + "=?")
                args.append(value)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db() as db:
            rows = db.execute(
                "SELECT * FROM action_ledger" + where + " ORDER BY created DESC LIMIT ?",
                (*args, int(limit)),
            ).fetchall()
            return [self._ledger(r) for r in rows]

    def ledger_count(self, task_id, action_type, purpose=None, states=None):
        states = tuple(states or ("intended", "sent", "confirmed", "unknown"))
        sql = "SELECT COUNT(*) FROM action_ledger WHERE task_id=? AND action_type=?"
        args = [task_id, action_type]
        if purpose is not None:
            sql += " AND purpose=?"
            args.append(purpose)
        sql += " AND state IN (%s)" % ",".join("?" * len(states))
        with self.db() as db:
            return db.execute(sql, (*args, *states)).fetchone()[0]

    def ledger_unresolved(self, *, task_id=None, serial=None, action_type=None):
        """Rows whose write may have been sent but not confirmed."""
        sql = "SELECT * FROM action_ledger WHERE state IN ('intended','sent','unknown')"
        args = []
        for column, value in (("task_id", task_id), ("serial", serial), ("action_type", action_type)):
            if value is not None:
                sql += " AND %s=?" % column
                args.append(value)
        with self.db() as db:
            return [self._ledger(r) for r in db.execute(sql, args).fetchall()]

    # ---- v3: grants ---------------------------------------------------------------------
    def grant_put(self, grant):
        with self.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO action_grants(grant_id,kind,task_id,action_type,"
                "mode_revision,expires,max_uses,uses,data,created) VALUES(?,?,?,?,?,?,?,0,?,?)",
                (
                    grant["grant_id"],
                    grant.get("kind", "task"),
                    grant.get("task_id"),
                    grant["action_type"],
                    grant.get("mode_revision"),
                    grant["expires"],
                    int(grant.get("max_uses", 1)),
                    json.dumps(grant, ensure_ascii=False),
                    time.time(),
                ),
            )

    def grant_get(self, grant_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM action_grants WHERE grant_id=?", (grant_id,)).fetchone()
            if not row:
                return None
            return json.loads(row["data"]) | {"uses": row["uses"], "max_uses": row["max_uses"]}

    def grant_consume(self, grant_id):
        """Atomically use one slot of an unexpired grant; False if exhausted/expired/missing."""
        with self.db() as db:
            cursor = db.execute(
                "UPDATE action_grants SET uses=uses+1 WHERE grant_id=? AND uses<max_uses AND expires>?",
                (grant_id, time.time()),
            )
            return cursor.rowcount == 1

    # ---- v3: HTTP boot claims and one-time tokens ---------------------------------------
    def boot_claim_put(self, claim):
        now = time.time()
        with self.db() as db:
            db.execute(
                "INSERT INTO boot_claims(id,task_id,serial,state,data,created,updated) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,"
                "data=excluded.data,updated=excluded.updated",
                (
                    claim["id"],
                    claim["task_id"],
                    claim["serial"],
                    claim["state"],
                    json.dumps(claim, ensure_ascii=False),
                    now,
                    now,
                ),
            )

    def boot_claim_get(self, claim_id):
        with self.db() as db:
            row = db.execute("SELECT data,state FROM boot_claims WHERE id=?", (claim_id,)).fetchone()
            return (json.loads(row["data"]) | {"state": row["state"]}) if row else None

    def boot_claims(self, *, serial=None, task_id=None, states=None):
        sql, args = "SELECT data,state FROM boot_claims WHERE 1=1", []
        if serial is not None:
            sql += " AND serial=?"
            args.append(serial)
        if task_id is not None:
            sql += " AND task_id=?"
            args.append(task_id)
        if states:
            sql += " AND state IN (%s)" % ",".join("?" * len(states))
            args.extend(states)
        with self.db() as db:
            return [
                json.loads(r["data"]) | {"state": r["state"]}
                for r in db.execute(sql + " ORDER BY created DESC", args).fetchall()
            ]

    def boot_token_put(self, token_hash, claim_id, task_id, expires, data=None):
        """Store only the hash of the token; the clear token is never persisted."""
        with self.db() as db:
            db.execute(
                "INSERT INTO boot_tokens(token_hash,claim_id,task_id,expires,data) VALUES(?,?,?,?,?)",
                (token_hash, claim_id, task_id, expires, json.dumps(data or {})),
            )

    def boot_token_consume(self, token_hash):
        """One-time use. Returns the claim/task ids, or None if unknown/expired/used."""
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM boot_tokens WHERE token_hash=? AND used IS NULL AND expires>?",
                (token_hash, now),
            ).fetchone()
            if not row:
                return None
            db.execute("UPDATE boot_tokens SET used=? WHERE token_hash=?", (now, token_hash))
            return {"claim_id": row["claim_id"], "task_id": row["task_id"]}
