#!/usr/bin/env bash
# Before a deploy changes anything on the Docker host: do the new Compose files work with
# the settings that are there? scripts/deploy_vps.sh runs this copy from the new commit.
#
#   bash deploy/preflight.sh <folder with the new compose.yaml and deploy/> <app folder>
#
# Keep Docker Compose diagnostics local. A malformed line can contain a secret.
set -euo pipefail

new="$1"
app="$2"
if ! cd "$app" 2>/dev/null; then
  echo "error: maak de installatiemap aan en stel .env en .env.local in vóór de eerste upload" >&2
  exit 1
fi
test -s .env.local || { echo 'error: remote .env.local ontbreekt of is leeg' >&2; exit 1; }

setting() { { sed -n "s/^$1=//p" .env 2>/dev/null || true; } | tail -1 | tr -d "\"'"; }

# Docker hands out the proxy's address again whenever that container is recreated. With
# JOBCRAFT_PROXY_CONTAINER in .env the address is looked up at every deploy instead.
container="$(setting JOBCRAFT_PROXY_CONTAINER)"
if [ -n "$container" ]; then
  network="$(setting PROXY_NETWORK)"
  address="$(docker inspect -f "{{with index .NetworkSettings.Networks \"$network\"}}{{.IPAddress}}{{end}}" "$container" 2>/dev/null || true)"
  case "$address" in
    ""|*[!0-9a-fA-F.:]*) echo "error: controleer de proxycontainer en het proxynetwerk" >&2; exit 1 ;;
  esac
  export JOBCRAFT_PROXY_IP="$address"  # the check below uses it; .env follows only when that passes
fi

if ! docker compose --project-directory "$PWD" -f "$new/compose.yaml" -f "$new/deploy/compose.vps.yml" config -q </dev/null >/dev/null 2>&1; then
  echo 'error: de nieuwe Compose-bestanden werken niet met de instellingen op deze host; er is niets gewijzigd' >&2
  exit 1
fi

if [ -n "$container" ] && [ "$address" != "$(setting JOBCRAFT_PROXY_IP)" ]; then
  updated="$(umask 077 && mktemp .env.XXXXXX)"
  trap 'rm -f "$updated"' EXIT
  grep -v '^JOBCRAFT_PROXY_IP=' .env > "$updated" || [ $? = 1 ]  # 1: no other line; anything else is a failed read
  printf 'JOBCRAFT_PROXY_IP=%s\n' "$address" >> "$updated"
  cp -p .env .env.previous
  cat "$updated" > .env  # in place: the file keeps its owner and mode
  echo "proxy-adres bijgewerkt in .env (vorige versie: .env.previous)"
fi

# Not fatal: the app runs without AI, but nobody should find that out afterwards.
for key in LLM_MAX_CALL_USD LLM_MAX_CALL_TOKENS SYSTEMONE_MAX_CALL_USD; do
  grep -q "^$key=." .env.local || echo "!! $key ontbreekt in .env.local: die AI-dienst blijft uit tot er een grens staat"
done
echo "instellingen in orde"
