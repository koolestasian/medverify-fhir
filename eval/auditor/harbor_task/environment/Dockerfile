# The agent's environment: the visible chart and an empty output directory. No private
# material, receipts, keys or verifier code is copied here. The gateway's socket is mounted at
# /run/medverify-gateway (see docker-compose.yaml).
FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
COPY chart.json /workspace/chart.json
RUN mkdir -p /workspace/out && chmod 0777 /workspace/out
WORKDIR /workspace
