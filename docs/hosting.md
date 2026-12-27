# Hosting this fork

This fork adds host configs on the `deploy` branch; `main` mirrors upstream.
The server is one container (`Dockerfile`) plus one SQLite file under `/data`,
so moving it means: start the container elsewhere, set the same environment
variables, point the claude.ai connector at the new URL.

| Host | Config | Status |
| --- | --- | --- |
| Any Linux VM (Oracle free tier, Hetzner, home server) | `compose.yml`, `deploy/caddy`, `deploy/apache` | In use on Oracle Cloud; upstream's guide: [deploy.md](deploy.md) |
| Render | `render.yaml` | Used before the move to Oracle |
| Fly.io | `fly.toml` | Written, not tested |

## Environment variables (every host)

| Variable | Value |
| --- | --- |
| `BRING_EMAIL`, `BRING_PASSWORD` | Bring account. Secret: set in the host's dashboard or secret store. Optional: other people, or everyone, can sign in with their own on the login page ([deploy.md](deploy.md#more-people-one-bring-account-each)). |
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

## Oracle Cloud (Always Free VM)

Follow [deploy.md](deploy.md) with Caddy. What differs on Oracle:

- Shape `VM.Standard.E2.1.Micro` (1 GB), image Oracle Linux 9, user `opc`
  (uid 1000, so `data/` needs no chown). Free resources exist only in the
  account's home region.
- An instance created together with a new VCN may get no public address: assign
  an ephemeral one on the VNIC (IP administration → Edit).
- Open TCP 80 and 443 twice: in the VCN's default security list, and on the host
  with `firewall-cmd --permanent --add-service=http --add-service=https`.
- Docker comes from Docker's CentOS repo, Caddy from the `@caddy/caddy` COPR.
  SELinux needs `setsebool -P httpd_can_network_connect 1` for the proxy.
- Add swap before building: package installs and `docker compose build` are slow
  on 1 GB.
- Oracle may stop Always Free instances it considers idle over 7 days; a stopped
  instance can be started again from the console.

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

## Automatic deploys

`.github/workflows/deploy.yml` redeploys the VM over SSH after CI passes on
`main` (or by hand: `gh workflow run deploy.yml`). It logs in with a key that can
do one thing, run [`deploy/redeploy.sh`](../deploy/redeploy.sh): fast-forward the
checkout to `origin/main`, rebuild the container, wait for `/health`.

Set it up once, on the VM (its checkout must be on `main`):

```bash
install -m 755 -D deploy/redeploy.sh ~/bin/bring-mcp-redeploy
ssh-keygen -t ed25519 -N "" -C bring-mcp-deploy -f /tmp/deploy_key
echo "restrict,command=\"$HOME/bin/bring-mcp-redeploy\" $(cat /tmp/deploy_key.pub)" >> ~/.ssh/authorized_keys
```

Then store the secrets and delete the key file:

```bash
gh secret set DEPLOY_SSH_KEY < /tmp/deploy_key && rm /tmp/deploy_key /tmp/deploy_key.pub
gh secret set DEPLOY_USER --body opc
gh secret set DEPLOY_HOST --body bring.example.com
gh secret set DEPLOY_KNOWN_HOSTS --body "bring.example.com $(cat /etc/ssh/ssh_host_ed25519_key.pub | cut -d' ' -f1,2)"
```

What this trusts: anyone who can push to `main`, or change its workflows, decides
what runs on the VM, which holds the Bring passwords. The key itself gives no
shell, so a leak of the secret only lets someone redeploy `main`. Port 22 has to
be reachable from GitHub's runners. `redeploy.sh` is installed outside the
checkout: update the copy by hand when it changes.

## Uptime check

`.github/workflows/uptime.yml` requests `/health` every 15 minutes from GitHub
Actions (free on a public repository) and fails when the server doesn't answer
three times in a row; GitHub then emails whoever last changed the schedule. Set
the URL once, as a secret so the host name stays out of the repository and logs:

```bash
gh secret set HEALTH_URL --body https://bring.example.com/health
```

GitHub runs schedules a few minutes late, and pauses them after 60 days without
a commit: re-enable the workflow in the Actions tab then.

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
