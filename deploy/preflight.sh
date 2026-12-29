#!/usr/bin/env bash
# Before a deploy changes anything on the Docker host: do the new Compose files work with
# the settings that are there? scripts/deploy_vps.sh runs this copy from the new commit.
#
#   bash deploy/preflight.sh <folder with the new compose.yaml and deploy/> <app folder>
#
# It never prints a value from .env or .env.local.
set -euo pipefail

new="$1"
app="$2"
if ! cd "$app" 2>/dev/null; then
  echo "nog geen installatie: instellingen niet gecontroleerd"
  exit 0
fi
test -s .env.local || { echo 'error: remote .env.local ontbreekt of is leeg' >&2; exit 1; }

setting() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -1 | tr -d "\"'"; }

# Docker hands out the proxy's address again whenever that container is recreated. With
# JOBCRAFT_PROXY_CONTAINER in .env the address is looked up at every deploy instead.
container="$(setting JOBCRAFT_PROXY_CONTAINER)"
if [ -n "$container" ]; then
  network="$(setting PROXY_NETWORK)"
  address="$(docker inspect -f "{{with index .NetworkSettings.Networks \"$network\"}}{{.IPAddress}}{{end}}" "$container" 2>/dev/null || true)"
  case "$address" in
    ""|*[!0-9a-fA-F.:]*) echo "error: geen adres gevonden voor proxy '$container' op netwerk '$network'" >&2; exit 1 ;;
  esac
  if [ "$address" != "$(setting JOBCRAFT_PROXY_IP)" ]; then
    updated="$(umask 077 && mktemp .env.XXXXXX)"
    grep -v '^JOBCRAFT_PROXY_IP=' .env > "$updated" || true
    printf 'JOBCRAFT_PROXY_IP=%s\n' "$address" >> "$updated"
    mv "$updated" .env
    echo "proxy-adres bijgewerkt in .env"
  fi
fi

if ! docker compose --project-directory "$PWD" -f "$new/compose.yaml" -f "$new/deploy/compose.vps.yml" config -q </dev/null; then
  echo 'error: de nieuwe Compose-bestanden werken niet met de instellingen op deze host; de app is niet aangeraakt' >&2
  exit 1
fi

# Not fatal: the app runs without AI, but nobody should find that out afterwards.
for key in LLM_MAX_CALL_USD LLM_MAX_CALL_TOKENS SYSTEMONE_MAX_CALL_USD; do
  grep -q "^$key=." .env.local || echo "!! $key ontbreekt in .env.local: die AI-dienst blijft uit tot er een grens staat"
done
echo "instellingen in orde"
