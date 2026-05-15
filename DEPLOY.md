# Deploying EV Sim

A complete server deployment of the virtual charger + virtual car
using Docker Compose, with HTTPS via Cloudflare Tunnel (no public IP
required).

## What you'll get

After this guide you'll have:

* `charger` container — running 24/7 with auto-restart, connecting
  to your real CPMS over OCPP 1.6J, persisting daily log archives
* `car` container — running 24/7, dashboard reachable to anyone
  with the URL
* (optional) `cloudflared` container — exposes both dashboards on
  HTTPS hostnames of your choice, no router config needed

## Prerequisites on the server

* Docker Engine + `docker compose` plugin (Docker Desktop on
  Windows/macOS works too)
* Outbound HTTPS to your CPMS and to Cloudflare (`*.cloudflare.com`)
* ~200 MB free disk for the image + space for daily log archives

That's it. No public IP, no open inbound ports, no nginx config.

## 1. Get the code on the server

```bash
git clone <your repo> ev-sim
# or scp the ev-sim/ directory to the server
cd ev-sim
```

## 2. Configure environment

```bash
cp .env.example .env
$EDITOR .env
```

Set at minimum:

| Variable | What it does |
|----------|--------------|
| `CPMS_URL` | `wss://your-cpms.example.com/ocpp` |
| `CP_ID` | Unique identifier this station registers as |
| `CP_CONNECTORS`, `CP_MAX_KW`, … | Hardware profile (defaults: 2 × 120 kW CCS2) |
| `ACCEPT_ANY_ID_TAG` | `false` for production — your CPMS holds the allowlist |

## 3. Bring up charger + car (internal only)

```bash
docker compose up -d --build charger car
docker compose ps
docker compose logs -f
```

The dashboards bind to `127.0.0.1` on the host, so they're reachable
on the server itself but not from elsewhere:

```bash
curl http://localhost:9000/v1/station
curl http://localhost:9100/api/state
```

For LAN access, edit `docker-compose.yml` and change `127.0.0.1:9000:9000`
to just `9000:9000` (same for 9100). Restart with
`docker compose up -d`.

## 4. Publish via HTTPS with Cloudflare Tunnel

You don't have a public IP — that's fine, Cloudflare Tunnel makes
an outbound connection from your server to Cloudflare and routes
HTTPS traffic back through it.

Follow [deploy/cloudflared/SETUP.md](deploy/cloudflared/SETUP.md) for
the full setup. Quick version:

```bash
# 1. Authenticate once (browser pops up)
docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel login

# 2. Create the tunnel
docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel create ev-sim

# 3. Route DNS for each hostname you want
docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel route dns ev-sim charger.your-domain.com

docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel route dns ev-sim car.your-domain.com

# 4. Plug the UUID + hostnames into the config
cp deploy/cloudflared/config.yml.example deploy/cloudflared/config.yml
$EDITOR deploy/cloudflared/config.yml

# 5. Start the tunnel
docker compose --profile public up -d cloudflared
```

Browse to `https://charger.your-domain.com/` and `https://car.your-domain.com/`
— Cloudflare terminates HTTPS and tunnels into your containers.

## 5. Lock it down

**Strongly recommended**: put the dashboards behind Cloudflare Access
so they aren't open to the internet. Zero Trust → Access → Add an
application → policy "emails ending in @your-company.com". Free for
up to 50 users. SETUP.md has the step-by-step.

Other knobs:

* `ACCEPT_ANY_ID_TAG=false` — production should always require the
  CPMS to authorize id_tags (default after these changes)
* The car container is only useful for **testing**; if this is a
  production charger only, remove the `car:` block from compose
* Bind dashboards to `127.0.0.1` (default) so even if Cloudflare
  Access is misconfigured, the LAN can't see them

## Operations cheat sheet

```bash
# View running containers
docker compose ps

# Tail logs (last 100 lines + follow)
docker compose logs -f --tail=100
docker compose logs -f charger
docker compose logs -f car

# Restart a service
docker compose restart charger

# Update code and rebuild
git pull
docker compose up -d --build

# Stop everything
docker compose down

# Stop and delete logs (volumes)
docker compose down -v

# Inspect daily log archives inside the volumes
docker run --rm -v ev-sim_charger-logs:/logs alpine ls /logs/
docker run --rm -v ev-sim_charger-logs:/logs alpine cat /logs/charger-2026-05-14.jsonl
```

## Auto-start on boot

Docker handles restart-on-crash with `restart: unless-stopped`. To
also start at boot, enable Docker itself:

```bash
sudo systemctl enable docker
```

That's all — `unless-stopped` containers come up automatically.

## Backups

* **Logs**: `docker run --rm -v ev-sim_charger-logs:/src -v $PWD:/dst alpine tar czf /dst/charger-logs-$(date +%F).tgz -C /src .`
* **Tunnel credentials**: `tar czf cloudflared-creds.tgz deploy/cloudflared/credentials/`
  Keep this somewhere safe — it's how the tunnel authenticates.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| `charger` keeps restarting | `docker compose logs charger` — usually CPMS URL wrong or CPMS rejected boot |
| `car` can't reach charger | Inside compose network the URL is `http://charger:9000` (not localhost) |
| Cloudflare returns 1033 | Tunnel not running — `docker compose logs cloudflared` |
| Cloudflare returns 502 | Hostname routed correctly, but `service:` in config.yml points to wrong upstream |
| WS streams disconnect every minute | Behind Cloudflare Access — long-lived WS needs Service Tokens or a bypass policy |
