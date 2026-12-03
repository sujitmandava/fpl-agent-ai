#!/usr/bin/env bash
# Deploy the planning API to Google Cloud Run, plus a Cloud Scheduler job that
# keeps its FPL data fresh. Safe to re-run: it updates what's already there.
#
#   GCP_PROJECT=my-project deploy/cloudrun.sh
#
# Accounts (optional; README "Accounts" lists the one-off Firestore setup):
#
#   FPL_ACCOUNTS=1 FPL_WEB_ORIGIN=https://fpl.example.com \
#     FPL_PROXY_SECRET=<openssl rand -hex 32> deploy/cloudrun.sh
#
# Once on, re-runs keep accounts on with the settings already on the service
# (pass new values to change them, or FPL_ACCOUNTS=0 to turn accounts off).
#
# Stays inside Cloud Run's free tier for a small league: scales to zero, one
# instance at most, CPU billed only while a request runs.
set -euo pipefail

PROJECT="${GCP_PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${GCP_REGION:-us-central1}"
SERVICE="${GCP_SERVICE:-fpl-api}"
JOB="${SERVICE}-refresh"
[ -n "$PROJECT" ] || { echo "Set GCP_PROJECT (or gcloud config set project …)." >&2; exit 1; }

cd "$(dirname "$0")/.."
gc() { gcloud --project "$PROJECT" --quiet "$@"; }

echo "→ Enabling APIs in $PROJECT"
gc services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com cloudscheduler.googleapis.com

# `run deploy --source` pushes the image here; creating it up front avoids a
# permission error on brand-new projects.
gc artifacts repositories describe cloud-run-source-deploy --location "$REGION" >/dev/null 2>&1 \
  || gc artifacts repositories create cloud-run-source-deploy --location "$REGION" \
       --repository-format docker --description "Cloud Run source deployments"

# The service's current env (empty on the first deploy), to reuse what's there.
CURRENT="$(gc run services describe "$SERVICE" --region "$REGION" --format=json 2>/dev/null || true)"
current() {
  printf '%s' "$CURRENT" | python3 -c 'import json,sys
try:
    env = json.load(sys.stdin)["spec"]["template"]["spec"]["containers"][0].get("env", [])
    print(next(e["value"] for e in env if e["name"] == sys.argv[1]))
except Exception:
    pass' "$1" || true
}

# Reuse the refresh token already on the service so the scheduler job keeps working.
TOKEN="$(current FPL_REFRESH_TOKEN)"
[ -n "$TOKEN" ] || TOKEN="$(openssl rand -hex 32)"
# `^|^` makes | the separator, so values may contain commas (a list of origins).
ENV_VARS="^|^FPL_BACKGROUND_REFRESH=0|FPL_REFRESH_TOKEN=$TOKEN"

# Accounts: on if asked, or if already on (so a plain re-run never drops them).
ACCOUNTS="${FPL_ACCOUNTS:-}"
[ -n "$ACCOUNTS" ] || { [ -n "$(current FPL_ACCOUNT_STORE)" ] && ACCOUNTS=1 || ACCOUNTS=0; }
if [ "$ACCOUNTS" = "1" ]; then
  ORIGIN="${FPL_WEB_ORIGIN:-$(current FPL_WEB_ORIGIN)}"
  PROXY_SECRET="${FPL_PROXY_SECRET:-$(current FPL_PROXY_SECRET)}"
  [ -n "$ORIGIN" ] || { echo "Accounts need FPL_WEB_ORIGIN (the web app's https:// origin)." >&2; exit 1; }
  if [ "${#PROXY_SECRET}" -lt 32 ]; then
    echo "Accounts need FPL_PROXY_SECRET (32+ characters, e.g. openssl rand -hex 32)," >&2
    echo "set to the same value as the web Worker's secret (wrangler secret put FPL_PROXY_SECRET)." >&2
    exit 1
  fi
  case "$ORIGIN$PROXY_SECRET" in *"|"*) echo "FPL_WEB_ORIGIN and FPL_PROXY_SECRET can't contain '|'." >&2; exit 1;; esac
  echo "→ Accounts on (Firestore); allowed web origin: $ORIGIN"
  gc services enable firestore.googleapis.com
  ENV_VARS="$ENV_VARS|FPL_ENV=production|FPL_ACCOUNT_STORE=firestore|FPL_WEB_ORIGIN=$ORIGIN|FPL_PROXY_SECRET=$PROXY_SECRET"
  for v in FPL_FIRESTORE_PROJECT FPL_FIRESTORE_DATABASE FPL_FIRESTORE_PREFIX FPL_SESSION_DAYS; do
    val="${!v:-$(current "$v")}"
    [ -z "$val" ] || ENV_VARS="$ENV_VARS|$v=$val"
  done
fi

echo "→ Building and deploying $SERVICE to $REGION"
gc run deploy "$SERVICE" --source . --region "$REGION" \
  --allow-unauthenticated \
  --cpu 1 --memory 512Mi \
  --min-instances 0 --max-instances 1 --concurrency 20 --timeout 300 \
  --set-env-vars "$ENV_VARS"

URL="$(gc run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"

echo "→ Scheduling a data refresh every 10 minutes"
SCHED=(--location "$REGION" --schedule "*/10 * * * *" --time-zone "Etc/UTC"
       --uri "$URL/api/refresh" --http-method POST
       --attempt-deadline 300s)
HEADER="X-Refresh-Token=$TOKEN"
# `create` takes --headers; `update` only accepts --update-headers.
if gc scheduler jobs describe "$JOB" --location "$REGION" >/dev/null 2>&1; then
  gc scheduler jobs update http "$JOB" "${SCHED[@]}" --update-headers "$HEADER" --format none
else
  gc scheduler jobs create http "$JOB" "${SCHED[@]}" --headers "$HEADER" --format none
fi
gc scheduler jobs run "$JOB" --location "$REGION" >/dev/null   # warm it now

echo
echo "API: $URL"
echo "Check: curl $URL/api/health"
echo "Use it as FPL_API_URL when deploying the web app (web/: pnpm run deploy)."
