# Hosting

One Ubuntu 24.04 server runs everything with Docker Compose. With 2 GB of memory or more it runs two gateway processes and each service on its own. With less, `compose.small.yaml` puts all services in one process. After resizing the server, run `deploy.sh` again to switch. Caddy gets the HTTPS certificate.

```sh
deploy/deploy.sh <server ip>                 # site: https://<ip with dashes>.sslip.io
deploy/deploy.sh <server ip> tomato.example  # your own domain, already pointing at the server
```

It needs SSH access as root, and `GEMINI_API_KEY` and `GROQ_API_KEY` in your local `.env`. It sends the current commit, so commit first. Run it again to update.

On the first run `server.sh` installs Docker, opens only SSH and the web ports, makes random values for `ADMIN_TOKEN`, `MCP_TOKEN` and the database password, and creates the refund agent's team and key. They stay on the server, in `/opt/tomato/.env`. Everything starts again after a reboot.

- **Admin token:** `ssh root@<ip> grep ADMIN_TOKEN /opt/tomato/.env`
- **Logs:** `ssh root@<ip> 'cd /opt/tomato && docker compose logs --tail 100 gateway'`

`EVAL_HOOKS_ENABLED` is on, for the challenge's tests: anyone can create a team that spends up to ₹100. There is no backup of the database.

## Fill it with demo activity

```sh
ADMIN_TOKEN=... python scripts/demo_content.py https://<site>
```

It sends about 60 made-up requests to the real models, so that the dashboard, an eval run and two experiments have something to show. It runs once.

## On a free host

The image's default command runs everything in one process, with its own Redis when `REDIS_URL` is not set. It used about 160 MB of memory in a test with 512 MB and a tenth of a CPU, and passed `scripts/check_live.py`. It needs Postgres with pgvector somewhere else, in `DATABASE_URL`. Set `DB_POOL_MAX=2` if that database allows few connections, and `CACHE_WAIT_MS=150` because the CPU is slow.

It is slower than the server, and a restart forgets cached answers and rate limits. Budgets are read back from the traces.

## Check it

```sh
ADMIN_TOKEN=... python scripts/check_live.py https://<site>
```
