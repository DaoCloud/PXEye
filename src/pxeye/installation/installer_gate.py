"""Erase gate. Runs only in the Ubuntu live installer, as an autoinstall early-command.

Standalone source: it is loaded through ``scripts.script_source`` and must not import pxeye.
The renderer stores the gate configuration under ``autoinstall.user-data.pxeye-gate`` in the
seed; this script removes it from ``/autoinstall.yaml`` before doing anything else.

It proves to PXEye that this boot belongs to an approved, unexpired, unconsumed task and that
the disk to be wiped is the planned one.  Any failure (including an unreachable PXEye) exits
non-zero; the generated early-command then runs ``reboot -f`` and nothing is erased.
Secrets (HMAC key, nonce) are never printed.
"""

import hashlib
import hmac
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def refuse(code):
    print("PXEYE_GATE_REFUSED " + str(code)[:60], flush=True)
    sys.exit(1)


def load_config():
    live = Path("/autoinstall.yaml")
    data = yaml.safe_load(live.read_text())
    ai = data.get("autoinstall", data)
    config = ai.get("user-data", {}).pop("pxeye-gate", None)
    if not isinstance(config, dict):
        refuse("GATE_CONFIG_MISSING")
    live.write_text(yaml.safe_dump(data, sort_keys=False))
    return config


def disks():
    rows = json.loads(
        subprocess.check_output(
            ["lsblk", "-d", "-b", "-J", "-o", "NAME,TYPE,RM,SIZE,SERIAL,WWN,MODEL"],
            text=True,
            timeout=30,
        )
    )["blockdevices"]
    return [
        {k: r.get(k) for k in ("name", "type", "rm", "size", "serial", "wwn", "model")}
        for r in rows
    ]


def seed_url():
    """The NoCloud seed URL the installer itself was booted with (minted by the BootService)."""
    match = re.search(r"ds=nocloud(?:-net)?[;\\]*;?s=(\S+)", Path("/proc/cmdline").read_text())
    if not match:
        refuse("SEED_URL_ABSENT")
    return match[1].replace("\\;", ";")


def seed_digest(url):
    request = urllib.request.Request(url.rstrip("/") + "/user-data")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=15) as response:
        return hashlib.sha256(response.read(8 * 1024 * 1024)).hexdigest()


def main():
    config = load_config()
    found = disks()
    targets = [
        d for d in found if d["type"] == "disk" and not d["rm"] and d["serial"] == config["disk_serial"]
    ]
    if len(targets) != 1:
        refuse("TARGET_DISK_ABSENT_OR_AMBIGUOUS")
    try:
        seed = seed_digest(seed_url())
    except Exception:
        refuse("SEED_UNREADABLE")
    event = {
        "task_id": config["task_id"],
        "attempt": config["attempt"],
        "nonce": config["nonce"],
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "disk_serial": config["disk_serial"],
        "seed_sha256": seed,
    }
    signature = hmac.new(bytes.fromhex(config["key"]), canonical(event), hashlib.sha256).hexdigest()
    body = json.dumps({"event": event, "signature": signature}).encode()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for attempt in range(3):
        request = urllib.request.Request(
            config["url"], data=body, method="POST", headers={"Content-Type": "application/json"}
        )
        try:
            with opener.open(request, timeout=15) as response:
                answer = json.loads(response.read(4096) or b"{}")
            if response.status == 200 and answer.get("authorized") is True:
                print("PXEYE_GATE_PASSED " + config["task_id"], flush=True)
                return
            refuse("NOT_AUTHORIZED")
        except urllib.error.HTTPError as error:
            # A definite answer (403/409): never retry or probe the token again.
            refuse("HTTP_%s" % error.code)
        except Exception:
            if attempt < 2:
                time.sleep(3)
    refuse("PXEYE_UNREACHABLE")


main()
