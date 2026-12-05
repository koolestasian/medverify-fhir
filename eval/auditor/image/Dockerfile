# Base image for the Layer 2 verifier. scripts/prepare_eval.py auditor assembles its build
# context (the locked project files, the auditor code and the pinned NLI weights) and tags the
# result medverify-eval/auditor:local. Each Harbor task's tests/Dockerfile adds the task's
# private inputs and /tests/test.sh on top. Nothing here reaches the agent environment.
FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv

FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/medverify
COPY pyproject.toml uv.lock ./
# The eval group alone, from the lockfile, into a fixed environment: CPU torch and transformers.
RUN UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --locked --no-install-project --only-group eval --python /usr/local/bin/python3 \
    && rm -rf /root/.cache
COPY eval ./eval
COPY models ./models
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/opt/medverify \
    PYTHONDONTWRITEBYTECODE=1 \
    MEDVERIFY_MODEL_CACHE=/opt/medverify/models \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1
# Fails the build unless the packaged weights match their pins and the label mapping is right.
RUN python -c "from eval.auditor.entailment import NliModel; NliModel()"
