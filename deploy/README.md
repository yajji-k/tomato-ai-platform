# Hosting

One Ubuntu 24.04 server with 4 GB of memory runs everything with Docker Compose. Caddy gets the HTTPS certificate.

```sh
deploy/deploy.sh <server ip>                 # site: https://<ip with dashes>.sslip.io
deploy/deploy.sh <server ip> tomato.example  # your own domain, already pointing at the server
```

It needs SSH access as root, and `GEMINI_API_KEY` and `GROQ_API_KEY` in your local `.env`. It sends the current commit, so commit first. Run it again to update.

On the first run `server.sh` installs Docker, opens only SSH and the web ports, makes random values for `ADMIN_TOKEN`, `MCP_TOKEN` and the database password, and creates the refund agent's team and key. They stay on the server, in `/opt/tomato/.env`. Everything starts again after a reboot.

- **Admin token:** `ssh root@<ip> grep ADMIN_TOKEN /opt/tomato/.env`
- **Logs:** `ssh root@<ip> 'cd /opt/tomato && docker compose logs --tail 100 gateway'`

`EVAL_HOOKS_ENABLED` is on, for the challenge's tests: anyone can create a team that spends up to ₹100. There is no backup of the database.
