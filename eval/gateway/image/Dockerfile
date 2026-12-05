# Base image for the trusted gateway service of a Harbor task. scripts/prepare_eval.py auditor
# assembles its build context (the daemon sources, the pinned Layer 1 tables and the gateway
# code) and tags the result medverify-eval/gateway:local. Each task's environment/gateway/
# Dockerfile adds that task's configuration, chart and signing seed on top. The agent's
# container never runs this image.
FROM rust:1-slim-bookworm@sha256:bb875b0f8ce726053e259034848c471840e96bfe591fd52556178ae9a05e6126 AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY crates crates
COPY policy policy
COPY data/eval/index_pins.json data/eval/index_pins.json
RUN cargo build --locked --release -p medverify-daemon \
    && install -d -m 0700 /out/var/lib/medverify \
    && install -d -m 0755 /out/run/medverify-gateway

FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
COPY --from=build /src/target/release/medverify-daemon /usr/local/bin/medverify-daemon
COPY layer1 /opt/medverify-gateway/layer1
COPY eval /opt/medverify-gateway/eval
# Copying the parents carries each directory's own mode into the image (0700 for the gateway's
# state, 0755 for the socket the agent connects to), so a fresh named volume starts that way.
COPY --from=build /out/var/lib/ /var/lib/
COPY --from=build /out/run/ /run/
RUN chmod -R a-w,go-rwx /opt/medverify-gateway
ENV PYTHONPATH=/opt/medverify-gateway \
    PYTHONDONTWRITEBYTECODE=1
