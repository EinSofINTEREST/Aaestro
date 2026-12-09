# Secrets

**[한국어](../../ko/runbooks/secrets.md)** | English

Where agent secrets come from, how to rotate one, and how to leave the legacy env source.
Background: [Secrets injection](../../../.claude/rules/02-agent-implementation.md).

An agent receives only the `env_allowlist` keys it declares. Each key resolves
**local > group > global**: the first scope that has it wins. A group key must also be listed in
that group's `secrets`, a global key in `groups/global.yaml` `secrets`; a key that is present in a
directory but not listed is not resolved. Failures are `CFG_002` and name the position in
`env_allowlist`, not the key.

Model, decision-provider and remote MCP credentials are not part of this. The egress proxy holds
them in its own environment ([Egress enforcement](../api.md#egress-enforcement)); they are never
read from this source.

## Configuring the source

`runtime.secrets` in `configs/<env>.yaml`:

```yaml
runtime:
  secrets:
    source: files          # env (default, legacy) | files
    dir: /etc/aaestro/secrets   # absolute, required for files
```

The `files` layout, one file per key (the key is an env name):

```
<dir>/global/<KEY>
<dir>/groups/<group>/<KEY>
<dir>/agents/<agent>/<KEY>
```

- A file holds one UTF-8 value, at most 64 KiB, no NUL byte. One trailing newline is removed. Prefer
  writing it from a file or an editor so the value does not land in shell history
  (`echo <value> > KEY` also works).
- `dir` must be outside the repository (`CFG_001` at startup otherwise).
- The source is read at every resolution — there is no cache.

## Rotating a secret

1. Write the new value next to the old one and replace atomically, in the same directory:

   ```bash
   umask 077
   printf '%s' "$NEW_VALUE" > <dir>/groups/<group>/.<KEY>.new   # value from a file or prompt, not typed inline
   mv <dir>/groups/<group>/.<KEY>.new <dir>/groups/<group>/<KEY>
   ```

   A dotted temporary name is skipped by the source (`KEY_PATTERN` is an env name).
2. Redeploy. Secrets are injected as environment variables when a container is created, so a
   running container keeps the old value:

   ```bash
   curl -X DELETE -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" \
     http://127.0.0.1:8700/v1/deployments/<id>
   curl -X POST -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" -H 'content-type: application/json' \
     -d '{"graph": "<graph>"}' http://127.0.0.1:8700/v1/deployments
   ```

3. Revoke the old value at its issuer.

What a control plane restart does: reattaching a deployment rebuilds each agent's environment from
the source again, but it does not touch containers that are already running. Only a replica the
runtime later recreates (an unhealthy restart) is created with the values read at the last start or
reattach, so a restart is not a rotation — redeploy. See also
[What a revocation does not reach](access-control.md#what-a-revocation-does-not-reach).

If the source cannot be read at reattach (a missing file, a broken permission), the deployment is
shown as `lost` with `cannot rebuild from declarations`; fix the file and tear it down or redeploy.

## Moving from the legacy env source

With `source: env` (the default) the group and global scopes are the control plane's own process
environment minus `AAESTRO_*`, and the local scope is empty. Startup logs
`legacy env secret source is deprecated`.

1. For every `env_allowlist` key in use, find its scope: local keys go to
   `<dir>/agents/<agent>/<KEY>`, keys listed in a group's `secrets` to
   `<dir>/groups/<group>/<KEY>`, keys listed in `groups/global.yaml` to `<dir>/global/<KEY>`.
   Keep the key lists in the group files as they are.
2. Create the files with the rules under [File permissions](#file-permissions).
3. Run `aaestro validate` ([Getting started](../getting-started.md)). With a readable `files` source the CLI checks `env_allowlist` against it;
   if the source cannot be read from this host and user (missing, permissions, owned by someone else) it skips only that check and warns.
4. Set `runtime.secrets.source: files` and `dir`, restart the control plane, then redeploy the
   graphs (running containers still hold the env they were created with).
5. Remove the secrets from the control plane's environment.

## File permissions

The source refuses files it cannot trust (`CFG_001` for `dir` at startup, `CFG_002` while resolving):

- `dir`, every directory on the way to a key and the key file must not be writable by group or
  others, and must be owned by root or the user the control plane runs as. A file owned by anyone
  else is refused.
- A file readable by others is **not** refused: it logs `secret file is readable by others` once per
  path. Docker Compose bind mounts cannot set a mode, so prefer `0400`/`0600` where you can.
- Links are followed only while they stay inside `dir` (relative targets), so a `..data` link that
  resolves under `dir` is followed. The source refuses a group/other-writable directory with no
  sticky-bit exception, and the mount point of a Kubernetes Secret or projected volume may itself be
  group/other writable (`1777`). Do not use such a mount point as `dir`: point `dir` at a subdirectory
  you own, or copy the files into an operator-owned directory. A volume's default file mode `0644`
  only triggers the readable-by-others warning; `defaultMode: 0400` avoids it.
- Anything else than a regular file (a directory, FIFO, device) is refused.
