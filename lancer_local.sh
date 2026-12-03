#!/bin/sh
# Lance la pile locale (base, API, worker, front) sans lire le fichier .env, puis ouvre le dashboard.
set -e
cd "$(dirname "$0")"
# Cle de demonstration de la pile locale seulement (voir docker-compose.local.yml)
printf 'window.TP_CONFIG = { url: "http://localhost:8000", key: "v3-local-key" };\n' > front/config.local.js
docker compose --env-file /dev/null -f docker-compose.local.yml up -d --build
i=0
until curl -s -m 3 -o /dev/null http://127.0.0.1:8000/api/health; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "API injoignable apres 2 minutes" >&2; exit 1; }
  sleep 2
done
echo "Dashboard : http://localhost:5173/signaux.html"
command -v open >/dev/null && open http://localhost:5173/signaux.html || true
