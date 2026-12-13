# Recyclarr configuration

Review profile changes in `recyclarr.yml` here. The running container reads `/config/recyclarr.yml`, backed by `/srv/docker/volumes/recyclarr/config/recyclarr.yml` on the Docker host. A Git pull alone does not update that file; the deployment step is separate.

- Keep credentials in the existing local Compose environment. This file uses `!env_var` references, not literal API keys.
- Before applying a change, stage the candidate somewhere outside Recyclarr's auto-loaded configuration directory and review it with `docker exec -t recyclarr recyclarr sync --preview --config <container-candidate-path>`. Back up the live YAML before replacing it, then sync and verify the resulting profiles and quality limits in Radarr/Sonarr. Recyclarr's normal scheduled sync also reads the live file.
- Compare the tracked file with the live file to detect drift; do not automatically commit edits from the live volume. Keep Recyclarr state, caches, logs, and backups out of Git.
