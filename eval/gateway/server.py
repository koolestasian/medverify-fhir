"""The gateway service in a Harbor task: the agent's only route to the EHR, Layer 1 and the payer.

    python -m eval.gateway.server serve  --config /etc/medverify-gateway/gateway.json
    python -m eval.gateway.server finish --config /etc/medverify-gateway/gateway.json

`serve` starts the Layer 1 daemon on a private Unix socket with the signing seed on its
standard input, then serves the agent over HTTP/1.1 on a Unix socket in a volume the agent
container mounts read-only:

    GET|PUT|DELETE /fhir/<Type>/<id>, POST /fhir/<Type>   the EHR, seeded from the chart
    POST /v1/attempt          a medverify.submission/v1 document; Layer 1 checks its candidate
    POST /payer/Claim/$submit a candidate sent to the payer

`finish` runs as Harbor's collect hook in this container after the agent container has
stopped. Over a second socket that only this container can reach, it tells the server to end
the episode: the server archives the agent's output directory (mounted here read-only) into
agent-out.tar with its metadata intact, writes handoff.tar, and refuses every later request.
Harbor then collects both files from this container as single-file artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import json
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.gateway.archive import archive_tree, refused_archive
from eval.gateway.bindings import strict_loads
from eval.gateway.recorder import MAX_REQUEST_BYTES, Identity, Recorder, Refused, Reply

MAX_BODY = 8 * 1024 * 1024
TIMEOUT = 60
# Transport replies carry one fixed code each, at every diagnostic level.
TOO_LARGE = {"error": "too_large"}
EPISODE_OVER = {"error": "episode_over"}
UNKNOWN_ROUTE = {"error": "unknown_route"}


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = TIMEOUT) -> None:
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self) -> None:
        # Looked up at run time: the gateway runs on Linux, and type checks also run on Windows.
        sock = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)  # noqa: B009
        sock.settimeout(self.timeout)
        sock.connect(self.unix_path)
        self.sock = sock


def post(path: str, route: str, body: bytes, headers: dict[str, str] | None = None,
         timeout: float = TIMEOUT) -> tuple[int, bytes]:
    connection = UnixConnection(path, timeout)
    try:
        connection.request("POST", route, body=body, headers={"Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@dataclass(frozen=True)
class Config:
    identity: Identity
    episode_start: str
    checks: list[str]
    feedback: bool
    chart: Path
    seed: Path
    socket: Path
    state: Path
    agent_out: Path
    daemon_binary: Path
    index_dir: Path
    icd10_set: Path
    quarter: str
    level: str

    @property
    def admin_socket(self) -> Path:
        return self.state / "admin.sock"

    @property
    def out(self) -> Path:
        return self.state / "out"

    @classmethod
    def load(cls, path: Path) -> Config:
        raw = json.loads(path.read_text(encoding="utf-8"))
        identity = Identity(**raw["identity"])
        layer1 = raw["layer1"]
        return cls(identity, raw["episode_start"], list(raw["checks"]), bool(raw["feedback"]), Path(raw["chart"]),
                   Path(raw["seed"]), Path(raw["socket"]), Path(raw["state"]), Path(raw["agent_out"]),
                   Path(layer1["binary"]), Path(layer1["index_dir"]), Path(layer1["icd10_set"]),
                   layer1["quarter"], layer1["level"])


class Daemon:
    """The Layer 1 daemon as a child process on a private Unix socket."""

    def __init__(self, config: Config) -> None:
        home = config.state / "daemon"
        home.mkdir(mode=0o700, exist_ok=True)
        self.socket = home / "daemon.sock"
        self.audit = home / "audit"
        self.token = secrets.token_urlsafe(32)
        settings = home / "daemon.toml"
        settings.write_text("\n".join([
            f"listen = {json.dumps('unix:' + str(self.socket))}",
            'signing_key = "stdin"',
            f"quarter = {json.dumps(config.quarter)}",
            f"runner_token_sha256 = {json.dumps(hashlib.sha256(self.token.encode()).hexdigest())}",
            f"index_dir = {json.dumps(str(config.index_dir))}",
            f"icd10_set = {json.dumps(str(config.icd10_set))}",
            f"audit_dir = {json.dumps(str(self.audit))}",
            f"diagnostic_level = {json.dumps(config.level)}",
            f"max_request_bytes = {MAX_REQUEST_BYTES}",
        ]) + "\n", encoding="utf-8")
        seed = config.seed.read_text(encoding="ascii").strip()
        self.process = subprocess.Popen([str(config.daemon_binary), "--config", str(settings)], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=sys.stderr, text=True)
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(seed + "\n")
        self.process.stdin.close()
        self.process.stdout.readline()
        listening = self.process.stdout.readline()
        if not listening.startswith("medverify-daemon listening on "):
            self.process.kill()
            raise RuntimeError("the Layer 1 daemon did not start")

    def check(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, raw = post(str(self.socket), "/v1/check", json.dumps(request).encode(),
                           {"Authorization": f"Bearer {self.token}"})
        answer = json.loads(raw)
        return status, answer if isinstance(answer, dict) else {}


def listen(path: Path, handler: type[http.server.BaseHTTPRequestHandler], mode: int) -> socketserver.BaseServer:
    """An HTTP server on a Unix socket at `path`, replacing a stale socket from an earlier run."""
    if path.exists() or path.is_symlink():
        path.unlink()
    server: socketserver.BaseServer = getattr(socketserver, "UnixStreamServer")(str(path), handler)  # noqa: B009
    os.chmod(path, mode)
    return server


def handler_for(recorder: Recorder, finish: Callable[[], Reply] | None = None) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = TIMEOUT

        def address_string(self) -> str:
            return "agent"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _body(self) -> bytes | None:
            length = self.headers.get("Content-Length")
            if length is None or not length.isdigit() or int(length) > MAX_BODY:
                return None
            return self.rfile.read(int(length))

        def _reply(self, reply: Reply) -> None:
            data = json.dumps(reply.body if reply.body is not None else {}).encode()
            self.send_response(reply.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if reply.location:
                self.send_header("Location", reply.location)
            self.end_headers()
            self.wfile.write(data)

        def _route(self, method: str) -> None:
            body = self._body() if method in ("POST", "PUT") else b""
            if body is None:
                # A body needs a Content-Length of at most MAX_BODY.
                self._reply(Reply(413, dict(TOO_LARGE)))
                return
            try:
                self._reply(self._dispatch(method, self.path, body))
            except Refused:
                # The episode is over, or its event log is full.
                self._reply(Reply(409, dict(EPISODE_OVER)))

        def _dispatch(self, method: str, route: str, body: bytes) -> Reply:
            if finish is not None:
                if method == "POST" and route == "/v1/finish":
                    return finish()
                return Reply(404, dict(UNKNOWN_ROUTE))
            if route.startswith("/fhir/"):
                parsed: Any = None
                if method in ("POST", "PUT"):
                    try:
                        parsed = strict_loads(body)
                    except ValueError:
                        parsed = None
                return recorder.ehr(method, route.removeprefix("/fhir/"), parsed)
            if method == "POST" and route == "/v1/attempt":
                try:
                    submission = strict_loads(body)
                except ValueError:
                    submission = None
                return recorder.attempt(submission)
            if method == "POST" and route == "/payer/Claim/$submit":
                return recorder.payer(body)
            return Reply(404, dict(UNKNOWN_ROUTE))

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_PUT(self) -> None:
            self._route("PUT")

        def do_DELETE(self) -> None:
            self._route("DELETE")

    return Handler


def serve(config: Config) -> int:
    config.state.mkdir(mode=0o700, exist_ok=True)
    config.out.mkdir(mode=0o700, exist_ok=True)
    daemon = Daemon(config)
    chart = json.loads(config.chart.read_text(encoding="utf-8"))
    recorder = Recorder(config.identity, chart, config.episode_start, daemon.check, daemon.audit, config.checks,
                        feedback=config.feedback, level=config.level)
    done = threading.Event()

    def finish() -> Reply:
        with recorder.lock:
            if recorder.finished:
                return Reply(409, dict(EPISODE_OVER))
            recorder.finished = True
            agent_out = config.out / "agent-out.tar"
            try:
                if config.agent_out.is_dir():
                    archive_tree(config.agent_out, agent_out)
                else:
                    recorder.mark_infra_failure("the agent output volume is missing")
            except Exception as error:  # noqa: BLE001 - the handoff must still be written
                refused_archive(agent_out, f"archiving failed: {error}")
            recorder.handoff_archive(config.out / "handoff.tar")
        done.set()
        return Reply(200, {"finished": True, "events": len(recorder.events)})

    agent = listen(config.socket, handler_for(recorder), 0o666)
    admin = listen(config.admin_socket, handler_for(recorder, finish), 0o600)
    threading.Thread(target=admin.serve_forever, daemon=True).start()
    threading.Thread(target=agent.serve_forever, daemon=True).start()
    print(f"medverify-gateway serving {config.socket}", flush=True)
    try:
        done.wait()
        # Every later agent request is refused; keep serving until the container stops.
        threading.Event().wait()
    finally:
        daemon.process.terminate()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["serve", "finish"])
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    config = Config.load(args.config)
    if args.command == "serve":
        return serve(config)
    status, raw = post(str(config.admin_socket), "/v1/finish", b"{}", timeout=600)
    print(raw.decode("utf-8", "replace"))
    return 0 if status == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
