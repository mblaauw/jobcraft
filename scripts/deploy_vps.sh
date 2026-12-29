#!/usr/bin/env bash
# Deploy Jobcraft to a Docker host and restart the app.
#
#   VPS_HOST=user@host ./scripts/deploy_vps.sh
#   SYNC_DATA=1 VPS_HOST=user@host ./scripts/deploy_vps.sh   # first deploy: data + seed
#   FULL_COPY=1 VPS_HOST=user@host ./scripts/deploy_vps.sh   # stop first and copy all of data/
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
FULL_COPY="${FULL_COPY:-0}"
case "$DIR" in ""|/*|*..*|*[!a-zA-Z0-9_./-]*|.|./*|*/.|*/./*) echo "Invalid relative deployment directory" >&2; exit 2 ;; esac
case "$SYNC_DATA" in 0|1) ;; *) echo "Invalid SYNC_DATA" >&2; exit 2 ;; esac
case "$FULL_COPY" in 0|1) ;; *) echo "Invalid FULL_COPY" >&2; exit 2 ;; esac
# One commit for everything below, even when the checkout moves while this runs.
REV="$(git rev-parse HEAD)"
echo "== deploying $(git log -1 --format='%h %s' "$REV" | cut -c1-80) =="

# Never walk the working tree. In particular ignored recovery copies may sit beside data/.
umask 077
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
(
  # The source tree will be read by the unprivileged user in the image.
  umask 022
  mkdir "$stage/source"
  git archive "$REV" -- .dockerignore Dockerfile compose.yaml pyproject.toml uv.lock \
    app docker deploy prompts seeds .opencode/skills | tar -xf - -C "$stage/source"
)
if [ "$SYNC_DATA" = "1" ]; then
  # First installation only. No raw database copy or unchecked checkpoint.
  (cd "$stage/source" && python3 -B -m deploy.privacy --data "$ROOT/data" --clean-copy "$stage/initial.tgz")
  mkdir "$stage/seed"
  for name in dossier.md profile-sketch.md strategy.md cv.docx photo.jpg; do
    if [ -f "seed/$name" ]; then
      test ! -L seed && test ! -L "seed/$name" || exit 1
      cp "seed/$name" "$stage/seed/"
    fi
  done
fi
echo "== sync committed source =="
# The containers own private files as UID 1000. The host backup must retain access.
ssh -o BatchMode=yes "$HOST" 'case "$(id -u)" in 0|1000) exit 0 ;; *) echo "Use a deployment account with access to UID 1000 files" >&2; exit 1 ;; esac'
echo "== check server settings =="
# The new Compose files against the settings on the host, before anything there changes.
git archive -o "$stage/settings-check.tar" "$REV" -- compose.yaml deploy/compose.vps.yml deploy/preflight.sh
ssh -o BatchMode=yes "$HOST" 'new=$(mktemp -d) && tar -xf - -C "$new" && bash "$new/deploy/preflight.sh" "$new" ~/'"$DIR"'; code=$?; rm -rf "$new"; exit $code' < "$stage/settings-check.tar"
ssh -o BatchMode=yes "$HOST" "mkdir -p ~/$DIR"
rsync -az --stats "$stage/source/" "$HOST:$DIR/"
# Remove code this commit no longer has, one code folder at a time. Never at the top
# level: data/, seed/ and the environment files live there.
for folder in app docker deploy prompts seeds .opencode/skills; do
  rsync -az --delete --itemize-changes "$stage/source/$folder/" "$HOST:$DIR/$folder/" > "$stage/removed"
  grep '^\*deleting' "$stage/removed" | sed "s|^\*deleting *|  removed $folder/|" || true
done
if [ "$SYNC_DATA" = "1" ]; then
  # mkdir provides a no-replace guard even if another deployment races us.
  ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && umask 077 && test ! -e seed && mkdir data && mkdir seed && tar -xzf - -C data" < "$stage/initial.tgz"
  rsync -az "$stage/seed/" "$HOST:$DIR/seed/"
  ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && if [ \"\$(id -u)\" = 0 ]; then chown -R 1000:1000 seed; fi"
fi

echo "== backup before restart =="
# Same script as the daily backup; a failed backup stops the deploy.
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && if [ -f data/app.db ]; then python3 deploy/backup.py --data data --dest ../$(basename "$DIR")-backups --label predeploy --keep 5; else echo 'no database yet'; fi"

echo "== work in flight? =="
# A restart cuts off a running scan or match round; say so before it happens. Never fatal.
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && python3 deploy/inflight.py --data data" || true

echo "== build + restart =="
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && FULL_COPY=$FULL_COPY REVISION=$REV bash -se" <<'REMOTE'
set -euo pipefail
test -s .env.local || { echo 'error: remote .env.local ontbreekt of is leeg' >&2; exit 1; }
chmod 600 .env.local
run_compose() {
  docker compose -f compose.yaml -f deploy/compose.vps.yml "$@" </dev/null
}
BUILD_LOG=$(mktemp)
down=""  # "stopped": this script stopped the app; "replacing": the new version was being started
copy=""
finish() {
  code=$?
  set +e
  rm -f "$BUILD_LOG" ${copy:+"$copy.part"}
  if [ -n "$down" ]; then
    # Never leave the app stopped behind a failed or interrupted deploy. A killed shell or
    # a reboot of the host at this point is beyond a handler: check the app afterwards.
    echo '!! afgebroken: de containers worden weer gestart...' >&2
    if ! run_compose start >/dev/null 2>&1; then
      echo '!! de app staat mogelijk UIT. Start hem op de host met: docker compose -f compose.yaml -f deploy/compose.vps.yml up -d' >&2
    elif [ "$down" = stopped ]; then
      echo '!! de vorige versie draait weer; controleer met docker compose ps' >&2
    else
      echo '!! gestart wat er stond. Dat kan deels de nieuwe versie zijn: controleer met docker compose ps en de logs' >&2
    fi
  fi
  exit "$code"
}
trap finish EXIT
# A lost connection must not end this shell between stopping and starting the app.
trap '' HUP PIPE
# Give the image the app runs now a second name with a fresh stamp, so the newest roll-back
# names are always the images that ran last. `docker tag jobcraft:rollback-<stamp>
# jobcraft:local` and `up -d` bring that code back; the data stays as it is. Never fatal.
current=$(run_compose ps -aq app 2>/dev/null) || current=""
image=""
[ -z "$current" ] || image=$(docker inspect -f '{{.Image}}' "${current%%[[:space:]]*}" 2>/dev/null) || image=""
if [ -n "$image" ]; then
  fresh="rollback-$(date -u +%Y%m%dT%H%M%SZ)"
  if docker tag "$image" "jobcraft:$fresh"; then
    known=$(docker images jobcraft --no-trunc --format '{{.Tag}} {{.ID}}') || known=""
    older=$(awk -v image="$image" -v fresh="$fresh" '$1 ~ /^rollback-/ && $2 == image && $1 != fresh {print "jobcraft:" $1}' <<<"$known")
    beyond=$(awk -v image="$image" '$1 ~ /^rollback-/ && $2 != image {print $1}' <<<"$known" | sort -r | tail -n +3 | sed 's/^/jobcraft:/')
    for name in $older $beyond; do docker rmi "$name" >/dev/null 2>&1 || true; done
  else
    echo '!! het draaiende image kreeg geen terugvalnaam; de deploy gaat door' >&2
  fi
fi
if [ "$FULL_COPY" = 1 ]; then
  # Everything under data/, logs and sign-ins included, while nothing writes to it. The app
  # stays down until the new version starts. Full copies are never removed here: a retry
  # after a bad upgrade must not push out the copy from before it.
  test -d data && test ! -L data || { echo 'error: data/ is geen gewone map' >&2; exit 1; }
  backups="../$(basename "$PWD")-backups"
  copy="$backups/jobcraft-full-$(date -u +%Y%m%dT%H%M%SZ).tgz"
  down=stopped
  run_compose stop
  (umask 077 && mkdir -p "$backups" && tar -czf "$copy.part" data && mv "$copy.part" "$copy")
  echo "full copy: $copy ($(ls "$backups"/jobcraft-full-*.tgz | wc -l | tr -d ' ') kept; remove old ones yourself)"
fi
if ! run_compose build > "$BUILD_LOG" 2>&1; then
  tail -40 "$BUILD_LOG"
  exit 1
fi
tail -3 "$BUILD_LOG"
# `up -d` removes the old containers before it starts the new ones.
down=replacing
run_compose up -d
down=""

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
    # Which commit runs here, written only once it does.
    echo "$REVISION $(date -u +%Y-%m-%dT%H:%M:%SZ)" > REVISION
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
