"""Same-origin HTTP transport, authentication and safe API errors."""

import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit
from pxeye.api.queries import QueryRoutes
from pxeye.api.commands import CommandRoutes
from pxeye.api.errors import failure
from pxeye import __version__
from pxeye.services import http_boot_config, install_mode

TASK_ID = r"UI-[0-9]{8}-[a-f0-9]{10}"
AUTHORIZE = re.compile(r"/api/tasks/(%s)/authorize" % TASK_ID)
TASK_HTTP = re.compile(r"/api/tasks/(%s)/http" % TASK_ID)
# Operations that write NICo (or enable NICo discovery): refused while the site is in http mode.
NICO_ONLY = (
    "/api/devices/admit", "/api/devices/admit-batch", "/api/site/credentials/initialize",
    "/api/nico-deployment/", "/api/instances/",
    "/api/operating-systems/register", "/api/operating-systems/activate",
    "/api/networks/save", "/api/networks/apply", "/api/networks/delete",
    "/api/networks/dhcp-range", "/api/networks/services",
    "/api/site/network-context/initialize",
    "/api/devices/edit", "/api/devices/import", "/api/devices/bmc-address/apply",
    "/api/equipment/import-apply", "/api/equipment/sync-apply", "/api/equipment/pin-apply",
    "/api/equipment/enroll",
)
DISCOVERY_ENABLE = ("/api/site/discovery/enable", "/api/site/discovery/enable-machine-creation")


