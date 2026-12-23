# Getting Started

**[한국어](../ko/getting-started.md)** | English

> **Status**: The framework layers are implemented and the reference solution validates
> end to end. `aaestro run` needs deployed agent containers; commands marked
> *(not implemented yet)* are on the roadmap.

## Prerequisites

- Python **3.12+**
- [uv](https://docs.astral.sh/uv/) (package manager — lockfile is committed)
- Docker Engine **24+** (agent isolation runtime)
- `make` (task automation)

## Setup

```bash
git clone https://github.com/EinSofINTEREST/Aaestro.git
cd Aaestro
uv sync                 # install pinned dependencies
```

Quality gates used locally and in CI:

```bash
make lint               # ruff check + ruff format --check
make typecheck          # mypy (strict on src/aaestro/core)
make test               # pytest unit tests + coverage gate (≥ 70%)
make test-integration   # Docker-based integration tests
```

## Assembling a First Solution

A solution is **assembled from modules** — you wire existing agents and modules into a
graph instead of writing framework code.

### 1. Declare an agent

```yaml
# agents/01mahhb0eaer0t736vv14ktctf/manifest.yaml
apiVersion: aaestro/v1
kind: Agent
metadata:
  name: 01mahhb0eaer0t736vv14ktctf   # declaration key: a ULID the server issues (#1133)
  display_name: researcher
  version: 0.1.0
  group: research               # resource scope membership (optional)
spec:
  model: {provider: anthropic, name: claude-sonnet-5}
  promptset: {ref: promptsets/researcher@0.1.0}
  skillsets:
    - ref: skillsets/web-search@0.2.0
  memory:
    spaces:
      - {ref: memorysets/agent-longterm@0.1.0, as: longterm}
  a2a: {enabled: true}
  runtime:
    resources: {cpu: "1.0", memory: 1Gi}
    env_allowlist: [ANTHROPIC_API_KEY]
```

### 2. Wire a graph (the goal)

```yaml
# graphs/01mahhb0eqs7775ke3eyh7cr37.yaml
apiVersion: aaestro/v1
kind: Graph
metadata: {name: 01mahhb0eqs7775ke3eyh7cr37, display_name: research-pipeline, version: 1.0.0}
spec:
  mode: mission                 # mission (terminating) | service (perpetual)
  goal: answer a query with a researched report
  state:
    schema: aaestro.graphs.schemas:ResearchState
  nodes:
    - {id: planner, agent: agents/01mahhb0e8wr7ksc8j61hcqqw0@0.1.0}
    - {id: researcher, agent: agents/01mahhb0eaer0t736vv14ktctf@0.1.0}
    - {id: writer, agent: agents/01mahhb0ec1fe7jhz6v2hb62sg@0.1.0}
  edges:
    - {from: START, to: planner}
    - {from: planner, to: researcher}
    - {from: researcher, to: writer}
    - {from: writer, to: END}
  connections:                  # A2A peer-call allowlist (equal peers)
    - {caller: researcher, callee: planner}
```

### 3. Declare group resources (optional)

```yaml
# groups/research.yaml
apiVersion: aaestro/v1
kind: Group
metadata: {name: research, version: 0.1.0}
spec:
  quotas: {cpu: "8.0", memory: 16Gi, max_agents: 10}
  secrets: [SEARCH_API_KEY]
  memory:
    spaces:
      - {ref: memorysets/domain-knowledge@0.1.0, as: knowledge, mode: rw}
```

Where the secret values live is set by `runtime.secrets` (`source: files` is the supported source; the
default `env` is legacy and logs a deprecation warning). With `files`, keep one file per key outside the
repository — the value is the file content, never put it in a declaration:

```
<secrets dir>/global/<KEY>                 # keys listed in groups/global.yaml
<secrets dir>/groups/research/SEARCH_API_KEY   # keys listed in groups/research.yaml
<secrets dir>/agents/01mahhb0eaer0t736vv14ktctf/<KEY>      # local keys of one agent
```

```text
# configs/dev.yaml
runtime:
  secrets: {source: files, dir: /etc/aaestro/secrets}   # absolute, outside the repository
```

Files and directories must not be group/other writable. Rotate by replacing the file and redeploying;
see [Secret sources](api.md#secret-sources) and the [secrets runbook](runbooks/secrets.md).

### 4. Validate before deploying

Contract validation runs before anything starts — **if any deploy-time contract check
fails, no container is started**:

```bash
aaestro validate                                # every graph in the repository
aaestro deploy graphs/01mahhb0eqs7775ke3eyh7cr37.yaml    # one graph
aaestro status                                  # what is declared here
aaestro config dev                              # resolved settings for an environment
```

Both `validate` and `deploy` exit non-zero when a check fails, so they compose with
scripts. Add `--json` for machine-readable output. `validate`, `deploy`, `status` and `run`
read the declarations from the configured `registry.roots` (`--env`, `--config-dir`), the same
tree the control plane reads; without a config directory they use the default layout.

`validate`, `deploy` and `run` also check each agent's `env_allowlist`. When `runtime.secrets` is a
readable `files` source, keys are resolved against it (key names and the metadata of the planned keys' files only, not the file content). Only that check is
skipped with a warning (the exit code is unchanged) when the source cannot be read from this host (missing
or unreadable directory) or when you do not own `dir` and a file belongs to another user; if you own `dir`,
a scope directory or file owned by another non-root user fails instead. With the `env` source or no configuration, only the
group and global `secrets` lists are checked and local keys are not resolved. The control plane's deploy-time
validation always runs.

Integrity checks compare records against reality — orphaned checkpoints, dangling
module refs, ghost containers:

```bash
aaestro check observed-state.yaml
```

The state document accepts only the keys `runs`, `checkpoints`, `deployed_refs`, `resolvable_refs`, `running` and `known_agents`; an unknown key or a wrong-shaped value fails the check (`CFG_001`) instead of passing silently. Ids are strings (quote a value YAML would read as a number).

### 5. Run a graph

`run` submits a mission graph and waits for it to reach END. Contracts are validated
before anything is submitted, and agent addresses are given explicitly — the CLI does
not guess container ports:

```bash
AAESTRO_AGENT_TOKEN_01MAHHB0E8WR7KSC8J61HCQQW0=e2e-token-01mahhb0e8wr7ksc8j61hcqqw0 \
AAESTRO_AGENT_TOKEN_01MAHHB0EAER0T736VV14KTCTF=e2e-token-01mahhb0eaer0t736vv14ktctf \
AAESTRO_AGENT_TOKEN_01MAHHB0EC1FE7JHZ6V2HB62SG=e2e-token-01mahhb0ec1fe7jhz6v2hb62sg \
aaestro run graphs/01mahhb0eqs7775ke3eyh7cr37.yaml \
  --input '{"query": "..."}' \
  --agent 01mahhb0e8wr7ksc8j61hcqqw0=http://127.0.0.1:18082 \
  --agent 01mahhb0eaer0t736vv14ktctf=http://127.0.0.1:18083 \
  --agent 01mahhb0ec1fe7jhz6v2hb62sg=http://127.0.0.1:18084
```

Bring the agents up first with `make e2e-up` (fake model provider, no real LLM calls).

Service graphs have no completion, so they are driven with `--service` instead:

```bash
AAESTRO_AGENT_TOKEN_01MAHHB0EAER0T736VV14KTCTF=e2e-token-01mahhb0eaer0t736vv14ktctf \
AAESTRO_AGENT_TOKEN_01MAHHB0E8WR7KSC8J61HCQQW0=e2e-token-01mahhb0e8wr7ksc8j61hcqqw0 \
AAESTRO_AGENT_TOKEN_01MAHHB0EC1FE7JHZ6V2HB62SG=e2e-token-01mahhb0ec1fe7jhz6v2hb62sg \
aaestro run graphs/01mahhb0ehs2zmpt23xmn5c2r1.yaml --service \
  --agent 01mahhb0eaer0t736vv14ktctf=http://127.0.0.1:18083 \
  --agent 01mahhb0e8wr7ksc8j61hcqqw0=http://127.0.0.1:18082 \
  --agent 01mahhb0ec1fe7jhz6v2hb62sg=http://127.0.0.1:18084
```

One iteration is a single `START → … → END` pass; the loop repeats until you
interrupt it. `Ctrl-C` **drains** rather than kills — the current iteration finishes
first, so no half-done pass is left behind. Use `--iterations N` to stop after a
fixed number of passes.

Direct requests reach any agent's Control API without a graph run:

```bash
curl -X POST http://127.0.0.1:18081/v1/invoke \
  -H "authorization: Bearer ${AAESTRO_AGENT_TOKEN_01MAHHB0E4J6R9ZYYK12JNJ3WX:-e2e-token-01mahhb0e4j6r9zyyk12jnj3wx}" \
  -H 'content-type: application/json' \
  -d '{"task_id":"t1","run_id":"direct-1","node_id":null,
       "input":{"msg":"hello"},"trace":{"trace_id":"tr-1"}}'
```

The Control API requires a per-agent token; `GET /v1/health` is the only unauthenticated
endpoint (Docker's healthcheck calls it directly). In production the runtime mints a
random token per agent and injects it — the dev stack uses a fixed placeholder so the
same code path stays exercised.

agentd refuses to start without `AAESTRO_AGENT_TOKEN` (missing, empty or whitespace-only):
it exits with `CFG_001` naming the variable, so a forgotten env never leaves the Control API
open. Running without a token is an explicit opt-in — `AAESTRO_ALLOW_UNAUTHENTICATED=1` —
and is valid only when the bind address is loopback (`AAESTRO_AGENT_BIND_HOST=127.0.0.1`;
the container default `0.0.0.0` is rejected). It logs a warning on start. The token value
never appears in a message or log.

The `make e2e-up` agents call each other over A2A without the access registry — token mode, where
every agent shares one signing key and so could act as another. That is acceptable only in
development or a single trust domain, so it is an explicit opt-in too: the stack sets
`AAESTRO_ALLOW_A2A_TOKEN_MODE=1`, and agentd refuses to start (`CFG_001`) with a signing key, no
registry and no opt-in. See the [API reference](api.md#access-registry).

Every agent service has its own token, so one agent's token cannot call another agent's
Control API (`401`). `make e2e-up` (`compose.e2e.yaml`) reads `AAESTRO_AGENT_TOKEN_<AGENT>`
(the agent key upper-cased, e.g. `01MAHHB0E4J6R9ZYYK12JNJ3WX` for echo) and defaults to `e2e-token-<agent>`; the plain dev
stack (`compose.yaml`) reads `AAESTRO_AGENT_TOKEN_01MAHHB0E4J6R9ZYYK12JNJ3WX` and defaults to `dev-local-token`.

`aaestro run` takes the same per-agent variables, upper-cased with `-` as `_`
(`AAESTRO_AGENT_TOKEN_01MAHHB0E8WR7KSC8J61HCQQW0` for the planner agent; the agent key, not the graph node id), so no token goes on the command
line. If one is unset it falls back to `--agent-token` or `AAESTRO_AGENT_TOKEN`, a single
token for every agent. Export the same variables before bringing the stack up so both sides
read the same value. A mismatched token surfaces as `401` on every node call.

Still on the roadmap *(not implemented yet)*: `aaestro run trace`, `agent invoke`,
`agent logs`, `replay`, `memory reindex`.

## Where to Go Next

- [architecture.md](architecture.md) — how the pieces fit together
- [modules.md](modules.md) — building skillsets, promptsets, memorysets
- [testing.md](testing.md) — writing deterministic tests around LLMs
- [.claude/rules/](../../.claude/rules/README.md) — the full development ruleset
