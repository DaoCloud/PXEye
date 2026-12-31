"""PXEye process entry point."""

import argparse
import json
import os
from pathlib import Path
from http.server import ThreadingHTTPServer
from pxeye import __version__
from pxeye.bootstrap import Application

from pxeye.api.http import Handler


def start_boot_service(app, config, main_port):
    """Optional second listener for HTTP boot; off unless ``boot_service.enabled``."""
    settings = dict(config.get("boot_service") or {})
    # The chart passes these as environment so the site config file stays untouched.
    if os.environ.get("BOOT_SERVICE_PORT"):
        settings.update(enabled=True, port=int(os.environ["BOOT_SERVICE_PORT"]))
    if os.environ.get("BOOT_SERVICE_PUBLIC_BASE_URL"):
        settings["public_base_url"] = os.environ["BOOT_SERVICE_PUBLIC_BASE_URL"]
    if not settings.get("enabled"):
        return None
    port = int(settings.get("port", 8081))
    if port == main_port:
        raise SystemExit("boot_service.port must differ from the operator UI port")
    from pxeye.api.boot_http import start

    server = start(app, settings | {"port": port})
    # One shared instance: the listener and the executor serialize claim writes on its lock.
    app.adapter.boot_service = server.boot
    return server


def main():
    parser = argparse.ArgumentParser(description="PXEye infrastructure operations console")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.parse_args()
    os.umask(0o077)
    config = json.loads(Path(os.environ.get("CONSOLE_CONFIG", "/config/site.json")).read_text())
    data_dir = Path(os.environ.get("CONSOLE_DATA", "/data"))
    config.setdefault(
        "site",
        {
            "name": "PXEye",
            "namespace": "nico-system",
            "deployment": "nico-system-pxeye",
        },
    )
    deployed_site = data_dir / "config" / "deployment-site.json"
    if deployed_site.exists():
        config.update(json.loads(deployed_site.read_text()))
    saved_site = data_dir / "config" / "site-settings.json"
    if saved_site.exists():
        saved = json.loads(saved_site.read_text())
        if isinstance(saved.get("name"), str) and isinstance(saved.get("core_url"), str):
            config["site"]["name"], config["core_url"] = saved["name"], saved["core_url"]
        concurrency = saved.get("default_install_concurrency", 5)
        if (
            isinstance(concurrency, int)
            and not isinstance(concurrency, bool)
            and 1 <= concurrency <= 50
        ):
            config["default_install_concurrency"] = concurrency
    config.setdefault("default_install_concurrency", 5)
    app = Application(
        config,
        os.environ.get("CONSOLE_SECRETS", "/secrets"),
        data_dir,
        os.environ.get("CONSOLE_STATIC", str(Path(__file__).with_name("web"))),
    )
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler)
    server.app = app
    start_boot_service(app, config, int(os.environ.get("PORT", "8080")))
    app.monitoring.start_sampler()
    server.serve_forever()


if __name__ == "__main__":
    main()
