#!/bin/sh
# Runs `crp`. One job: point the default provider (ollama) at the Mac/PC the container runs on,
# unless the user chose another address or another provider.
# Compose passes LLM_PROVIDER / LLM_BASE_URL empty when they are not set; empty means unset here,
# so the values in the mounted .env still apply.
for v in LLM_PROVIDER LLM_BASE_URL; do
    eval "val=\${$v:-}"
    [ -n "$val" ] || unset "$v"
done
case "${LLM_PROVIDER:-ollama}" in
    ollama) : "${LLM_BASE_URL=${CRP_OLLAMA_URL:-http://host.docker.internal:11434}}"; export LLM_BASE_URL ;;
esac
exec crp "$@"
