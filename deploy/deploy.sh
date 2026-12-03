#!/bin/bash
# Deploy Meeting Notes + Slack bot to SPCS once the pool, image repository and EAI are approved.
# Usage: deploy/deploy.sh DB SCHEMA POOL REPO_URL EAI   (e.g. MY_DB MY_SCHEMA MY_POOL <org-acct>.registry.snowflakecomputing.com/my_db/my_schema/repo MN_SLACK_EAI)
# Needs: docker, the `snow` CLI with a connection (MN_SNOW_CONNECTION, default "default"), and secrets in the Keychain (mn slackbot setup).
set -euo pipefail
DB=$1 SCHEMA=$2 POOL=$3 REPO=$4 EAI=$5
CONN=${MN_SNOW_CONNECTION:-default}
DIR="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="$REPO/meeting-notes:$(cd "$DIR" && git rev-parse --short HEAD)"
sql() { snow sql -c "$CONN" -q "$1"; }
kc() { security find-generic-password -s "meeting-notes-slackbot-$1" -a default -w; }

# 1. Secrets (values come from the Keychain, never the command line history).
for pair in BOT_TOKEN:bot-token APP_TOKEN:app-token USER_TOKEN:user-token OWNER_ID:owner-id; do
  name=${pair%%:*} key=${pair#*:}
  value=$(kc "$key" 2>/dev/null || echo "unset")
  sql "CREATE OR REPLACE SECRET $DB.$SCHEMA.MN_SLACK_$name TYPE=GENERIC_STRING SECRET_STRING='${value//\'/\'\'}'" >/dev/null
done

# 2. Image.
snow spcs image-registry login -c "$CONN"
docker build --platform linux/amd64 -f "$DIR/deploy/Dockerfile" -t "$IMAGE" "$DIR"
docker push "$IMAGE"

# 3. Data: latest stage backup is restored into the block volume on first start (see README "SPCS restore").
# 4. Service. Only one bot may hold the Socket Mode connection: stop the laptop bot first.
"$DIR/bin/mn" slackbot uninstall || true
SPEC=$(sed -e "s|<IMAGE>|/${REPO#*/}/meeting-notes:${IMAGE##*:}|" -e "s|<DB>|$DB|g" -e "s|<SCHEMA>|$SCHEMA|g" \
           -e "s|<PUBLIC_HOST>|${MN_PUBLIC_HOST:-}|" "$DIR/deploy/service.yaml")
sql "CREATE SERVICE IF NOT EXISTS $DB.$SCHEMA.MEETING_NOTES IN COMPUTE POOL $POOL
     FROM SPECIFICATION \$\$
$SPEC
\$\$ EXTERNAL_ACCESS_INTEGRATIONS=($EAI) MIN_INSTANCES=1 MAX_INSTANCES=1 AUTO_SUSPEND_SECS=0"
sql "ALTER SERVICE $DB.$SCHEMA.MEETING_NOTES FROM SPECIFICATION \$\$
$SPEC
\$\$"
sql "SHOW ENDPOINTS IN SERVICE $DB.$SCHEMA.MEETING_NOTES"
echo "Set MN_PUBLIC_HOST to the ingress host above and re-run once so the web UI host check allows it."
