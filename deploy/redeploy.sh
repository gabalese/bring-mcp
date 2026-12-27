#!/bin/sh
# Redeploy the server from origin/main: the only thing the deploy key may run.
#
# Install it outside the checkout, so a pull can't change it while it runs:
#   install -m 755 deploy/redeploy.sh ~/bin/bring-mcp-redeploy
# and give the deploy key this single command in ~/.ssh/authorized_keys:
#   restrict,command="/home/USER/bin/bring-mcp-redeploy" ssh-ed25519 AAAA... bring-mcp-deploy
# See "Automatic deploys" in docs/hosting.md.
set -eu

cd "${BRING_MCP_DIR:-$HOME/bring-mcp}"

[ "$(git rev-parse --abbrev-ref HEAD)" = main ] || { echo "the checkout is not on main" >&2; exit 1; }
git fetch --quiet origin main
git merge --quiet --ff-only origin/main
echo "deploying $(git log --oneline -1)"

docker compose up -d --build --quiet-pull 2>&1 | tail -n 5

# The container needs a few seconds to answer.
tries=0
until curl -fsS -m 5 http://127.0.0.1:8765/health >/dev/null 2>&1; do
    tries=$((tries + 1))
    [ "$tries" -lt 30 ] || { echo "the server did not answer on /health" >&2; exit 1; }
    sleep 2
done
echo "healthy"
