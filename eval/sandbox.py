"""The disposable FHIR sandbox for V3-B: its own compose project and ports beside any developer stack.

`provision` brings up PostgreSQL, HAPI and the three payer servers under the compose project
`medverify-v3b`, seeds a small fixed Synthea population plus the evaluation chart overlays
through scripts/seed_hapi.py, and snapshots the database with scripts/reset_sandbox.sh. A
provisioned sandbox whose seed record names the same overlays is restored from its snapshot
and reused; anything else is rebuilt from empty volumes of this project only.

Every Docker and sandbox step runs through the existing scripts in a subprocess whose
environment carries this project's name and ports, so the scripts' own target checks apply.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "medverify-v3b"
PORTS = {
    "MEDVERIFY_HAPI_PORT": "19180",
    "MEDVERIFY_PAS_PORT": "19185",
    "MEDVERIFY_TLS_PORT": "19443",
    "MEDVERIFY_INFERNO_CRD_PORT": "19567",
    "MEDVERIFY_INFERNO_DTR_PORT": "19568",
    "MEDVERIFY_INFERNO_PAS_PORT": "19569",
}
SERVICES = ("postgres", "hapi", "crd", "dtr", "pas")
SYNTHEA_PATIENTS = 2
SYNTHEA_SEED = 20261201
STATE = ROOT / ".cache" / "sandbox" / PROJECT
SEED_RECORD = STATE / "seed.json"
HAPI_BASE = f"http://127.0.0.1:{PORTS['MEDVERIFY_HAPI_PORT']}/fhir"


class SandboxUnavailable(RuntimeError):
    """The disposable sandbox could not be provisioned or restored."""


def environment() -> dict[str, str]:
    env = dict(os.environ)
    env["COMPOSE_PROJECT_NAME"] = PROJECT
    env.update(PORTS)
    env.pop("MEDVERIFY_HAPI_BASE", None)
    env.pop("MEDVERIFY_PAS_CONTROL", None)
    return env


def _python(code: str, timeout: float) -> str:
    """Run sandbox_common code under this project's environment; return its stdout."""
    prelude = "import sys, json; sys.path.insert(0, 'scripts'); import sandbox_common as s\n"
    result = subprocess.run([sys.executable, "-c", prelude + code], cwd=ROOT, env=environment(),
                            capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise SandboxUnavailable(f"sandbox step failed: {result.stderr.strip()[-1500:]}")
    return result.stdout


def compose(*args: str, timeout: float = 1800) -> None:
    _python(f"s.run_compose(*{list(args)!r}, timeout={timeout})", timeout + 60)


def reset(*, create_template: bool = False) -> float:
    started = time.monotonic()
    flag = "'--create-template'" if create_template else ""
    _python(
        "import subprocess\n"
        f"command = s.bash_command(s.ROOT / 'scripts' / 'reset_sandbox.sh', {flag})\n"
        "done = subprocess.run(command, cwd=s.ROOT, env=s.compose_env(), check=False)\n"
        "sys.exit(done.returncode)\n",
        1800,
    )
    return time.monotonic() - started


def fingerprint(resource_types: list[str]) -> tuple[str, dict[str, int]]:
    output = _python(f"print(json.dumps(s.server_fingerprint(s.hapi_base(), {resource_types!r})))", 1800)
    digest, counts = json.loads(output.strip().splitlines()[-1])
    return digest, counts


def seed_record() -> dict[str, Any] | None:
    if not SEED_RECORD.is_file():
        return None
    record: dict[str, Any] = json.loads(SEED_RECORD.read_text(encoding="utf-8"))
    return record


def overlay_digests(overlays: list[Path]) -> list[str]:
    def canonical(path: Path) -> bytes:
        value = json.loads(path.read_text(encoding="utf-8"))
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    return [hashlib.sha256(canonical(path)).hexdigest() for path in overlays]


def fetch_upstreams(timeout: float = 3600) -> None:
    """Fetch and verify the pinned upstreams under the ignored sandbox/vendor/ (the sources the
    Compose services build from), exactly as sandbox/upstreams.lock records them. Idempotent: a
    cached tree is reused only while it still matches the lock."""
    result = subprocess.run([sys.executable, "scripts/fetch_sandbox.py", "--locked"], cwd=ROOT, env=environment(),
                            capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise SandboxUnavailable(f"fetching the pinned sandbox upstreams failed: {result.stderr.strip()[-1500:]}")


def provision(overlays: list[Path]) -> dict[str, Any]:
    """A seeded, snapshotted sandbox holding exactly these overlays; returns the seed record.
    Works from a fresh checkout: the pinned upstreams are fetched before anything starts."""
    overlays = sorted(overlays, key=lambda path: path.name)
    fetch_upstreams()
    compose("up", "-d", "--wait", *SERVICES)
    record = seed_record()
    if (record is not None and record.get("overlays") == overlay_digests(overlays)
            and record.get("synthea_patients") == SYNTHEA_PATIENTS and record.get("seed") == SYNTHEA_SEED):
        try:
            reset()
            if fingerprint(record["resource_types"])[0] == record["fingerprint"]:
                return record
        except SandboxUnavailable:
            pass
    # Rebuild from empty volumes of this project only.
    compose("down", "--volumes", "--remove-orphans")
    SEED_RECORD.unlink(missing_ok=True)
    compose("up", "-d", "--wait", *SERVICES)
    arguments = ["scripts/seed_hapi.py", "--patients", str(SYNTHEA_PATIENTS), "--state", "Washington",
                 "--seed", str(SYNTHEA_SEED)]
    for path in overlays:
        arguments += ["--overlay", str(path)]
    seeded = subprocess.run([sys.executable, *arguments], cwd=ROOT, env=environment(), check=False, timeout=7200)
    if seeded.returncode != 0:
        raise SandboxUnavailable("seeding the disposable sandbox failed")
    reset(create_template=True)
    record = seed_record()
    if record is None:
        raise SandboxUnavailable("seed_hapi.py wrote no seed record")
    return record
