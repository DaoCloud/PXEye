"""HTTP transport for the PXEye BootService (a separate listener from the operator UI).

Routes (GET/HEAD only):

* ``/healthz``
* ``/t/<claim>/{bootaa64.efi,bootx64.efi,grubaa64.efi,grubx64.efi}`` (``//`` tolerated)
* ``/grub.cfg``, ``/grub/grub.cfg``
* ``/m/<os_id>/{shim,grub,kernel,initrd,install.iso}``
* ``/seed/<task>/<token>/{user-data,meta-data,vendor-data}``

Files are streamed from an opened descriptor (never read into memory) with single-range
``Range``, ``If-Range``, ``If-None-Match``/``If-Modified-Since`` and HEAD support.
"""

import errno
import logging
import os
import re
import stat
import threading
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pxeye import __version__
from pxeye.services.boot_service import (
    BOOT_FILES,
    BootDenied,
    BootService,
    MATERIAL_FILES,
    SEED_FILES,
    normalize_path,
    redact_path,
)

LOG = logging.getLogger("pxeye.boot.http")
CHUNK = 1024 * 1024
RANGE = re.compile(r"bytes=(\d*)-(\d*)\Z")


def parse_range(header, size):
    """``(start, end)`` inclusive, ``None`` for no/ignored range, ``False`` if unsatisfiable."""
    match = RANGE.match((header or "").strip())
    if not match:
        return None  # absent, multi-range or another unit: serve the whole body
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:  # suffix: last N bytes
        length = int(last)
        if length == 0:
            return False
        return (max(size - length, 0), size - 1) if size else False
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or end < start:
        return False
    return start, end


class BootHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PXEye-Boot/" + __version__
    timeout = 120  # idle sockets must not pin a thread forever

    @property
    def boot(self) -> BootService:
        return self.server.boot

    # Never write request paths (claim ids, seed tokens) into logs unredacted.
    def log_message(self, fmt, *args):
        pass

    def log_request(self, code="-", size="-"):
        line = redact_path(self.path.split("?", 1)[0]) if hasattr(self, "path") else "-"
        self.boot_log("%s %s -> %s", self.command, line, code)

    def boot_log(self, fmt, *args, **kwargs):
        LOG.info(fmt, *args, **kwargs)

    # ---- helpers ---------------------------------------------------------------------------
    def reply(self, code, body=b"", content_type="text/plain; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and code not in (204, 304):
            self.wfile.write(body)

    def deny(self, error: BootDenied):
        self.reply(error.status, (error.reason + "\n").encode())

    def client_ip(self):
        return self.client_address[0]

    def send_blob(self, body, content_type="application/octet-stream"):
        self.reply(200, body, content_type)

    def send_file(self, path, expected_size, claim_id=None, public_name=None):
        """Stream ``path`` honouring Range/HEAD/conditional headers."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as error:
            code = 404 if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR) else 500
            return self.reply(code, b"material unavailable\n")
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return self.reply(404, b"material unavailable\n")
            size = info.st_size
            if expected_size is not None and size != expected_size:
                return self.reply(409, b"material does not match its record\n")
            etag = '"%x-%x"' % (size, info.st_mtime_ns)
            modified = formatdate(info.st_mtime, usegmt=True)
            headers = {"ETag": etag, "Last-Modified": modified, "Accept-Ranges": "bytes"}
            match = self.headers.get("If-None-Match")
            since = self.headers.get("If-Modified-Since")
            fresh = False
            if match:
                fresh = match.strip() == "*" or etag in [t.strip() for t in match.split(",")]
            elif since:
                try:
                    fresh = int(info.st_mtime) <= int(parsedate_to_datetime(since).timestamp())
                except (TypeError, ValueError):
                    fresh = False
            if fresh:
                return self.reply(304, b"", extra=headers)
            wanted = self.headers.get("Range")
            if_range = self.headers.get("If-Range")
            if wanted and if_range and if_range.strip() not in (etag, modified):
                wanted = None
            span = parse_range(wanted, size) if wanted else None
            if span is False:
                return self.reply(416, b"", extra={"Content-Range": "bytes */%d" % size})
            start, end = span if span else (0, size - 1)
            length = end - start + 1 if size else 0
            self.send_response(206 if span else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            if span:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD" or not length:
                return
            sent = 0
            try:
                os.lseek(fd, start, os.SEEK_SET)
                while sent < length:
                    block = os.read(fd, min(CHUNK, length - sent))
                    if not block:
                        break
                    self.wfile.write(block)
                    sent += len(block)
            except (BrokenPipeError, ConnectionError, TimeoutError, OSError):
                self.close_connection = True
                return
            if sent == length and start == 0 and end == size - 1 and claim_id:
                self.boot.transfer_complete(claim_id, public_name, self.client_ip())
        finally:
            os.close(fd)

    # ---- routing ---------------------------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self.route()
        except BootDenied as error:
            self.deny(error)
        except Exception:
            self.boot_log("boot request failed", exc_info=True)
            try:
                self.reply(500, b"internal error\n")
            except OSError:
                self.close_connection = True

    def do_POST(self):
        self.reply(405, b"method not allowed\n", extra={"Allow": "GET, HEAD"})

    do_PUT = do_DELETE = do_PATCH = do_POST

    def route(self):
        path = normalize_path(self.path)
        if path is None:
            raise BootDenied(400, "bad path")
        ip = self.client_ip()
        if path == "/healthz":
            return self.reply(200, b'{"status":"ok","service":"boot"}\n', "application/json")
        if path in ("/grub.cfg", "/grub/grub.cfg"):
            text, kind = self.boot.grub_cfg(ip, self.headers.get("Host", ""))
            return self.reply(200, text.encode(), "text/plain; charset=utf-8")
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "t" and parts[2] in BOOT_FILES:
            file, size = self.boot.authorize_boot_file(parts[1], parts[2], ip)
            return self.send_file(file, size)
        if len(parts) == 3 and parts[0] == "m" and parts[2] in MATERIAL_FILES:
            file, size, claim_id = self.boot.authorize_material(parts[1], parts[2], ip)
            return self.send_file(file, size, claim_id, parts[2])
        if len(parts) == 4 and parts[0] == "seed" and parts[3] in SEED_FILES:
            data = self.boot.seed(parts[1], parts[2], parts[3], ip)
            return self.reply(200, data, "text/plain; charset=utf-8")
        raise BootDenied(404, "not found")


class BootServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


def make_server(app, settings, host="0.0.0.0"):
    server = BootServer((host, int(settings.get("port", 8081))), BootHandler)
    server.boot = BootService(app, settings)
    return server


def start(app, settings, host="0.0.0.0"):
    """Start the listener in a daemon thread and return the server."""
    server = make_server(app, settings, host)
    threading.Thread(target=server.serve_forever, daemon=True, name="pxeye-boot-http").start()
    return server
