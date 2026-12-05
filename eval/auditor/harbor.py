"""Build and run Harbor tasks whose verifier is the Layer 2 auditor.

Harbor drives a Linux Docker engine. On Linux it runs natively; on Windows it runs inside a WSL
distribution (MEDVERIFY_WSL_DISTRO, default Ubuntu-24.04) beside that distribution's engine,
from an environment that installs only the locked `harbor` dependency group. Job output stays
in that Linux home directory and is read back through the same shell.

`materialize` fills the template in eval/auditor/harbor_task: the agent environment receives
only the visible chart; the gateway service (eval/gateway, on the gateway base image) receives
the task's configuration, the chart it serves and the Layer 1 signing seed; the verifier image
receives the private inputs, including the matching public key, on top of the auditor base
image. The gateway records the episode as it happens and hands the verifier two files.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from eval.auditor import receipts
from eval.gateway.recorder import Identity

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = Path(__file__).resolve().parent / "harbor_task"
IMAGE_DIR = Path(__file__).resolve().parent / "image"
GATEWAY_IMAGE_DIR = ROOT / "eval" / "gateway" / "image"
AUDITOR_IMAGE = "medverify-eval/auditor:local"
GATEWAY_IMAGE = "medverify-eval/gateway:local"
GATEWAY_CODE = ("__init__.py", "archive.py", "bindings.py", "recorder.py", "server.py")
ARTIFACT_ARCHIVES = ("handoff.tar", "agent-out.tar")
HARBOR_VERSION = "0.27.0"
HARBOR_ENV = "$HOME/.cache/medverify-harbor-venv"
JOBS = "$HOME/.cache/medverify-harbor/jobs"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class HarborError(RuntimeError):
    """Harbor or the Linux engine it needs is unavailable or failed."""


def windows() -> bool:
    return os.name == "nt"


def distro() -> str:
    return os.environ.get("MEDVERIFY_WSL_DISTRO", "Ubuntu-24.04")


def linux(command: str, *, timeout: float = 3600, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a bash command in the Linux environment that owns the Docker engine."""
    if windows():
        if shutil.which("wsl.exe") is None:
            raise HarborError("Harbor on Windows needs WSL with Docker")
        argv = ["wsl.exe", "-d", distro(), "--exec", "bash", "-lc", command]
    else:
        argv = ["bash", "-lc", command]
    result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=timeout, check=False)
    result.stdout = result.stdout.replace("\r", "")
    if check and result.returncode != 0:
        raise HarborError(f"{command[:120]} exited with {result.returncode}: {result.stderr[-2000:]}")
    return result


