# Phase 2 Known Limitations

1. **Docker Daemon Not Running on Host**: `/var/run/docker.sock` is not active on the reference macOS host, so `DockerProvider` reports `temporarily_unavailable` until Docker Desktop / Colima is started.
2. **Instabox Fallback Latency**: Although local profile keys (`~/.config/instabox/profiles/101424.key`, `110462.key`, `116106.key`) authenticate successfully when passed via `INSTABOX_API_KEY`, sequential `whoami` probing in `InstaboxProvider._auth_status` can exceed the 15s CLI timeout on slow network responses and fall back to `temporarily_unavailable`.
3. **OpenClaw Not Installed**: `openclaw` is not installed on the host or guest VM images; `OpenClawWorker` intentionally fails closed with `CapabilityStatus.UNSUPPORTED`.
4. **Logical vs Binary Tool Names**: Agent 2's `WorkerRegistry` uses logical permission names (`run_command`, `read_file`, `write_file`) while Linux sandboxes probe binaries via `command -v`. `ExecutionWorker.probe_tool` maps known logical tool names to `sh` while probing actual binaries (`python3`, `git`, `pytest`, etc.) directly.
5. **Phase 3 Deferred**: External Plane issue-tracker sync (`PLANE_ENABLED=false`), n8n webhooks (`N8N_ENABLED=false`), Redis queues, and autonomous multi-repo execution remain stubbed for Phase 3.
