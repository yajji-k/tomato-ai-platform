#!/bin/sh
# Runs on the server as root, started by deploy.sh. Safe to repeat.
set -eu
cd /opt/tomato
umask 077
site=$1

has() { grep -q "^$1=." .env; }
put() { # name value
  touch .env
  { grep -v "^$1=" .env || true; echo "$1=$2"; } > .env.tmp
  mv .env.tmp .env
}
secret() { has "$1" || put "$1" "$(openssl rand -hex 32)"; }

# --- Settings ---
touch .env
if [ -f .env.new ]; then
  while IFS='=' read -r name value; do put "$name" "$value"; done < .env.new
  rm .env.new
fi
secret POSTGRES_PASSWORD # Postgres reads it only when its volume is first made, so it never changes.
secret ADMIN_TOKEN
secret MCP_TOKEN
files=compose.yaml:deploy/compose.prod.yaml
control=control:8001
if [ "$(free -m | awk '/^Mem:/ {print $2}')" -lt 1800 ]; then
  files=$files:deploy/compose.small.yaml
  control=gateway:8000
fi
put COMPOSE_FILE "$files"
put SITE_ADDRESS "$site"
put EVAL_HOOKS_ENABLED true
put DOCKER_OLLAMA_BASE_URL "" # No Ollama here.

# --- Server ---
cloud-init status --wait > /dev/null 2>&1 || true # A new server may still be installing updates.
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
if ! command -v docker > /dev/null; then
  curl -fsSL https://get.docker.com | sh
fi
if [ ! -f /etc/docker/daemon.json ]; then
  echo '{"log-driver": "json-file", "log-opts": {"max-size": "20m", "max-file": "3"}}' > /etc/docker/daemon.json
  systemctl restart docker
fi
systemctl enable docker
ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443 && ufw --force enable

# --- Platform ---
chmod -R go+rX compose.yaml deploy # The containers read these as other users.
docker compose build gateway
docker compose up -d --wait postgres redis
docker compose up -d --remove-orphans
if ! has AGENT_API_KEY; then
  sleep 5
  key=$(docker compose exec -T -e PORT="${control#*:}" "${control%:*}" python - <<'PY'
import json, os, time, urllib.request

BASE = "http://localhost:" + os.environ["PORT"]

def call(path, body):
    request = urllib.request.Request(
        BASE + "/api/admin" + path, json.dumps(body).encode(),
        {"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"], "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(request, timeout=10))

for _ in range(90):
    try:
        urllib.request.urlopen(BASE + "/healthz", timeout=2)
        break
    except OSError:
        time.sleep(1)
team = call("/teams", {"name": "refund-agent", "budget_inr": 100, "budget_period": "day"})
print(call(f"/teams/{team['id']}/keys", {"name": "agent"})["api_key"])
PY
  )
  put AGENT_API_KEY "$key"
  docker compose up -d
fi
docker image prune -f > /dev/null
docker builder prune -f --keep-storage 1GB > /dev/null
docker compose ps
echo "https://$site"
