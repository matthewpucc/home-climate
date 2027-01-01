"""Dedicated, authenticated LAN archive transport; never register an HA view."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import hmac
from ipaddress import IPv4Address, IPv4Network
import json
import logging
from pathlib import Path
import re
import sqlite3
import ssl
from threading import Thread

from .decision_archive import DecisionArchive
from .replay_archive import Capture, Spool

_LOGGER = logging.getLogger(__name__)
_LAN = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))


def private_ip(value):
    ip = IPv4Address(value)
    if not any(ip in net for net in _LAN):
        raise ValueError("Archive addresses must be explicit private IPv4 addresses")
    return str(ip)


class RestrictedServer(HTTPServer):
    def verify_request(self, sock, address):
        if address[0] != self.peer:
            return False
        sock.settimeout(3)
        return True

    def finish_request(self, sock, address):
        # Handshake only after filtering the TCP peer and setting a timeout.
        try:
            with self.tls.wrap_socket(sock, server_side=True) as secured:
                super().finish_request(secured, address)
        except (OSError, TimeoutError):
            pass

    def handle_error(self, request, client_address):
        _LOGGER.warning("Home Climate archive transport request failed")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def allowed(self):
        auth = self.headers.get_all("Authorization")
        return (auth is not None and len(auth) == 1 and auth[0].isascii()
                and hmac.compare_digest(auth[0], self.server.bearer))

    def reply(self, code, data=b""):
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def do_GET(self):
        if not self.allowed():
            return self.reply(403)
        if self.path in ("/v1/decisions", "/v1/decisions/retired") and self.server.decisions:
            try:
                data = self.server.decisions.batch(self.path.endswith("/retired"))
            except (OSError, ValueError, sqlite3.Error):
                return self.reply(503)
            return self.reply(200, data) if data else self.reply(204)
        if self.path != "/v1/batch":
            return self.reply(404)
        try:
            db = self.server.spool.connect()
            try:
                with db:
                    db.execute("BEGIN")
                    data = self.server.spool.batch(db)
            finally:
                db.close()
        except (OSError, ValueError, sqlite3.Error):
            return self.reply(503)
        return self.reply(200, data) if data else self.reply(204)

    def do_POST(self):
        if not self.allowed():
            return self.reply(403)
        decisions = self.path in ("/v1/decisions/ack", "/v1/decisions/retired/ack")
        if self.path != "/v1/ack" and not (decisions and self.server.decisions):
            return self.reply(404)
        values = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(values) != 1
                or not re.fullmatch(r"[1-9][0-9]{0,2}", values[0])):
            return self.reply(400)
        try:
            body = self.rfile.read(int(values[0]))
            if len(body) != int(values[0]):
                return self.reply(400)
            receipt = json.loads(body)
        except (UnicodeError, ValueError):
            return self.reply(400)
        try:
            if decisions:
                accepted = self.server.decisions.ack(receipt, self.path.endswith("/retired/ack"))
                return self.reply(204 if accepted else 409)
            db = self.server.spool.connect()
            try:
                accepted = self.server.spool.ack(db, receipt)
            finally:
                db.close()
        except (OSError, ValueError, sqlite3.Error):
            return self.reply(503)
        return self.reply(204 if accepted else 409)


class ArchiveRuntime:
    @classmethod
    def open(cls, config_path, spool_path, config):
        path = Path(config_path)
        if not path.exists():
            return None
        settings = json.loads(path.read_text())
        if settings.get("enabled") is not True:
            return None
        bind = private_ip(settings["bind_ipv4"])
        peer = private_ip(settings["collector_ipv4"])
        # Do not use Core's HTTP port or a privileged/default HTTPS port.
        port = settings["port"]
        if type(port) is not int or not 1024 <= port <= 65535 or port == 8123:
            raise ValueError("Invalid archive port")
        token = Path(settings["token_file"]).read_text().strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
            raise ValueError("Invalid archive bearer secret")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(settings["tls_cert"], settings["tls_key"])
        spool_path = Path(spool_path)
        spool_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        spool = Spool(spool_path, allow_reclaim=settings.get("reclaim_acknowledged") is True)
        spool.initialize()
        # The archive database can contain private sensor/config values.
        spool_path.chmod(0o600)
        server = RestrictedServer((bind,port), Handler)
        server.decisions = None
        if settings.get("decision_export") is True:
            server.decisions = DecisionArchive(spool_path.with_name("house_climate_thermal.sqlite"),
                                               settings.get("reclaim_decisions") is True)
        server.peer, server.tls, server.bearer, server.spool = peer, tls, "Bearer "+token, spool
        try:
            version = json.loads((Path(__file__).resolve().parent.parent / "manifest.json").read_text())["version"]
            return cls(server, Capture(spool, config.to_dict(), version))
        except BaseException:
            server.server_close()
            raise

    def __init__(self, server, capture):
        self.server, self.capture = server, capture
        self.threads = (Thread(target=self.capture.run, name="hc-replay-spool", daemon=True),
                        Thread(target=self.server.serve_forever, name="hc-replay-listener", daemon=True))
        for thread in self.threads:
            thread.start()

    def close(self):
        self.capture.stop.set()
        # Stop accepting connections before closing the listener; don't keep
        # shutdown hostage to a stalled collector.
        Thread(target=self._close_server, name="hc-replay-close", daemon=True).start()

    def _close_server(self):
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
