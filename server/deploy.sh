#!/usr/bin/env bash
# Copies your latest changes to the server and restarts what's affected, then runs one sync.
# Usage (from anywhere):  server/deploy.sh
set -euo pipefail
# Your server's address lives in server/local.env (not in git), e.g.  JAF_SERVER=ubuntu@203.0.113.10
[ -f "$(dirname "$0")/local.env" ] && . "$(dirname "$0")/local.env"
SERVER="${JAF_SERVER:?Set JAF_SERVER in server/local.env (e.g. JAF_SERVER=ubuntu@<server-ip>)}"
cd "$(dirname "$0")/.."
python3 -I server/test_jaf_sync.py >/dev/null || { echo "Tests failed: not deploying (python3 -I server/test_jaf_sync.py)"; exit 1; }
python3 -I server/test_web_login.py >/dev/null || { echo "Tests failed: not deploying (python3 -I server/test_web_login.py)"; exit 1; }

scp -q server/jaf_sync.py server/jaf_whatsapp.py server/jaf_ai.py server/jaf_transcribe.py server/jaf_backup.py "$SERVER":~/jaf-sync/
scp -q -r jaf-tracker "$SERVER":~/                 # the website reuses the extension's pages
scp -q server/web.py server/web-shim.js server/device-session.js server/sw.js "$SERVER":~/jaf-web/
ssh "$SERVER" '
  systemctl --user restart jaf-web
  systemctl --user is-enabled --quiet jaf-whatsapp && systemctl --user restart jaf-whatsapp
  ~/jaf-sync/wa-venv/bin/python -I ~/jaf-sync/jaf_sync.py sync
'
