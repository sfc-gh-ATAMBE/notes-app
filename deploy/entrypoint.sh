#!/bin/bash
# Web server and Slack bot in one container; if either exits, the container restarts.
set -e
cd /app
python -c "from mn import backup; print('restored', backup.restore())" || echo "restore skipped"
python -m mn.cli serve &
SERVER=$!
python -m mn.cli slackbot run &
BOT=$!
wait -n "$SERVER" "$BOT"
exit 1
