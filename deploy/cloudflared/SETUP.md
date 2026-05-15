# Cloudflare Tunnel setup

This publishes the EV Sim dashboards on HTTPS **without** a public IP,
port forwarding, or open firewall ports. Cloudflare's edge proxies
the requests to your server through an outbound-only tunnel.

## Prerequisites

* A domain (free or paid) on Cloudflare. If you don't have one yet,
  buy a `.id` / `.com` / `.dev` etc. and point its nameservers to
  Cloudflare (free). You can also use a Cloudflare-managed free
  subdomain via [Quick Tunnels](#quick-tunnels-no-account-needed)
  if you want zero setup.
* Either: Docker on the same server as `ev-sim`, OR `cloudflared`
  installed locally for the one-time setup commands below.

## 1. Authenticate

```bash
docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel login
```

A browser link is printed; open it, log in to Cloudflare, and pick
the domain you want to use. A `cert.pem` is dropped into
`./deploy/cloudflared/credentials/`.

## 2. Create the tunnel

```bash
docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel create ev-sim
```

This prints a tunnel UUID and writes `<UUID>.json` into
`./deploy/cloudflared/credentials/`. Keep this file — it is the
secret credential the tunnel runs with.

## 3. Route DNS

For each hostname you want, run:

```bash
docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel route dns ev-sim charger.your-domain.com

docker run --rm -it -v ./deploy/cloudflared/credentials:/home/nonroot/.cloudflared \
  cloudflare/cloudflared:latest tunnel route dns ev-sim car.your-domain.com
```

These create CNAME records in Cloudflare automatically.

## 4. Drop in the config

```bash
cp deploy/cloudflared/config.yml.example deploy/cloudflared/config.yml
# Edit deploy/cloudflared/config.yml:
#   - Replace YOUR-TUNNEL-ID with the UUID from step 2
#   - Replace hostnames with what you set in step 3
```

## 5. Start the tunnel

```bash
docker compose --profile public up -d cloudflared
docker compose logs -f cloudflared
```

You should see lines like `Connection registered`. Now open
`https://charger.your-domain.com/` and `https://car.your-domain.com/`
in a browser — Cloudflare terminates HTTPS and proxies into your
docker network.

## Optional: protect with Cloudflare Access (recommended)

The dashboards have NO authentication. Cloudflare Access lets you
gate them behind an email OTP / Google / GitHub login in 2 minutes
without touching the app:

1. Cloudflare dashboard → Zero Trust → Access → Applications
2. Add an application → Self-hosted
3. Application domain: `charger.your-domain.com`
4. Add a policy: "Allow emails ending in @your-company.com"
5. Save. Repeat for `car.your-domain.com`.

Now anyone hitting those URLs has to authenticate first. The
WebSocket streams (`/api/logs/stream`, `/v1/stream/:cid`,
`/api/stream`) work through Cloudflare Access too.

## Quick tunnels (no account needed)

For one-off testing, you can spin up a tunnel without any login or
domain — Cloudflare gives you a random `https://*.trycloudflare.com`
URL that lasts as long as the process runs:

```bash
# In one shell, start the charger via docker compose normally.
docker compose up -d charger car

# In another:
docker run --rm cloudflare/cloudflared:latest \
  tunnel --url http://localhost:9000
# (run a second one for the car on :9100)
```

The trycloudflare URL is printed to stdout. Not for production —
URL changes on every restart and has rate limits — but very handy
for demos.
