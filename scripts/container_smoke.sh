#!/usr/bin/env bash
# Build and run the real web and worker containers on throwaway data, with AI off.
# Needs Docker. Refuses to run where a real .env.local or data folder exists.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -e .env.local ] || [ -e data ] || [ -e seed ]; then
  echo "error: .env.local, data/ of seed/ bestaat al; draai dit in een schone checkout" >&2
  exit 2
fi
# Use only a temporary Compose project, even in a checkout with the same
# directory name as another installation. Docker assigns both loopback ports.
work=$(mktemp -d "${TMPDIR:-/tmp}/jobcraft-smoke-XXXXXXXXXXXX")
project=$(basename "$work" | tr '[:upper:]' '[:lower:]')
export SMOKE_ROOT="$PWD" JOBCRAFT_PORT=0 SMOKE_IMAGE="$project:local"
compose() {
  docker compose -p "$project" --env-file "$work/.env.local" -f "$work/compose.yaml" -f "$work/smoke.yaml" "$@"
}
built=0
cleanup() {
  result=$?
  if [ "$built" = 1 ]; then
    if [ "$result" != 0 ]; then compose logs --tail=40 || true; fi
    compose down --volumes || result=1
    docker image rm "$SMOKE_IMAGE" || result=1
  fi
  rm -rf "$work"
  exit "$result"
}
trap cleanup EXIT
cp compose.yaml "$work/compose.yaml"
mkdir "$work/seed"
{ echo 'server { listen 80;'; cat deploy/nginx.conf.example; echo '}'; } > "$work/default.conf"
cat > "$work/smoke.yaml" <<'YAML'
services:
  app:
    build:
      context: ${SMOKE_ROOT}
    image: ${SMOKE_IMAGE}
    volumes:
      - scratch:/data
    networks:
      default:
        aliases: [jobcraft]
  worker:
    image: ${SMOKE_IMAGE}
    volumes:
      - scratch:/data
  proxy:
    image: nginx:1.27-alpine
    depends_on: [app]
    ports:
      - "127.0.0.1:0:80"
    volumes:
      - ./default.conf:/etc/nginx/conf.d/default.conf:ro
volumes:
  scratch:
YAML
cat > "$work/.env.local" <<ENV
APP_USER=owner
APP_PASSWORD=container-smoke-only
SYSTEMONE_ENABLED=0
SCAN_TIMES=
MATCH_AFTER_SCAN=0
ENV
compose build
built=1
compose up -d
web="http://$(compose port app 8080)"
run() { compose exec -T --user app worker uv run --no-dev python -c "$1"; }
for _ in $(seq 1 60); do
  curl -fsS "$web/healthz" >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS "$web/healthz"
curl -fsS -o /dev/null "$web/login"
for service in app worker; do
  uid=$(compose exec -T "$service" sh -c 'cat /proc/1/status' | awk '/^Uid:/ {print $2}')
  [ "$uid" = "1000" ] || { echo "error: $service draait als uid $uid" >&2; exit 1; }
done
for _ in $(seq 1 60); do
  beat=$(run 'from app import store; print(store.meta_get("worker_heartbeat") or "")' | tail -1)
  [ -n "$beat" ] && break
  sleep 2
done
[ -n "$beat" ] || { echo "error: geen heartbeat van de worker" >&2; exit 1; }
echo "worker heartbeat: $beat"
run '
import pathlib, tempfile
from docx import Document
from app.document_conversion import convert_pdf
path = pathlib.Path(tempfile.mkdtemp()) / "smoke.docx"
document = Document()
document.add_paragraph("Jobcraft")
document.save(path)
result = convert_pdf(path)
assert result and pathlib.Path(result).stat().st_size > 0
print("pdf ok")

