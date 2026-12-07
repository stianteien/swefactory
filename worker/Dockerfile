FROM node:22-bookworm-slim

# pandoc + headless LibreOffice (docx/xlsx/pptx/pdf conversion) with fonts so rendered documents look right
RUN apt-get update \
 && apt-get install -y --no-install-recommends git python3 python3-pip python3-venv curl ca-certificates ripgrep jq \
      pandoc libreoffice-writer libreoffice-calc libreoffice-impress fonts-liberation fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g @anthropic-ai/claude-code

# MCP server that gives the agent web search through the SearXNG instance (SEARXNG_URL, see run.py)
RUN npm install -g mcp-searxng

# Corporate/proxy CA certs (drop *.crt into ./certs/ if your network does TLS inspection)
COPY --from=certs . /usr/local/share/ca-certificates/extra/
RUN update-ca-certificates \
 && cat /usr/local/share/ca-certificates/extra/*.crt > /etc/ssl/extra-ca.pem 2>/dev/null || touch /etc/ssl/extra-ca.pem

# Role library, pinned for reproducibility
ARG AGENCY_REF=main
RUN git clone https://github.com/msitarzewski/agency-agents /opt/agency-agents \
 && git -C /opt/agency-agents checkout "$AGENCY_REF"

COPY run.py /opt/worker/run.py

USER node
ENV HOME=/home/node \
    NODE_EXTRA_CA_CERTS=/etc/ssl/extra-ca.pem \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1 \
    CLAUDE_CODE_ATTRIBUTION_HEADER=0 \
    DISABLE_TELEMETRY=1 \
    CLAUDE_CODE_AUTO_COMPACT_WINDOW=300000 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    PIP_USER=1 PIP_BREAK_SYSTEM_PACKAGES=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    NPM_CONFIG_PREFIX=/home/node/.npm-global \
    NODE_PATH=/home/node/.npm-global/lib/node_modules \
    PATH=/home/node/.local/bin:/home/node/.npm-global/bin:$PATH
WORKDIR /work
ENTRYPOINT ["python3", "/opt/worker/run.py"]
