# Always-on site

**[한국어](../../ko/runbooks/site.md)** | English

How to run Aaestro permanently on one host behind nginx at `https://aaestro.einsof.shop`: the
control plane with the web UI, the Memory Service, the egress proxy, and the checkpoint database,
started by one `docker compose` command and restarted by Docker after a reboot.

Files: [`deployments/docker/compose.site.yaml`](../../../deployments/docker/compose.site.yaml),
[`configs/site.yaml`](../../../configs/site.yaml),
[`deployments/nginx/aaestro.conf`](../../../deployments/nginx/aaestro.conf).

Steps marked **(sudo — not run during review)** need root on the host and were not executed when
this runbook was written. The other commands were not run against the production site: the same
commands were run against a separate project named `aaestro-site-check` (its own site directory,
host port 18700, a fake model provider — see [Checking without a real model](#checking-without-a-real-model)).
The examples below carry the production values instead (`~/.config/aaestro-site`, port 8700).

## What runs

| Service | Image | Networks | Host port |
|---|---|---|---|
| `control-plane` | `aaestro/control-plane` | agents, site | `127.0.0.1:${AAESTRO_SITE_PORT:-8700}` |
| `memory-service` | `aaestro/memory-service` | agents, site | none |
| `egress-proxy` | `aaestro/egress-proxy` | agents, site | none |
| `checkpoint-db` | `postgres:16-alpine` | site | none |

- `agents` is an internal network (no route out). Agent containers started by the control plane
  join it; their only way out is the egress proxy. `site` is a normal bridge network.
- Every service has `restart: unless-stopped`. Agent containers are started by the control plane,
  not by compose, and have no Docker restart policy: a recreated control plane reattaches to the
  ones still running (checked in step 7). After a host reboot they do not start by themselves;
  what the control plane then records for their deployments was not checked. If a deployment
  shows `lost`, see [Recovery](recovery.md#deployment-stuck-in-lost) and redeploy.
- Nothing is published outside `127.0.0.1`. nginx is the only public entry point.

### Risks to accept before you start

- **The control plane mounts the Docker socket. That is root on the host.** Anyone holding the
  control token can start containers. Keep the token as secret as a root password. Agent
  containers never get the socket.
- **The control plane is reachable from agent containers.** Agents need it for their identity
  (`access_agent_url`), so it sits on the agent network. Its API still needs the control token;
  the startup log says so with `control plane is reachable from isolated agents through the network gateway`.
- The checkout you point the site at (`AAESTRO_SITE_REPO`) is mounted read-write: declarations you
  save from the web UI are written there, and agent containers mount their declarations from it.
  Use a checkout you do not edit by hand while the site runs.
- Real model calls cost money. See [Cost](#cost).

## 1. DNS — (not run during review)

Point an `A` (and `AAAA` if you serve IPv6) record for `aaestro.einsof.shop` at this host. Check:

```bash
dig +short aaestro.einsof.shop
```

## 2. The site directory (secrets)

Keep everything secret in one directory **outside the repository**, readable only by you. The
compose file only names files in it. Values never go into the repository, the compose file, or the
config file.

Run the commands in this section as a user whose uid is 1000 (check with `id -u`). The control
plane container runs as `1000:1000` and mounts `$SITE/agents` read-only. The secret source accepts
only files owned by root or by that uid, and the directories are `0700` / files `0600`, so any
other owner makes the deploy fail. If you created the directory as another uid, hand only the agent
secrets to uid 1000 and keep the modes:

```bash
sudo chown -R 1000:1000 "$SITE/agents"
```

The `*.env` files are read by compose on the host, so their owner does not need to change.
(Not run on a uid-1000 host while writing this.)

```bash
SITE=~/.config/aaestro-site        # any absolute path outside the repository
REPO=/path/to/aaestro              # the checkout the site runs from
umask 077
mkdir -p "$SITE/agents/global" "$SITE/agents/groups/research"
gen() { openssl rand -hex 32; }
CONTROL_TOKEN=$(gen); ENFORCER_TOKEN=$(gen); DB_PASSWORD=$(gen); MEMORY_ADMIN_TOKEN=$(gen)

cat > "$SITE/site.env" <<EOF
AAESTRO_SITE_NAME=aaestro-site
AAESTRO_SITE_PORT=8700
AAESTRO_SITE_REPO=$REPO
AAESTRO_SITE_SECRETS=$SITE
AAESTRO_SITE_DOCKER_GID=$(getent group docker | cut -d: -f3)
EOF
cat > "$SITE/control-plane.env" <<EOF
AAESTRO_ORCHESTRATOR__CONTROL_TOKEN=$CONTROL_TOKEN
AAESTRO_ORCHESTRATOR__ACCESS_ENFORCER_TOKEN=$ENFORCER_TOKEN
AAESTRO_ORCHESTRATOR__CHECKPOINTER_URL=postgresql://aaestro:$DB_PASSWORD@checkpoint-db:5432/aaestro
EOF
cat > "$SITE/memory-service.env" <<EOF
AAESTRO_ACCESS_ENFORCER_TOKEN=$ENFORCER_TOKEN
AAESTRO_MEMORY_ADMIN_TOKEN=$MEMORY_ADMIN_TOKEN
EOF
cat > "$SITE/egress-proxy.env" <<EOF
AAESTRO_ACCESS_ENFORCER_TOKEN=$ENFORCER_TOKEN
EOF
echo "POSTGRES_PASSWORD=$DB_PASSWORD" > "$SITE/checkpoint-db.env"
chmod 700 "$SITE" "$SITE/agents" "$SITE/agents/global" "$SITE/agents/groups" "$SITE/agents/groups/research"
chmod 600 "$SITE"/*.env
```

Then add the values only you have, with an editor (so they do not land in your shell history):

| File | Line | What |
|---|---|---|
| `egress-proxy.env` | `ANTHROPIC_API_KEY=...` | The model key. Only the egress proxy holds it — agents never see it. |
| `memory-service.env` | `AAESTRO_EMBEDDING_BASE_URL=...`, `AAESTRO_EMBEDDING_API_KEY=...` | Optional. Without them the Memory Service uses a hash embedder and logs a warning. |
| `agents/groups/research/SEARCH_API_KEY` | file content | Required by the `research` group's agents (`researcher`). One key per file, mode `0600`. |

Agent secrets follow [Secrets](secrets.md): `agents/global/<KEY>`, `agents/groups/<group>/<KEY>`,
`agents/agents/<agent>/<KEY>` under the site directory (the control plane sees
`$SITE/agents` as `/run/aaestro/agent-secrets`).

### Web UI accounts

The control plane mounts `$SITE/login-users` read-only and **will not start without it** — compose
does not create it, and an empty file is refused (`CFG_001`). Make at least one account before
`site up`. `aaestro login-hash` asks for the password twice on the terminal (never as an argument)
and prints one `name:scrypt$…` line:

```bash
cd "$REPO"
( umask 077; uv run aaestro login-hash alice >> "$SITE/login-users" )
chmod 600 "$SITE/login-users"
sudo chown 1000:1000 "$SITE/login-users"   # only if you are not uid 1000
```

The file must be a regular file that group and others cannot write, owned by root or uid 1000
(the container's user); the control plane checks it at start and stops with `CFG_001` (the error
names the line number only). It is read once, at start:

| To | Do |
|---|---|
| Add an account | append a line as above, then `site restart control-plane` |
| Change a password | delete the name's line, append a new one, then `site restart control-plane` |
| Revoke an account | delete the name's line, then `site restart control-plane` |

A restart logs every session out. Not run against the live site while writing this; the unit
tests exercise the file rules and a `login-hash` line logging in.

`site.env` holds no secrets; it tells compose where everything is. Every command below passes it
with `--env-file`. To shorten them (the shell's `SITE` must be set — set it again in every new shell):

```bash
cd "$REPO"
site() {
  env -u AAESTRO_SITE_NAME -u AAESTRO_SITE_PORT -u AAESTRO_SITE_REPO -u AAESTRO_SITE_SECRETS -u AAESTRO_SITE_DOCKER_GID \
    docker compose --env-file "$SITE/site.env" -f deployments/docker/compose.site.yaml "$@"
}
```

compose prefers a value exported in your shell over the one in `--env-file`. `site()` clears the
shell's `AAESTRO_SITE_*` for that reason, so compose and `check_site_dirs` (which reads the file)
see the same paths. Every later command uses `$SITE`, never a fixed path.

Do not run `docker compose config` without `-q` — it prints the values from the env files.
`site config -q` only checks the file.

Check that the site directory is **outside** the checkout. Inside the containers the secret source
cannot see host paths, so nothing else stops a site directory under `AAESTRO_SITE_REPO`. Run this
before every `site up`; it stops with exit 1 when `AAESTRO_SITE_SECRETS` is the checkout or below it
(symlinks and `..` are resolved first):

```bash
check_site_dirs() {
  ( set -a; . "$1"; set +a
    repo=$(realpath -m -- "$AAESTRO_SITE_REPO"); secrets=$(realpath -m -- "$AAESTRO_SITE_SECRETS")
    case "$secrets/" in
      "$repo/"*) echo "refused: AAESTRO_SITE_SECRETS is inside AAESTRO_SITE_REPO" >&2; exit 1 ;;
    esac
    echo "ok: secrets directory is outside the repository" )
}
check_site_dirs "$SITE/site.env"
```

Checked: it refused a secrets directory equal to the checkout, below it, reached through `..`, and
reached through a symlink, and passed one outside it (including a sibling whose name starts with
the checkout's name).

## 3. Build the images

```bash
make build-site
```

Builds `runtime-wheels` (the framework wheel stage; role images read the wheel only through a BuildKit
mount), `runtime-common` (third-party dependencies only), and `agent-base` (agents run on it), then
`control-plane`, `memory-service`, and `egress-proxy`, all tagged `IMAGE_TAG` (default `0.1.0`). Agents without build
materials run on `aaestro/agent-base:<IMAGE_TAG>`: compose sets the control plane's
`AAESTRO_RUNTIME__AGENT_BASE_IMAGE` (config key `runtime.agent_base_image`) from the same `IMAGE_TAG`.
To use another tag, pass the same value to `make build-site IMAGE_TAG=<tag>` **and** to every
`site` command that creates containers (`site up`) — compose falls back to `0.1.0` when `IMAGE_TAG`
is missing there, and then agents start on the wrong image. Put `IMAGE_TAG=<tag>` in `site.env` to
keep it with the site (an `IMAGE_TAG` exported in your shell wins over the file; `site()` does not
clear it). Custom agents with build materials run on their own image (`aaestro/agent-<name>:<version>`)
and ignore it.

## 4. Start

```bash
check_site_dirs "$SITE/site.env" && site up -d --wait
```

Check it locally:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8700/ui/              # 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8700/v1/deployments   # 401
# the token is read from the file and handed to curl on stdin — not in an argument, not in history
TOKEN=$(sed -n 's/^AAESTRO_ORCHESTRATOR__CONTROL_TOKEN=//p' "$SITE/control-plane.env")
api() { curl -s -K- "$@" <<< "header = \"Authorization: Bearer $TOKEN\""; }
api -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8700/v1/deployments     # 200
docker inspect -f '{{.Config.User}}' aaestro-site-control-plane-1               # 1000:1000
```

Deploy a graph and run it (this calls the real model):

```bash
# api() and TOKEN from above — never type the token on the command line
api -X POST -H 'content-type: application/json' \
  -d '{"graph":"research-pipeline"}' http://127.0.0.1:8700/v1/deployments
api -X POST -H 'content-type: application/json' \
  -d '{"deployment_id":"<id>","input":{"query":"..."}}' http://127.0.0.1:8700/v1/runs
api http://127.0.0.1:8700/v1/runs/<run_id>
```

`curl -K-` reads its configuration, here the header, from stdin; a here-string is not a process
argument, and the history keeps `$TOKEN`, not its value. During review the deploy and run calls
were made against `aaestro-site-check` with the token as a `-H` argument (the form this replaces);
the `api` wrapper was only checked for syntax, with curl 8.5.0 against a closed local port.

The web UI at `/ui/` loads without a token; log in with an account from `$SITE/login-users`, or
open **토큰으로 연결**, paste the control token and press **연결** ([Web UI](../ui.md)).

## 5. Certificate — (sudo — not run during review)

Issue the certificate before installing the nginx example: `nginx -t` fails while the
certificate files it names are missing. Until then, a port-80 request for this name is answered by
another site's port-80 block, and those serve `/.well-known/acme-challenge/` from `/var/www/html`.
Check that first, then issue:

```bash
echo ok | sudo tee /var/www/html/.well-known/acme-challenge/aaestro-check
curl -s http://aaestro.einsof.shop/.well-known/acme-challenge/aaestro-check   # ok
sudo rm /var/www/html/.well-known/acme-challenge/aaestro-check
sudo certbot certonly --webroot -w /var/www/html -d aaestro.einsof.shop
```

The certificate lands in `/etc/letsencrypt/live/aaestro.einsof.shop/`, which the example expects.

## 6. nginx — (sudo — not run during review)

Port 443 on this host is taken by the stream block, which reads the SNI and forwards every TLS
connection to `127.0.0.1:8443` with a PROXY header. The example listens there, like the other
sites; the stream block needs no change.

```bash
sudo cp deployments/nginx/aaestro.conf /etc/nginx/sites-available/aaestro.conf
sudo ln -s /etc/nginx/sites-available/aaestro.conf /etc/nginx/sites-enabled/aaestro.conf
sudo nginx -t && sudo systemctl reload nginx
curl -s -o /dev/null -w '%{http_code}\n' https://aaestro.einsof.shop/ui/   # 200
```

The example limits requests per client address (20 per second, burst 60), caps bodies at 1 MiB
(the control plane's own limit), keeps SSE unbuffered with a 600 s read timeout for direct
streams, and sends HSTS. Do not add `$http_authorization` to a log format.

## 7. Rotate a token

Edit the value in the site directory, then let compose recreate only the services whose env file
changed:

| Token | Edit | Then |
|---|---|---|
| Control token | `control-plane.env` | `check_site_dirs "$SITE/site.env" && site up -d --wait` — recreates `control-plane` only; clients and the web UI need the new value |
| Enforcer token | the same value in `control-plane.env`, `memory-service.env`, `egress-proxy.env` | `check_site_dirs "$SITE/site.env" && site up -d --wait` — recreates all three |
| Model key | `egress-proxy.env` | `check_site_dirs "$SITE/site.env" && site up -d --wait` — recreates `egress-proxy`; running agents keep working (they never held the key) |
| Agent secret | the file under `agents/` | redeploy the graph — see [Secrets](secrets.md#rotating-a-secret) |

Checked: after changing the control token and running `site up -d --wait`, the old token got 401,
the new one 200, the running deployment stayed `ready`, and a new run completed.
The other three rows were not exercised.

## 8. Stop, start, update

| What | Command |
|---|---|
| Stop everything, keep data | Tear down deployments first (`DELETE /v1/deployments/<id>`), then `site down`. Agent containers are not compose services; while one is attached, compose cannot remove the agent network. |
| Start again | `check_site_dirs "$SITE/site.env" && site up -d --wait` — runs and deployment records survive in the volumes. |
| Update | `git pull` in the checkout, `make build-site` (with the site's `IMAGE_TAG`, if you set one), `check_site_dirs "$SITE/site.env" && site up -d --wait`. Running agents keep their old image until you redeploy the graph (a restart, or a control plane restart with re-attach, keeps the image recorded for the deployment). |
| Remove everything, **including data** | Tear down deployments first (`DELETE /v1/deployments/<id>`), then `site down -v` — same reason as above. Deletes runs, deployments, grants, memory, and checkpoints. |

Checked: `DELETE`, `site down`, `site up -d --wait` kept a completed run's record.

## Cost

- Every model call goes through the egress proxy with the key from `egress-proxy.env` and is
  billed to that key. A `service` graph runs until you stop it; its idle backoff is the only brake.
- To stop spending at once, stop the proxy: `site stop egress-proxy` — agents have no other way
  out, so their model calls fail. `site start egress-proxy` resumes. (Not exercised during review.)
- Set a spending limit on the provider's side; the stack has no budget of its own.

## Claude subscription instead of an API key

The reference `claude-code` agent does not use the model key above. Its manifest declares
`spec.model.credential: subscription` (#1099): it calls Anthropic directly with **your own** Claude
subscription, and those calls are billed to that subscription, not to the key in
`egress-proxy.env`. The egress proxy still decides each destination host (`runtime.egress`:
`api.anthropic.com`, `platform.claude.com`) but holds no key for it.

1. On your own machine, run `claude setup-token` and copy the printed token.
2. Put it in `$SITE/agents/agents/01mahhb0e23cht4wvny9h03mfe/CLAUDE_CODE_OAUTH_TOKEN` with an editor
   (directory `0700`, file `0600`, owner uid 1000 — the same rules as in section 2). Never put it
   under `global/` or `groups/`: every agent that lists the key in its allowlist would receive it.
3. Push and build the agent from the repository checkout, then deploy its graph. The CLI reads the
   control token from `AAESTRO_CONTROL_TOKEN`; reuse `TOKEN` from section 4 so the value stays out
   of your shell history (`--control-url` only if `AAESTRO_SITE_PORT` is not 8700):

   ```bash
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-push 01mahhb0e23cht4wvny9h03mfe examples/materials/01mahhb0e23cht4wvny9h03mfe
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-build 01mahhb0e23cht4wvny9h03mfe --wait
   ```

Without the file the deploy fails with `CFG_002`. The token lives in the container environment, so
a running agent keeps the value it started with.

- **Rotate:** follow [Rotating a secret](secrets.md#rotating-a-secret) — write the new value,
  redeploy, and check that the old deployment is torn down.
- **Revoke:** tear down every deployment that runs the agent (`DELETE /v1/deployments/<id>`), check
  that it is `stopped` (`GET /v1/deployments/<id>`), invalidate the token where it was issued (your
  Claude account), and only then delete the file. Deleting the file alone stops nothing that is
  already running — it only blocks the next deploy.

Anthropic's terms apply: use your own subscription with the unmodified Claude Code, and do not
serve other people's requests with it
([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)). A public site that
lets other users submit runs to this agent does exactly that — keep the agent's graph to your own
use.

Anyone who can submit a run to this graph — a control token holder, or a user on a channel
binding — can try to get the token out through the agent's output (the CLI runs with
`bypassPermissions` and can print its environment). Keep the subscription agent for yourself and
put no other user on its channel bindings. The executor replaces the token in results, events and
errors with `[redacted]`, but only the exact string: an encoded or split copy gets through.

## Checking without a real model

To check a change without spending, run a separate project with a fake provider. Put this
override and a second site directory (different `AAESTRO_SITE_NAME`, for example
`aaestro-site-check`, and a different `AAESTRO_SITE_PORT`) outside the repository. Its
`egress-proxy.env` gets a stand-in value such as `ANTHROPIC_API_KEY=fake-key-for-check`, never a
real key: the fake provider stores the keys it receives and returns them without authentication.

```yaml
services:
  fake-provider:
    image: aaestro/fake-provider:0.1.0
    build: {context: /path/to/aaestro, dockerfile: deployments/docker/fake-provider.Dockerfile}
    restart: unless-stopped
    read_only: true
    user: "1000:1000"
    cap_drop: [ALL]
    environment: {FAKE_EMBEDDING_DIMENSIONS: "1536"}
    networks: [site]
    tmpfs: ["/tmp:size=16m"]
  egress-proxy:
    environment:
      AAESTRO_EGRESS_ANTHROPIC_UPSTREAM: http://fake-provider:8000
      AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM: "true"
      AAESTRO_EGRESS_PRIVATE_DESTINATIONS: fake-provider:8000
    depends_on: {fake-provider: {condition: service_healthy}}
  memory-service:
    environment: {AAESTRO_EMBEDDING_BASE_URL: http://fake-provider:8000}
```

The compose file only references the `aaestro/*` images (`image:`, no `build:`), so `--build` does not build
them (it only builds services the override adds, such as `fake-provider`): run `make build-site` (with the
same `IMAGE_TAG`) first.

```bash
docker compose -p aaestro-site-check --env-file <check-dir>/site.env \
  -f deployments/docker/compose.site.yaml -f <override> up -d --build --wait
# ... deploy, run, DELETE the deployment ...
docker compose -p aaestro-site-check --env-file <check-dir>/site.env \
  -f deployments/docker/compose.site.yaml -f <override> down -v
```

## Limits

- `orchestrator.state_artifact_root` is not set: graphs that use `summarize` state compaction or a
  `reference` delivery budget are refused (`GRAPH_001`). None of the shipped graphs do.
- Memory uses SQLite in a volume. The `postgres` memory backend needs pgvector, which
  `postgres:16-alpine` does not have.
- One host only ([architecture](../../../.claude/rules/01-architecture.md) Horizontal Scaling 3).
- Agent artifact volumes are named after the agent, not the site (`aaestro-<agent>.artifacts`):
  another control plane on the same Docker daemon (an E2E run, for example) shares them.
- Back up the volumes as in [Recovery](recovery.md): `aaestro-site_checkpoint-data`,
  `aaestro-site_control-data`, `aaestro-site_memory-data`.
- Agent and graph declarations are keyed by ULID since #1133; a site deployed under the old names
  moves with [declaration keys](declaration-keys.md).
