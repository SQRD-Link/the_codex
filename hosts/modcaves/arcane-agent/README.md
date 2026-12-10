# modcaves Arcane agent

Live stack directory: `/srv/docker/compose/arcane-agent`. Deploy only the `arcane-agent` service; Minecraft is a separate stack.

Before rollout:

1. From `modcaves`, check that `curl --fail --silent --show-error --resolve docker.sqrd.link:443:10.10.100.252 https://docker.sqrd.link/api/openapi.json -o /dev/null` succeeds. The Compose mapping uses this LAN path without changing TLS hostname verification.
2. In Arcane Manager, open the **existing** modcaves agent and generate a new enrollment token from **Connection & Agent**. Do not add a replacement record. Save the token in `.arcane-agent-token` beside the live Compose file. With rootful Docker and no user namespace remapping, the agent's default runtime identity is `65532:65532`: give that UID/GID file ownership and set mode `0600`. The old `AGENT_TOKEN` in `.env` is not used by v3. Never commit the token.
3. Verify the existing Compose project and `/app/data` named volume, keep the same project, and back up the volume with the agent stopped before starting v3. Do not remove the volume. Keep the new secret file in place for future recreations.

After rollout, verify the original agent is Online and its container inventory can be read. A running container alone does not prove the tunnel is up.
