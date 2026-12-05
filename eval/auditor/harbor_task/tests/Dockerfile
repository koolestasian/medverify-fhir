# The dedicated verifier image. Harbor does not upload tests/ into it, so /tests/test.sh and the
# private inputs (G_i, the pinned Layer 1 identity and public key) are baked in here.
FROM medverify-eval/auditor:local
COPY private /private
COPY --chmod=755 test.sh /tests/test.sh
