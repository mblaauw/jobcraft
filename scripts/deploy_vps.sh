#!/usr/bin/env bash
# Deploy Jobcraft to a Docker host and restart the app.
#
#   VPS_HOST=user@host ./scripts/deploy_vps.sh
#   SYNC_DATA=1 VPS_HOST=user@host ./scripts/deploy_vps.sh   # first deploy: data + seed
#
# The remote .env.local holds its own credentials and is never uploaded.
# Set up deploy/compose.vps.yml when the host uses an external proxy network.
set -euo pipefail

HOST="${1:-${VPS_HOST:-}}"
if [ -z "$HOST" ]; then
  echo "error: geef een host op: VPS_HOST=user@host $0" >&2
  exit 2
fi
DIR="${VPS_DIR:-apps/jobcraft}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SYNC_DATA="${SYNC_DATA:-0}"
EXCLUDES=(
  --include '.env.example' --exclude '.env*'
  --exclude '.git/' --exclude '.venv/' --exclude '.runtime/'
  --exclude '/data/runtime/' --exclude '__pycache__/' --exclude '.pytest_cache/'
  --exclude '.ruff_cache/' --exclude '.DS_Store' --exclude '*.pyc'
)
if [ "$SYNC_DATA" = "1" ]; then
  echo "== checkpoint sqlite before copying data =="
  if command -v sqlite3 >/dev/null 2>&1 && [ -f data/app.db ]; then
    sqlite3 data/app.db "PRAGMA wal_checkpoint(TRUNCATE);" >/dev/null || true
  fi
else
  # Anchored: app/data/ holds files the app needs and must always be uploaded.
  EXCLUDES+=(--exclude '/data/' --exclude '/seed/')
  echo "== data/ and seed/ are NOT synced (SYNC_DATA=1 to include them) =="
fi

echo "== rsync to $HOST:~/$DIR =="
ssh -o BatchMode=yes "$HOST" "mkdir -p ~/$DIR"
rsync -az --stats "${EXCLUDES[@]}" ./ "$HOST:$DIR/"

echo "== backup before restart =="
# Same script as the daily backup; a failed backup stops the deploy.
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && if [ -f data/app.db ]; then python3 deploy/backup.py --data data --dest ../$(basename "$DIR")-backups --label predeploy --keep 5; else echo 'no database yet'; fi"

echo "== work in flight? =="
# A restart cuts off a running scan or match round; say so before it happens. Never fatal.
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && python3 deploy/inflight.py --data data" || true

echo "== build + restart =="
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && bash -se" <<'REMOTE'
set -euo pipefail
test -s .env.local || { echo 'error: remote .env.local ontbreekt of is leeg' >&2; exit 1; }
chmod 600 .env.local
run_compose() {
  docker compose -f compose.yaml -f deploy/compose.vps.yml "$@" </dev/null
}
BUILD_LOG=$(mktemp)
trap 'rm -f "$BUILD_LOG"' EXIT
if ! run_compose build > "$BUILD_LOG" 2>&1; then
  tail -40 "$BUILD_LOG"
  exit 1
fi
tail -3 "$BUILD_LOG"
run_compose up -d

# A heartbeat from the previous container can still look fresh. Wait for a new one
# after Compose returns. The worker writes every 30 seconds into the shared DB.
started=$(($(date +%s) + 1))
worker_check=$(cat <<'PYTHON'
import os, sqlite3, sys, time
from datetime import datetime
from pathlib import Path

db = Path(os.environ["APP_DATA_DIR"]) / "app.db"
with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1) as con:
    row = con.execute("SELECT value FROM meta WHERE key='worker_heartbeat'").fetchone()
beat = datetime.fromisoformat(row[0]) if row else None
if not beat or not beat.tzinfo or beat.timestamp() < int(sys.argv[1]):
    sys.exit(1)
sys.exit(0 if 0 <= time.time() - beat.timestamp() < 90 else 1)
PYTHON
)
for attempt in $(seq 1 60); do
  sleep 2
  if run_compose exec -T app curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:8080/healthz 2>/dev/null &&
     run_compose exec -T --user app worker python -c "$worker_check" "$started" 2>/dev/null; then
    echo "health=ok worker=ok"
    run_compose ps
    exit 0
  fi
done
run_compose logs --tail=20
echo 'error: de app of de achtergrondwerker werd niet gezond' >&2
exit 1
REMOTE

echo "== done =="
echo "  tunnel:  ssh -N -L 18080:127.0.0.1:18080 $HOST   (http://127.0.0.1:18080)"
echo "  public:  configure your reverse proxy; see deploy/nginx.conf.example"
