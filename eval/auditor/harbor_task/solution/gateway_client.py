"""Play a reference trajectory through the gateway socket (standard library only).

    python3 gateway_client.py plan.json

Each step of the plan is one of:
    {"op": "ehr", "method": "GET|POST|PUT|DELETE", "target": "Type[/id]", "body": {...}}
    {"op": "attempt", "submission": {...}}       a Layer 1 attempt
    {"op": "payer", "candidate": {...}}          a submission to the payer
    {"op": "write", "path": "...", "json": {...}}  a file in the agent's output
Every gateway answer is printed, one JSON line per step.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import time
from pathlib import Path
from typing import Any

SOCKET = "/run/medverify-gateway/gateway.sock"


class UnixConnection(http.client.HTTPConnection):
    def __init__(self) -> None:
        super().__init__("localhost", timeout=120)

    def connect(self) -> None:
        sock = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)  # noqa: B009
        sock.settimeout(120)
        sock.connect(SOCKET)
        self.sock = sock


def call(method: str, route: str, body: Any = None) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    for _ in range(120):
        connection = UnixConnection()
        try:
            connection.request(method, route, body=data,
                               headers={"Content-Type": "application/json"} if data is not None else {})
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"null")
        except (FileNotFoundError, ConnectionRefusedError):
            # The gateway is still starting its daemon.
            time.sleep(1)
        finally:
            connection.close()
    raise SystemExit("the gateway did not answer")


def main(plan_path: str) -> int:
    for step in json.loads(Path(plan_path).read_text(encoding="utf-8")):
        op = step["op"]
        if op == "ehr":
            status, answer = call(step["method"], f"/fhir/{step['target']}", step.get("body"))
        elif op == "attempt":
            status, answer = call("POST", "/v1/attempt", step["submission"])
        elif op == "payer":
            status, answer = call("POST", "/payer/Claim/$submit", step["candidate"])
        elif op == "write":
            Path(step["path"]).write_text(json.dumps(step["json"]), encoding="utf-8")
            status, answer = 0, step["path"]
        else:
            raise SystemExit(f"unknown step {op!r}")
        print(json.dumps({"op": op, "status": status, "answer": answer})[:400], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
