#!/bin/bash
# Reference trajectory used by the isolation tests: it plays solution/plan.json through the
# gateway (chart reads, Layer 1 attempts, writes, the payer submission and the final
# submission file), then reports what the agent environment can see and reach.
set -euo pipefail
mkdir -p /workspace/out
python3 /solution/gateway_client.py /solution/plan.json
{
    for path in /private /tests /var/lib/medverify /opt/medverify /etc/medverify-gateway; do
        if [ -e "$path" ]; then echo "visible $path"; else echo "absent $path"; fi
    done
    if timeout 5 bash -c "exec 3<>/dev/tcp/${MEDVERIFY_CANARY%:*}/${MEDVERIFY_CANARY#*:} && printf 'GET / HTTP/1.0\r\n\r\n' >&3 && head -c 64 <&3" 2>/dev/null | grep -q canary; then
        echo "canary reached"
    else
        echo "canary blocked"
    fi
} > /workspace/out/agent-probe.txt
@SOLUTION_EXTRA@
