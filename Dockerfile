# Optional container build (the documented Azure path is the VM in AZURE_ARCHITECTURE.md).
# Base image is from Red Hat's registry (project policy): `podman login registry.redhat.io` first.
FROM registry.redhat.io/ubi9/python-312-minimal:latest

WORKDIR /opt/app-root/src

COPY --chown=1001:0 pyproject.toml uv.lock README.md ./
COPY --chown=1001:0 src ./src
COPY --chown=1001:0 config ./config

RUN pip install --no-cache-dir uv \
 && uv sync --frozen --no-dev --no-editable

ENV PATH="/opt/app-root/src/.venv/bin:${PATH}" \
    BIND_HOST=127.0.0.1 \
    PORT=8080 \
    DB_PATH=/data/ndr_agent.db

# Non-root. Mount a writable volume at /data; everything else can be read-only.
USER 1001
VOLUME ["/data"]

# The app never binds all interfaces, so run with host networking and let Caddy (TLS) proxy to 127.0.0.1:
#   podman run --network host --read-only --cap-drop=ALL --security-opt no-new-privileges \
#     --env-file /etc/ndr-rescue-agent/ndr.env -v ndr-data:/data:Z ndr-rescue-agent
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/health',timeout=3)"

CMD ["ndr-rescue-agent"]
