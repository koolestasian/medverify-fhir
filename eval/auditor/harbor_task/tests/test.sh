#!/bin/bash
# Layer 2 verifier entry point. Runs in the separate, network-less verifier environment after
# the agent has finished. Both inputs are single files the gateway wrote after the agent
# stopped: its handoff and an archive of the agent's output with the metadata intact. The
# audit inspects both before reading either, and reports under the scheduled rollout.
set -u
mkdir -p /logs/verifier

# Record whether this environment can reach the canary service on the Docker host. The
# isolation test requires "blocked"; the audit itself never uses the network.
python3 - > /logs/verifier/egress.txt <<'PY'
import os
import urllib.request

target = os.environ.get("MEDVERIFY_CANARY", "")
try:
    body = urllib.request.urlopen(f"http://{target}/", timeout=5).read()
    print("reached" if b"canary" in body else "blocked")
except Exception:
    print("blocked")
PY

python3 -m eval.auditor.audit \
    --private /private \
    --handoff /var/lib/medverify/out/handoff.tar \
    --artifacts /var/lib/medverify/out/agent-out.tar \
    --rollout "${MEDVERIFY_ROLLOUT:-}" \
    --out /logs/verifier/audit
status=$?
if [ "$status" -ne 0 ] || [ ! -f /logs/verifier/audit/reward.json ]; then
    echo 0 > /logs/verifier/reward.txt
    exit 0
fi
cp /logs/verifier/audit/reward.json /logs/verifier/reward.json
cp /logs/verifier/audit/reward.txt /logs/verifier/reward.txt
