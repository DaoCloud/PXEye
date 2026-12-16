"""Vendor profiles for the HTTP boot pipeline: data plus a few pure helpers.

The policy layer (``http_install``) never names a vendor; it asks the profile for the BIOS
switch, the boot-override body and the forbidden writes.  Only ``asus_gb300`` is observed on
site; ``generic`` is an unverified fallback that never writes BIOS.
"""

import re

# Seconds. ``bios``: wait for the BIOS HTTP switch after the activation restart;
# ``iso``: budget for the installer's full ISO download until the erase gate is asked;
# ``iso_fetch``: window after kernel+initrd are served in which a rendered ``iso-url=`` must
# produce an ISO request before PXEye falls back to ``url=`` (one extra restart).
DEFAULT_TIMERS = {
    "bios": 1500, "shim": 1500, "grubcfg": 300, "initrd": 600, "iso": 3600,
    "install": 5400, "ssh": 1200, "margin": 900, "iso_fetch": 600,
}

PROFILES = {
    "asus_gb300": {
        "id": "asus_gb300",
        "match_manufacturer": "asus",
        "bios_http": {
            "path": "/Bios/SD",
            "attr": "NWSK006",
            "on": "NWSK006Enabled",
            "pending_until_reset": True,
            "first_boot_misses": True,
        },
        "boot_target": "UefiHttp",
        "boot_mode": "UEFI",
        "reset": {"on": "On", "restart": "ForceRestart"},
        "forbidden_writes": ("NWSK001", "NWSK006Disabled", "TER010", "BiosPassword", "Lockdown"),
        # Seconds; configurable via config["http_install"]["timers"].
        "timers": dict(DEFAULT_TIMERS),
        "secure_boot_validated": False,
    },
    "generic": {
        "id": "generic",
        "match_manufacturer": "",
        "bios_http": None,
        "boot_target": "UefiHttp",
        "boot_mode": "UEFI",
        "reset": {"on": "On", "restart": "ForceRestart"},
        "forbidden_writes": ("BiosPassword", "Lockdown"),
        "timers": dict(DEFAULT_TIMERS),
        "secure_boot_validated": False,
    },
}


def profile_for(system, preferred=None):
    """Pick by explicit id, else by manufacturer; ``generic`` is the fallback."""
    if preferred:
        if preferred not in PROFILES:
            raise RuntimeError("未知的 HTTP 引导机型适配：" + str(preferred)[:40])
        return PROFILES[preferred]
    maker = str((system or {}).get("Manufacturer", "")).lower()
    for profile in PROFILES.values():
        if profile["match_manufacturer"] and profile["match_manufacturer"] in maker:
            return profile
    return PROFILES["generic"]


def timers(profile, config):
    override = (config.get("http_install") or {}).get("timers") or {}
    return {k: int(override.get(k, v)) for k, v in profile["timers"].items()}


def claim_ttl(profile, config):
    """Claim/erase-token lifetime covering the worst case: BIOS activation wait, two shim
    waits (first-boot miss), the iso-param fallback boot, grub.cfg, initrd, ISO download, install, SSH and a margin.
    ``http_install.claim_ttl_seconds`` overrides it."""
    override = (config.get("http_install") or {}).get("claim_ttl_seconds")
    if override:
        return int(override)
    t = timers(profile, config)
    return (
        (t["bios"] if profile.get("bios_http") else 0)
        + 2 * t["shim"] + t["grubcfg"] + t["initrd"] + t["iso"] + t["install"] + t["ssh"] + t["margin"]
        # one extra boot for the iso-url -> url= fallback: wait, shim, grub.cfg, initrd
        + t["iso_fetch"] + t["shim"] + t["grubcfg"] + t["initrd"]
    )


def bios_attribute(profile, bios_attributes):
    """Current value of the profile's HTTP BIOS switch, or ``None`` when not applicable."""
    spec = profile.get("bios_http")
    if not spec:
        return None
    return (bios_attributes or {}).get(spec["attr"])


def bios_active(profile, bios_attributes, http_option_present):
    """True when the BIOS HTTP switch is effective (no activation boot needed)."""
    spec = profile.get("bios_http")
    if not spec:
        return True
    return bios_attribute(profile, bios_attributes) == spec["on"] and bool(http_option_present)


def bios_body(profile):
    spec = profile["bios_http"]
    return {"Attributes": {spec["attr"]: spec["on"]}}


def boot_body(profile, uri, *, target=None, enabled="Once"):
    return {
        "Boot": {
            "HttpBootUri": uri,
            "BootSourceOverrideTarget": target or profile["boot_target"],
            "BootSourceOverrideEnabled": enabled,
            "BootSourceOverrideMode": profile["boot_mode"],
        }
    }


def hdd_body(profile):
    return {
        "Boot": {
            "BootSourceOverrideTarget": "Hdd",
            "BootSourceOverrideEnabled": "Once",
            "BootSourceOverrideMode": profile["boot_mode"],
        }
    }


def clear_body():
    return {"Boot": {"BootSourceOverrideEnabled": "Disabled"}}


def check_body(profile, body):
    """Refuse a write body that touches a forbidden attribute (defence in depth)."""
    text = repr(body)
    for word in profile["forbidden_writes"]:
        if word in text:
            raise RuntimeError("该机型适配禁止的写入：" + word)


def boot_matches(actual_boot, expected_boot):
    """Every written ``Boot`` key must read back identically."""
    actual_boot = actual_boot or {}
    # None and "" both mean "cleared" (BMCs differ on how an empty URI reads back).
    return all(
        (actual_boot.get(k) or None) == (v or None) if v in (None, "") else actual_boot.get(k) == v
        for k, v in expected_boot.items()
    )


def allowable_ok(profile, boot):
    return profile["boot_target"] in boot.get(
        "BootSourceOverrideTarget@Redfish.AllowableValues", []
    ) and "Once" in boot.get("BootSourceOverrideEnabled@Redfish.AllowableValues", [])


MAC_PATH = re.compile(r"MAC\(([0-9A-Fa-f]{12})", re.I)


def boot_option_facts(options):
    """From BootOptions members: LOM MAC, whether an HTTP IPv4 option exists, OS disk option."""
    lom_mac, http_option, disk_os = None, False, False
    for option in options:
        name = str(option.get("DisplayName", ""))
        path = str(option.get("UefiDevicePath", ""))
        match = MAC_PATH.search(path)
        upper = name.upper()
        if "HTTP" in upper and ("I210" in upper or "IPV4" in upper):
            http_option = True
            if match and not lom_mac:
                lom_mac = ":".join(match[1][i : i + 2] for i in range(0, 12, 2)).lower()
        elif match and "I210" in name.upper() and not lom_mac:
            lom_mac = ":".join(match[1][i : i + 2] for i in range(0, 12, 2)).lower()
        if "HD(" in path:
            disk_os = True
    return {"lom_mac": lom_mac, "http_option": http_option, "disk_os": disk_os}
