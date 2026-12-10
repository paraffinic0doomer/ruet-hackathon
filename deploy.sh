#!/usr/bin/env bash
# One-shot deploy on a fresh Ubuntu/Debian VPS (e.g. RackNerd). Run as root from the repo folder:
#   ./deploy.sh                 # uses <public-ip>.sslip.io as the HTTPS domain
#   DOMAIN=nw.example.com ./deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "Missing .env - create it first (ANTHROPIC_API_KEY=...). See README." >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "== installing Docker"
  curl -fsSL https://get.docker.com | sh
fi

# small VPS: make sure there is swap so the image build never OOMs
if [ "$(swapon --show | wc -l)" -eq 0 ] && [ ! -f /swapfile ]; then
  echo "== adding 1G swap"
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# open the firewall if ufw is active
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q active; then
  ufw allow 80/tcp && ufw allow 443/tcp
fi

if [ -z "${DOMAIN:-}" ]; then
  DOMAIN=$(grep -E '^DOMAIN=' .env | tail -1 | cut -d= -f2- || true)
fi
if [ -z "${DOMAIN:-}" ]; then
  IP=$(curl -fsS https://api.ipify.org)
  DOMAIN="${IP//./-}.sslip.io"
fi
export DOMAIN
# remember it: docker compose reads .env for ${DOMAIN}, so later restarts need no flags
grep -q '^DOMAIN=' .env && sed -i "s|^DOMAIN=.*|DOMAIN=$DOMAIN|" .env || echo "DOMAIN=$DOMAIN" >> .env

mkdir -p data
echo "== building and starting (domain: $DOMAIN)"
docker compose up -d --build

echo "== waiting for HTTPS health"
for i in $(seq 1 60); do
  if curl -fsS "https://$DOMAIN/health" 2>/dev/null | grep -q ok; then
    echo "UP: https://$DOMAIN   (submit this base URL)"
    exit 0
  fi
  sleep 3
done
echo "Not healthy yet. Check: docker compose logs --tail 100" >&2
exit 1
