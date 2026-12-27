#!/bin/sh
# Puts the current commit on a server: deploy/deploy.sh <ip address> [site address]
# Needs SSH access as root on Ubuntu, and GEMINI_API_KEY and GROQ_API_KEY in the local .env.
# Run it again to update. The server keeps its own database and secrets in /opt/tomato/.env.
set -eu
cd "$(dirname "$0")/.."
ip=$1
site=${2:-"$(echo "$ip" | tr . -).sslip.io"}
on() { ssh -o ServerAliveInterval=30 "root@$ip" "$@"; }

git archive HEAD | on 'mkdir -p /opt/tomato && tar x -C /opt/tomato'
grep -E '^(GEMINI_API_KEY|GROQ_API_KEY|REVIEWER_TOKEN)=.' .env |
  on 'umask 077; cat > /opt/tomato/.env.new'
on "sh /opt/tomato/deploy/server.sh '$site'"
