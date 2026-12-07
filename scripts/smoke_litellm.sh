#!/usr/bin/env bash
# Verifies the LiteLLM gateway works for Qwen Code: raw /v1/chat/completions call, then `qwen -p` inside the worker image.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a

echo "== 1/2 raw /v1/chat/completions ($LITELLM_BASE_URL, model $MODEL_DEFAULT)"
curl -sS -f "$LITELLM_BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $LITELLM_AUTH_TOKEN" \
  -H "content-type: application/json" \
  -d "{\"model\":\"$MODEL_DEFAULT\",\"max_tokens\":32,\"messages\":[{\"role\":\"user\",\"content\":\"Reply with OK\"}]}"
echo

echo "== 2/2 qwen -p inside worker image"
docker compose --profile build build worker
docker compose --profile build run --rm --no-deps --entrypoint qwen worker -p "Reply with OK"
