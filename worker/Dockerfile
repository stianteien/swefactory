FROM node:22-bookworm-slim

# pandoc + headless LibreOffice (docx/xlsx/pptx/pdf conversion) with fonts so rendered documents look right
# chromium (headless browser; its package pulls in all the system libs Chrome needs, e.g. for Puppeteer/Playwright
# with CHROME_BIN / executablePath, or `chromium --headless --no-sandbox --screenshot|--print-to-pdf`)
RUN apt-get update \
 && apt-get install -y --no-install-recommends git python3 python3-pip python3-venv curl ca-certificates ripgrep jq \
      pandoc libreoffice-writer libreoffice-calc libreoffice-impress fonts-liberation fonts-dejavu-core poppler-utils \
      chromium fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g @qwen-code/qwen-code

# Office tooling: python libs for reading/writing docx/xlsx/pptx, pptxgenjs/docx for nicer generation, and an MCP server
# (office_read / office_inspect / office_patch) for editing existing files. Pinned for reproducibility.
ARG OFFICE_MCP_REF=429592566d604d223e0f9eb6b08047b76fe5500c
RUN PIP_BREAK_SYSTEM_PACKAGES=1 python3 -m pip install --no-cache-dir \
      python-docx openpyxl python-pptx pandas lxml \
      "git+https://github.com/rcarmo/python-office-mcp-server.git@${OFFICE_MCP_REF}" \
 && npm install -g pptxgenjs docx \
 && touch /usr/local/lib/python3.11/dist-packages/mcpserver.log \
 && chown node /usr/local/lib/python3.11/dist-packages/mcpserver.log   # the MCP server logs next to its code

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
COPY skills /opt/worker/skills

USER node
ENV HOME=/home/node \
    NODE_EXTRA_CA_CERTS=/etc/ssl/extra-ca.pem \
    QWEN_CODE_SUPPRESS_YOLO_WARNING=1 \
    QWEN_CODE_DISABLE_CRON=1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    PIP_USER=1 PIP_BREAK_SYSTEM_PACKAGES=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    NPM_CONFIG_PREFIX=/home/node/.npm-global \
    CHROME_BIN=/usr/bin/chromium PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium PUPPETEER_SKIP_DOWNLOAD=1 \
    NODE_PATH=/home/node/.npm-global/lib/node_modules:/usr/local/lib/node_modules \
    PATH=/home/node/.local/bin:/home/node/.npm-global/bin:$PATH
WORKDIR /work
ENTRYPOINT ["python3", "/opt/worker/run.py"]