class Handler(QueryRoutes, CommandRoutes, BaseHTTPRequestHandler):
    server_version = "PXEye/" + __version__

    @property
    def app(self):
        return self.server.app

    def respond(self, code, payload, headers=None):
        def public(value):
            if isinstance(value, dict):
                return {
                    k: public(v)
                    for k, v in value.items()
                    if k
                    not in (
                        "login_ref",
                        "password_hash",
                        "bmc_password",
                        "nvos_password",
                        "password",
                        "credentials",
                    )
                }
            if isinstance(value, list):
                return [public(v) for v in value]
            return value

        data = json.dumps(public(payload), ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def session(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            token = cookie["nico_session"].value
        except (KeyError, ValueError):
            return None
        with self.app.store.db() as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE token=? AND expires>?",
                (hashlib.sha256(token.encode()).hexdigest(), time.time()),
            ).fetchone()
            return dict(row) if row else None

    def same_origin(self):
        origin = self.headers.get("Origin")
        return (
            origin is not None
            and urlsplit(origin).netloc == self.headers.get("Host")
            and urlsplit(origin).scheme in ("http", "https")
        )

    def error_response(self, error):
        status, body = failure(
            error,
            method=self.command,
            path=urlsplit(self.path).path,
            request_id=getattr(self, "request_id", None),
        )
        return self.respond(status, body, {"X-Request-ID": body["request_id"]})

    def mode_guard(self, path):
        """Prohibited site-mode operations answer 409 before any service runs."""
        if path in DISCOVERY_ENABLE:
            install_mode.check_site_explorer(self.app.adapter)
        elif path.startswith(NICO_ONLY) and install_mode.snapshot(self.app.adapter)["mode"] == "http":
            raise install_mode.ModeForbidden(
                "SITE_MODE_HTTP", "HTTP 引导装机模式下不允许此 NICo 写类操作。"
            )

    def mode_request(self, path):
        """Read-only install-mode views (session required, like every other API read)."""
        if self.session() is None:
            return self.respond(401, {"error": "请先登录。"})
        if path == "/api/site/http-boot":
            return self.respond(200, http_boot_config.describe(self.app.adapter, self.app.store))
        if path == "/api/site/install-mode":
            return self.respond(200, install_mode.describe(self.app.adapter, self.app.store))
        task = self.app.store.get(TASK_HTTP.fullmatch(path)[1])
        if task is None:
            return self.respond(404, {"error": "任务不存在。"})
        from pxeye.installation.http_receipt import status

        return self.respond(
            200, status(task, self.app.store.ledger_list(task_id=task["id"], limit=100))
        )

    def http_boot_settings(self, path, body):
        """Preview / save PXEye-local HTTP boot runtime parameters (no Helm, Service or NICo)."""
        if set(body) - {"settings", "expected_revision", "confirmation"}:
            raise ValueError("请求字段无效。")
        settings = body.get("settings")
        if not isinstance(settings, dict):
            raise ValueError("请提供 settings。")
        adapter = self.app.adapter
        if path.endswith("/preview"):
            return self.respond(200, http_boot_config.preview(adapter, settings, body.get("expected_revision")))
        result = http_boot_config.save(
            adapter, settings, body.get("expected_revision"), body.get("confirmation"),
            "operator@" + self.client_address[0],
        )
        return self.respond(200, http_boot_config.describe(adapter, self.app.store) | result)

    def local_inventory(self, path, body, session):
        """HTTP-mode device registration. Independent of NICo Core; 409 in NICo mode."""
        registry, actor = self.app.local_registry, "operator@" + self.client_address[0]
        action = path.removeprefix("/api/local-inventory/")
        if action == "identify":
            return self.respond(200, registry.identify(body, session["token"]))
        if action == "register":
            return self.respond(
                200,
                self.app.configure(
                    lambda: registry.register(body, session["token"], actor), during_installs=True
                ),
            )
        if action == "remove":
            return self.respond(
                200,
                self.app.configure(
                    lambda: registry.remove(body, session["token"], actor), during_installs=True
                ),
            )
        return self.respond(404, {"error": "接口不存在。"})

    def mode_switch(self, path, body):
        """Preview / switch the site install mode. Independent of NICo connectivity."""
        allowed = {"target_mode", "expected_revision"}
        if path.endswith("/preview"):
            if set(body) - allowed or body.get("target_mode") not in install_mode.MODES:
                raise ValueError("请提供有效的 target_mode。")
            return self.respond(
                200,
                install_mode.evaluate(
                    self.app.adapter, self.app.store, body["target_mode"], body.get("expected_revision")
                ),
            )
        if set(body) - (allowed | {"confirmation", "reason"}) or body.get("target_mode") not in install_mode.MODES:
            raise ValueError("切换请求字段无效。")
        result = self.app.switch_install_mode(
            body["target_mode"],
            body.get("expected_revision"),
            body.get("confirmation"),
            "operator@" + self.client_address[0],
            body.get("reason"),
        )
        return self.respond(200, result)

    def do_GET(self):
        self.request_id = uuid.uuid4().hex
        try:
            path = urlsplit(self.path).path
            if path in ("/api/site/install-mode", "/api/site/http-boot") or TASK_HTTP.fullmatch(path):
                return self.mode_request(path)
            return self.get_request()
        except Exception as error:
            return self.error_response(error)

    def do_POST(self):
        self.request_id = uuid.uuid4().hex
        try:
            path = urlsplit(self.path).path
            # Installer-originated calls (signed events, erase gate) carry no browser session.
            installer = path == "/api/installer-events" or AUTHORIZE.fullmatch(path)
            if not installer and not self.same_origin():
                return self.respond(403, {"error": "请求来源不匹配。"})
            length = int(self.headers.get("Content-Length", "0"))
            if length < 2 or length > (
                2 * 1024 * 1024
                if urlsplit(self.path).path.startswith(
                    ("/api/devices", "/api/device-plans", "/api/equipment", "/api/monitoring/")
                )
                or path == "/api/install-profiles/save"
                else 2 * 1024**2
                if urlsplit(self.path).path == "/api/nico-deployment/preflight"
                else 16384
            ):
                return self.respond(413, {"error": "请求大小超限。"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.respond(415, {"error": "请提交 JSON。"})
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("无效请求。")
            path = urlsplit(self.path).path
            if path == "/api/installer-events":
                from pxeye.installation.install_events import receive

                return self.respond(200, receive(self.app.adapter, self.app.store, body))
            if AUTHORIZE.fullmatch(path):
                from pxeye.installation.http_install import authorize

                status, payload = authorize(
                    self.app.adapter, self.app.store, AUTHORIZE.fullmatch(path)[1], body
                )
                return self.respond(status, payload)
            if path == "/api/login":
                address = self.client_address[0]
                failures = [t for t in self.app.failures.get(address, []) if t > time.time() - 300]
                if len(failures) >= 8:
                    return self.respond(429, {"error": "登录尝试过多，请稍后重试。"})
                if not isinstance(body.get("password"), str) or not hmac.compare_digest(
                    hashlib.sha256(body["password"].encode()).hexdigest(),
                    self.app.auth["password_sha256"],
                ):
                    self.app.failures[address] = failures + [time.time()]
                    return self.respond(401, {"error": "口令不正确。"})
                self.app.failures.pop(address, None)
                token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
                with self.app.store.db() as db:
                    db.execute(
                        "INSERT INTO sessions VALUES (?,?,?)",
                        (hashlib.sha256(token.encode()).hexdigest(), csrf, time.time() + 28800),
                    )
                return self.respond(
                    200,
                    {"operator": "站点操作员", "csrf": csrf},
                    {
                        "Set-Cookie": "nico_session="
                        + token
                        + "; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800"
                    },
                )
            session = self.session()
            if session is None:
                return self.respond(401, {"error": "请先登录。"})
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), session["csrf"]):
                return self.respond(403, {"error": "会话校验失败，请刷新页面。"})
            if path in ("/api/site/http-boot", "/api/site/http-boot/preview"):
                return self.http_boot_settings(path, body)
            if path in ("/api/site/install-mode", "/api/site/install-mode/preview"):
                return self.mode_switch(path, body)
            if path.startswith("/api/local-inventory/"):
                return self.local_inventory(path, body, session)
            self.mode_guard(path)
            return self.dispatch_command(path, body, session)
        except Exception as error:
            return self.error_response(error)

    def log_message(self, fmt, *args):
        # No request bodies, passwords, cookies or CLI arguments.
        print(
            json.dumps(
                {
                    "at": time.time(),
                    "client": self.client_address[0],
                    "method": self.command,
                    "path": urlsplit(self.path).path,
                    "status": args[1],
                    "request_id": getattr(self, "request_id", None),
                }
            ),
            flush=True,
        )

    def do_PUT(self):
        self.request_id = uuid.uuid4().hex
        try:
            from urllib.parse import parse_qs

            path = urlsplit(self.path)
            match = __import__("re").fullmatch(
                r"/api/operating-systems/([a-f0-9-]{36})/content", path.path
            )
            if not self.same_origin():
                return self.respond(403, {"error": "请求来源不匹配。"})
            session = self.session()
            if not session:
                return self.respond(401, {"error": "请先登录。"})
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), session["csrf"]):
                return self.respond(403, {"error": "会话校验失败。"})
            if path.path == "/api/nico-deployment/material":
                from pxeye.deployment.sources import ARCHIVE_LIMIT

                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= ARCHIVE_LIMIT:
                    return self.respond(413, {"error": "部署材料最大 128 MiB。"})
                if self.headers.get("Content-Type") != "application/octet-stream":
                    return self.respond(415, {"error": "请选择 Chart 或部署包文件。"})
                self.connection.settimeout(120)
                filename = parse_qs(path.query).get("filename", ["deployment.tgz"])[0]
                return self.respond(
                    200, self.app.nico_deployment.sources.upload(self.rfile, length, filename)
                )
            if not match:
                return self.respond(404, {"error": "上传接口不存在。"})
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 8 * 1024**2:
                return self.respond(413, {"error": "上传块最大 8 MiB。"})
            if self.headers.get("Content-Type") != "application/octet-stream":
                return self.respond(415, {"error": "上传块格式无效。"})
            self.connection.settimeout(60)
            offset = int(parse_qs(path.query)["offset"][0])
            return self.respond(
                200, self.app.os_library.chunk(match[1], "operator", offset, self.rfile, length)
            )
        except Exception as error:
            return self.error_response(error)