def linux_path(path: Path) -> str:
    if not windows():
        return str(path.resolve())
    result = subprocess.run(["wsl.exe", "-d", distro(), "--exec", "wslpath", "-a", str(path.resolve())],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


def provision_harbor() -> str:
    """Install the locked harbor group into its own environment and return its version."""
    root = shlex.quote(linux_path(ROOT))
    linux(f"cd {root} && UV_PROJECT_ENVIRONMENT={HARBOR_ENV} uv sync --locked --no-install-project "
          f"--only-group harbor --python 3.12 --quiet", timeout=1800)
    version = linux(f"{HARBOR_ENV}/bin/harbor --version 2>/dev/null").stdout.strip().splitlines()[-1]
    if version != HARBOR_VERSION:
        raise HarborError(f"harbor {version} installed, {HARBOR_VERSION} required")
    return version


def build_auditor_image(context: Path, nli_dir: Path) -> str:
    """Assemble the auditor image context and build it; return the image ID."""
    if context.exists():
        shutil.rmtree(context)
    (context / "eval" / "auditor").mkdir(parents=True)
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copyfile(ROOT / name, context / name)
    shutil.copyfile(IMAGE_DIR / "Dockerfile", context / "Dockerfile")
    for name in ("__init__.py", "clock.py", "factgraph.py", "models.py", "models.json"):
        shutil.copyfile(ROOT / "eval" / name, context / "eval" / name)
    for name in ("__init__.py", "audit.py", "entailment.py", "receipts.py", "sanitize.py", "metrics.py"):
        shutil.copyfile(ROOT / "eval" / "auditor" / name, context / "eval" / "auditor" / name)
    (context / "eval" / "gateway").mkdir()
    for name in ("__init__.py", "bindings.py"):
        shutil.copyfile(ROOT / "eval" / "gateway" / name, context / "eval" / "gateway" / name)
    relative = nli_dir.relative_to(nli_dir.parents[1])
    shutil.copytree(nli_dir, context / "models" / relative)
    linux(f"docker build --quiet -t {AUDITOR_IMAGE} {shlex.quote(linux_path(context))}", timeout=3600)
    return linux(f"docker image inspect --format '{{{{.Id}}}}' {AUDITOR_IMAGE}").stdout.strip()


def build_gateway_image(context: Path, layer1: Path) -> str:
    """Assemble the gateway image context (daemon sources, pinned Layer 1 tables, gateway code)
    and build it; return the image ID."""
    if context.exists():
        shutil.rmtree(context)
    context.mkdir(parents=True)
    for name in ("Cargo.toml", "Cargo.lock"):
        shutil.copyfile(ROOT / name, context / name)
    ignore = shutil.ignore_patterns("target", "__pycache__")
    shutil.copytree(ROOT / "crates", context / "crates", ignore=ignore)
    shutil.copytree(ROOT / "policy", context / "policy", ignore=ignore)
    (context / "data" / "eval").mkdir(parents=True)
    shutil.copyfile(ROOT / "data" / "eval" / "index_pins.json", context / "data" / "eval" / "index_pins.json")
    shutil.copytree(layer1, context / "layer1", ignore=shutil.ignore_patterns("manifest.json"))
    (context / "eval" / "gateway").mkdir(parents=True)
    for name in ("__init__.py", "clock.py"):
        shutil.copyfile(ROOT / "eval" / name, context / "eval" / name)
    for name in GATEWAY_CODE:
        shutil.copyfile(ROOT / "eval" / "gateway" / name, context / "eval" / "gateway" / name)
    shutil.copyfile(GATEWAY_IMAGE_DIR / "Dockerfile", context / "Dockerfile")
    linux(f"docker build --quiet -t {GATEWAY_IMAGE} {shlex.quote(linux_path(context))}", timeout=3600)
    return linux(f"docker image inspect --format '{{{{.Id}}}}' {GATEWAY_IMAGE}").stdout.strip()


def public_key(seed_hex: str) -> str:
    """The Ed25519 public key (hex) of a 32-byte seed, as the daemon derives it (RFC 8032)."""
    import hashlib

    digest = hashlib.sha512(bytes.fromhex(seed_hex)).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return receipts._encode(receipts._mul(scalar, receipts.BASE)).hex()


def gateway_config(identity: Identity, episode_start: str, checks: list[str], *, feedback: bool,
                   quarter: str = "2026q4", level: str = "L2") -> dict[str, Any]:
    base = "/opt/medverify-gateway/layer1"
    return {
        "identity": asdict(identity), "episode_start": episode_start, "checks": checks, "feedback": feedback,
        "chart": "/etc/medverify-gateway/chart.json", "seed": "/etc/medverify-gateway/seed.hex",
        "socket": "/run/medverify-gateway/gateway.sock", "state": "/var/lib/medverify", "agent_out": "/agent-out",
        "layer1": {"binary": "/usr/local/bin/medverify-daemon", "index_dir": f"{base}/{quarter}",
                   "icd10_set": f"{base}/icd10cm-FY2027.bin", "quarter": quarter, "level": level},
    }


def materialize(
    destination: Path,
    *,
    name: str,
    chart: dict[str, Any],
    gateway: dict[str, Any],
    seed_hex: str,
    private: Path,
    plan: list[dict[str, Any]],
    canary: str,
    solution_extra: str = "",
) -> Path:
    """Write a Harbor task: the gateway's configuration and seed, the verifier's private inputs
    and the reference solution's plan (see solution/gateway_client.py)."""
    if not NAME.fullmatch(name):
        raise ValueError(f"bad task name {name!r}")
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(TEMPLATE, destination)
    identity = gateway["identity"]
    rollout = "/".join(identity[key] for key in ("run", "task", "arm", "trial"))
    task = destination / "task.toml"
    task.write_text(task.read_text(encoding="utf-8").replace("@TASK_NAME@", name).replace("@CANARY@", canary)
                    .replace("@ROLLOUT@", rollout), encoding="utf-8", newline="\n")
    chart_text = json.dumps(chart, indent=1)
    (destination / "environment" / "chart.json").write_text(chart_text, encoding="utf-8")
    gateway_dir = destination / "environment" / "gateway"
    (gateway_dir / "chart.json").write_text(chart_text, encoding="utf-8")
    (gateway_dir / "gateway.json").write_text(json.dumps(gateway, indent=1), encoding="utf-8")
    (gateway_dir / "seed.hex").write_text(seed_hex + "\n", encoding="ascii", newline="\n")
    shutil.copytree(private, destination / "tests" / "private")
    (destination / "solution" / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    solve = destination / "solution" / "solve.sh"
    solve.write_text(solve.read_text(encoding="utf-8").replace("@SOLUTION_EXTRA@", solution_extra),
                     encoding="utf-8", newline="\n")
    return destination


def read_archive(data: bytes) -> dict[str, Any]:
    """The members of an artifact archive: text for small regular files, else a description."""
    members: dict[str, Any] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for info in tar.getmembers():
            if info.isreg() and info.size <= 1_000_000:
                handle = tar.extractfile(info)
                members[info.name] = handle.read().decode("utf-8", "replace") if handle else ""
            else:
                members[info.name] = {"type": info.type.decode(), "mode": info.mode, "linkname": info.linkname}
    return members


def run(task: Path, job: str, *, agent: str = "oracle", timeout: float = 3600) -> dict[str, Any]:
    """Run one trial and return the verifier's outputs, read from the Linux job directory."""
    if not NAME.fullmatch(job):
        raise ValueError(f"bad job name {job!r}")
    jobs = f"{JOBS}/{job}"
    linux(f"rm -rf {jobs} && mkdir -p {JOBS}")
    result = linux(
        f"cd /tmp && {HARBOR_ENV}/bin/harbor run -p {shlex.quote(linux_path(task))} -a {shlex.quote(agent)} "
        f"-e docker -o {jobs} --job-name {job} -y -n 1 -q",
        timeout=timeout, check=False,
    )
    listing = linux(f"find {jobs} -path '*/verifier/*' -type f -o -path '*/artifacts/*' -type f", check=False)
    outputs: dict[str, Any] = {"harbor_exit": result.returncode, "harbor_output": result.stdout[-4000:],
                               "files": sorted(listing.stdout.split())}
    for path in outputs["files"]:
        # Keyed by the path inside the trial directory, such as verifier/reward.txt.
        marker = next((m for m in ("/verifier/", "/artifacts/") if m in path), None)
        if marker is None:
            continue
        key = path[path.index(marker) + 1 :]
        if path.endswith((".json", ".txt")):
            outputs[key] = linux(f"cat {shlex.quote(path)}", check=False).stdout
        elif path.endswith(ARTIFACT_ARCHIVES):
            encoded = linux(f"base64 -w0 {shlex.quote(path)}", check=False).stdout.strip()
            outputs[key] = read_archive(base64.b64decode(encoded))
    return outputs


def main(argv: list[str] | None = None) -> int:
    version = provision_harbor()
    print(f"harbor {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
