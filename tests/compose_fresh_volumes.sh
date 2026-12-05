#!/usr/bin/env bash
# Start the Layer 1 Compose service exactly as sandbox/compose.eval.yaml defines it, on fresh
# named volumes of a new project, and drive it from a separate runner container. Run as root
# (the key file must belong to uid 65532, the daemon's user).
#
#   bash tests/compose_fresh_volumes.sh REPO PROJECT OUT   < "seed\ntoken\n"
#
# The seed and token arrive on standard input only. Writes OUT/summary.json (the probe's
# summary), OUT/public.key and OUT/<receipt>.cose for each receipt the probe recorded.
set -euo pipefail
repo=$1 project=$2 out=$3
read -r seed
read -r token
# Standard input written in text mode on Windows ends each line with CR LF.
seed=${seed%$'\r'} token=${token%$'\r'}
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 2; }
python_image=python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
busybox_image=busybox:1.37-musl@sha256:f6a95d611e0a8780fabdb2aec43e31275b2720dfefa3e41b16835bfc42454478

work=$(mktemp -d)
compose() { docker compose -p "$project" -f "$repo/sandbox/compose.eval.yaml" "$@"; }
cleanup() {
    compose down --volumes --remove-orphans >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

# The configuration from the example template, with this run's token digest; the key owned by
# the daemon's user with mode 0600, as the compose file documents.
chmod 0755 "$work"
token_sha=$(printf %s "$token" | sha256sum | cut -d' ' -f1)
sed "s/^runner_token_sha256 = .*/runner_token_sha256 = \"$token_sha\"/" \
    "$repo/sandbox/layer1.daemon.example.toml" > "$work/daemon.toml"
chmod 0644 "$work/daemon.toml"
(umask 077 && printf '%s\n' "$seed" > "$work/signing.key")
chown 65532:65532 "$work/signing.key"
chmod 0600 "$work/signing.key"
export MEDVERIFY_LAYER1_CONFIG="$work/daemon.toml" MEDVERIFY_LAYER1_KEY="$work/signing.key"

for volume in layer1-socket layer1-audit; do
    if docker volume inspect "${project}_${volume}" >/dev/null 2>&1; then
        echo "volume ${project}_${volume} already exists" >&2
        exit 1
    fi
done
compose up -d --build --wait --wait-timeout 600 layer1
compose logs --no-color layer1 | grep -o 'medverify-daemon public key [0-9a-f]*' | head -1 | awk '{print $4}' \
    > "$work/public.key"
test -s "$work/public.key"

# A runner container as the daemon's user, on the socket volume only, with no network.
printf %s "$token" | docker run --rm -i --network none --read-only --user 65532:65532 \
    -v "${project}_layer1-socket:/run/medverify-socket" -v "$repo:/repo:ro" "$python_image" \
    python3 /repo/tests/daemon_probe.py --unix /run/medverify-socket/layer1.sock --token-stdin \
    --run run-compose > "$work/summary.json"

mkdir -p "$out"
for id in $(python3 -c 'import json, sys; print(" ".join(json.load(open(sys.argv[1]))["receipts"]))' "$work/summary.json"); do
    docker run --rm --network none --user 65532:65532 -v "${project}_layer1-audit:/audit:ro" "$busybox_image" \
        cat "/audit/$id/receipt.cose" > "$out/$id.cose"
done
cp "$work/summary.json" "$work/public.key" "$out/"
chmod -R a+rwX "$out"
echo "compose fresh volumes passed"
