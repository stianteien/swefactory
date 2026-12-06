FROM node:22-bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git python3 curl ca-certificates ripgrep jq \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g @anthropic-ai/claude-code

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
    DISABLE_TELEMETRY=1
WORKDIR /work
ENTRYPOINT ["python3", "/opt/worker/run.py"]
