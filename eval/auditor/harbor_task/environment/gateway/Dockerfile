# The task's gateway: the base image from scripts/prepare_eval.py auditor, plus this task's
# configuration, its chart (the EHR the gateway serves) and the Layer 1 signing seed, whose
# public key only the verifier image holds.
FROM medverify-eval/gateway:local
COPY --chmod=0400 seed.hex /etc/medverify-gateway/seed.hex
COPY --chmod=0444 gateway.json chart.json /etc/medverify-gateway/
