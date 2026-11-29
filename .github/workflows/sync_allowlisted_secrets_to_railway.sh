#!/usr/bin/env bash
set -euo pipefail

if (($# != 0)); then
  echo "error: this script accepts no arguments; the sync set is hard-coded" >&2
  exit 2
fi

if [[ -z "${RAILWAY_API_TOKEN:-}" && -z "${RAILWAY_TOKEN:-}" ]]; then
  echo "error: RAILWAY_API_TOKEN or RAILWAY_TOKEN must be provided" >&2
  exit 2
fi

readonly ALLOWLIST=(
  ADMIN_PASSWORD
  BACK4APP_API
  CLOUDFLARE_ACCOUNT_ID
  CLOUDFLARE_ACCOUNT_ID_2
  CLOUDFLARE_API_TOKEN
  CLOUDFLARE_API_TOKEN_2
  COHERE_TRIAL_KEY
  GEMINI_API_KEY
  GEMINI_API_KEY_2
  GEMINI_API_KEY_3
  GEMINI_API_KEY_4
  GEMINI_API_KEY_5
  GOOGLE_CONTRAILS_API_KEY
  GROQ_KEY
  GROQ_KEY_2
  GROQ_KEY_3
  GROQ_KEY_4
  GROQ_KEY_5
  MISTRAL_API
  MISTRAL_API_2
  MISTRAL_API_3
  MISTRAL_API_4
  MISTRAL_API_5
  MONGO_URI
  NF_API_TOKEN
  OPENROUTER_API
  OPENSKY_1
  OPENSKY_2
  OPENSKY_3
  OPENSKY_4
  OPENSKY_5
  TELEGRAM_BOT_TOKEN
)

missing=()
for name in "${ALLOWLIST[@]}"; do
  if [[ ! -v "$name" || -z "${!name}" ]]; then
    missing+=("$name")
  fi
done

if ((${#missing[@]} != 0)); then
  printf 'error: refusing partial sync; missing allowlisted secret(s):' >&2
  printf ' %s' "${missing[@]}" >&2
  printf '\n' >&2
  exit 3
fi

python3 .github/workflows/railway_target_resolver.py \
  --provision \
  --write-github-env \
  --upsert-vars "${ALLOWLIST[@]}" \
  --delete-vars AI_OPS_GITHUB_DR_TOKEN