# Read the actual Word and LibreOffice outputs, before and after confirmation.
from app import config, document_contact, document_pipeline, profile, store, tenancy
from pypdf import PdfReader
from zipfile import ZipFile
from app import auth
owner = auth._get_user_by_id(tenancy.LEGACY_ID)
assert owner
with tenancy.scope(dict(owner)):
    profile.write_profile("## Over mij\nPlanner\n## Privé\nprivate@example.invalid", "synthetic")
    store.meta_set("digest_email", "digest@example.invalid")
    document_contact.suggest({"email": "suggested@example.invalid"})
    jid, _ = store.upsert_job(dict(source_id="test", url="https://example.test/1", title="Planner",
        company="Test", location="Utrecht", hours="24 uur", description="Planning", content_hash="test"))
    job = dict(store.get_job(jid))
    for confirmed in (False, True):
        if confirmed:
            document_contact.save({"name": "Test Persoon", "email": "approved@example.invalid"})
        for kind, content in (
            ("motivatie", {"salutation": "Beste lezer,", "paragraphs": ["Planning."]}),
            ("resume", dict(headline="Planner", profile="Planning", highlights=["Plannen"],
                            skills=["Plannen"], experience=[], education=[], languages=["Nederlands"])),
        ):
            version = document_pipeline.save_version(job, kind, content)
            row = store.get_document(version["id"])
            with ZipFile(config.DATA_DIR / row["docx_path"]) as archive:
                word = archive.read("word/document.xml").decode()
            pdf = "".join(p.extract_text() for p in PdfReader(config.DATA_DIR / row["pdf_path"]).pages)
            for text in (word, pdf):
                text = "".join(text.split())
                assert all(prefix+"@example.invalid" not in text for prefix in ("private", "digest", "suggested"))
                assert ("approved@example.invalid" in text) == confirmed
    print("contact checks passed for Word and PDF")
'

# The example proxy config, in front of the running app, under /jobcraft/.
base="http://$(compose port proxy 80)/jobcraft"
for _ in $(seq 1 30); do
  curl -fsS "$base/healthz" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "$base/healthz"
jar="$work/cookies"
page=$(curl -fsS -c "$jar" "$base/login")
case "$page" in
  *'href="/jobcraft/static/app.css?v='*) ;;
  *) echo "error: stylesheet zonder /jobcraft" >&2; exit 1 ;;
esac
if printf '%s' "$page" | grep -E '(href|src|action)="/[^j]' >/dev/null; then
  echo "error: pagina bevat nog een link zonder /jobcraft" >&2
  exit 1
fi
curl -fsS -o /dev/null "$base/static/fonts/schibsted-grotesk-latin-wght-normal.woff2"
# Read to the end: grep -q closing the pipe early would fail curl under pipefail.
contains() {
  body=$(curl -fsS "$base/$1")
  case "$body" in
    *"$2"*) ;;
    *) echo "error: $1 mist $2" >&2; exit 1 ;;
  esac
}
contains static/app.css 'url("fonts/'
lacks() {
  body=$(curl -fsS "$base/$1")
  case "$body" in
    *"$2"*) echo "error: $1 bevat nog $2" >&2; exit 1 ;;
  esac
}
# Scripts take the prefix from the page they run in, so no root address may remain.
contains static/start.js 'appRoot + "start/'
lacks static/start.js 'fetch("/'
contains static/job-drawer.js 'replace(/#i-'  # swaps only the icon, keeping the page's own address
csrf=$(echo "$page" | grep -oE 'name="_csrf" value="[^"]+"' | sed -E 's/.*value="([^"]+)"/\1/')
target=$(curl -sS -o /dev/null -b "$jar" -c "$jar" -w '%{redirect_url}' \
  --data-urlencode "_csrf=$csrf" --data-urlencode username=owner \
  --data-urlencode password=container-smoke-only "$base/login")
case "$target" in
  */jobcraft/*) ;;
  *) echo "error: inloggen stuurt door naar $target" >&2; exit 1 ;;
esac
curl -fsS -o /dev/null -b "$jar" "$base/jobs"
echo "proxy path passed"
echo "container smoke passed"
