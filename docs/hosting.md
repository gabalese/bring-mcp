# Hosting this fork

This fork adds host configs on the `deploy` branch; `main` mirrors upstream.
The server is one container (`Dockerfile`) plus one SQLite file under `/data`,
so moving it means: start the container elsewhere, set the same environment
variables, point the claude.ai connector at the new URL.

| Host | Config | Status |
| --- | --- | --- |
| Render | `render.yaml` | In use |
| Fly.io | `fly.toml` | Written, not tested |
| Any Linux VM (Oracle free tier, Hetzner, home server) | `compose.yml`, `deploy/caddy`, `deploy/apache` | Upstream's guide: [deploy.md](deploy.md) |

## Environment variables (every host)

| Variable | Value |
| --- | --- |
| `BRING_EMAIL`, `BRING_PASSWORD` | Bring account. Secret: set in the host's dashboard or secret store. |
| `MCP_PASSWORD` | 20+ characters, asked on the OAuth page. Secret. |
| `PUBLIC_URL` | The public `https://` origin, no path, no trailing slash. |
| `LISTEN_HOST=0.0.0.0`, `ALLOW_NON_LOOPBACK_LISTEN=true` | Only on hosts that put their own TLS proxy in front (Render, Fly, Docker). |

`/data` must be a persistent volume writable by uid 1000, otherwise every
restart disconnects the connector.

## Render

The Blueprint creates a Starter web service in Frankfurt with a 1 GB disk and
generates `MCP_PASSWORD`. Set `BRING_EMAIL`, `BRING_PASSWORD` and `PUBLIC_URL`
on the service's Environment page. Auto-deploy is off: deploy manually after
pushing to `deploy`.

Unlike the VM setup, `/mcp` is not restricted to Anthropic's IP ranges here: it
is protected by OAuth only.

## Fly.io

```bash
fly launch --copy-config --no-deploy      # pick a unique app name
fly volumes create bring_mcp_data --region fra --size 1
fly secrets set BRING_EMAIL=... BRING_PASSWORD=... MCP_PASSWORD="$(openssl rand -base64 30)"
# edit PUBLIC_URL in fly.toml to https://<app>.fly.dev
fly deploy
```

If the server exits with a SQLite permission error, the volume is not writable
by uid 1000: fix its ownership once with `fly ssh console`.

## Moving hosts

1. Deploy on the new host and check `/health`.
2. In claude.ai, remove the connector and add `https://<new-host>/mcp`.
3. Optional: copy `/data/bring-mcp.sqlite` first to keep your staples. Tokens in
   it are tied to the old URL's connector, so reconnecting is needed either way.
4. Delete the old service, and its disk.

## Updating from upstream

```bash
git fetch upstream
git log deploy..upstream/main     # read what changed before taking it
git checkout deploy && git merge upstream/main && git push
```

Then trigger a deploy.
