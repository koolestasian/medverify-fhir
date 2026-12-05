"""The pull-request workflow runs every evaluation suite, after the preparation it needs."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def job(name: str) -> str:
    """The text of one job in the workflow: from its key to the next job's key."""
    text = WORKFLOW.read_text(encoding="utf-8")
    start = re.search(rf"^  {re.escape(name)}:\n", text, re.MULTILINE)
    assert start is not None, f"no {name} job"
    following = re.search(r"^  [A-Za-z0-9_-]+:\n", text[start.end():], re.MULTILINE)
    return text[start.start(): start.end() + following.start()] if following else text[start.start():]


def test_every_evaluation_suite_runs_in_pull_request_ci() -> None:
    """Regression (P1): pytest's testpaths cover tests/ only, and CI added just two of the seven
    V3-B suites, so the auditor, Harbor and sandbox suites never ran on a pull request."""
    body = job("eval-v3b")
    assert "needs: hygiene" in body and "needs.hygiene.outputs.code == 'true'" in body
    suites = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "eval" / "tests").glob("test_*.py"))
    assert suites, "no evaluation suites found"
    prepared = body.index("python scripts/prepare_eval.py auditor")
    for suite in suites:
        assert suite in body, f"{suite} is not run by the eval-v3b job"
        assert body.index(suite) > prepared, f"{suite} runs before scripts/prepare_eval.py auditor"
    assert "python scripts/inspect_release.py data eval/kb/corpus" in body
    # Nothing in the job may let a failing suite pass.
    assert "continue-on-error" not in body and "|| true" not in body
