# Phase 2 Provider Capability Matrix

All provider statuses below were verified directly against the local host environment and provider CLIs (`smolvm`, `instabox`, `altr`, `docker`).

| Provider | Binary / Endpoint | Discovered Resources | Health Status | `provision` | `exec` | `snapshot` / `checkpoint` | `ssh` | Recovery Mechanism |
|---|---|---|---|---|---|---|---|---|
| **SmolVM** | `/Users/bves/.local/bin/smolvm` | `Bves` (2c/4G/20G), `research-sandbox` (2c/6G/20G) | `healthy` | `verified` | `verified` | `verified` | `verified` | `smolvm machine stop/start`, `checkpoint`, `SandboxManager` reservation release |
| **Instabox** | `/Users/bves/.local/bin/instabox` | 4 local profile stems (`101424`, `110462`, `116106`, `3240`); `instabox-sh` (`m_agrcxa3yyva2npikw45qxskz2i`, 4c/8G/20G) via profile key | `degraded` (`whoami` timed out when probing fallback) | `temporarily_unavailable` | `temporarily_unavailable` | `temporarily_unavailable` | `temporarily_unavailable` | `INSTABOX_API_KEY` profile fallback in `InstaboxProvider._run_cli` |
| **Altare** | `/Users/bves/.local/bin/altr` | `timepas` (`bves`, `bvesroy` accounts) | `healthy` | `verified` | `verified` | `unsupported` | `verified` | `altr go pause` / `fork` / `exec`; `RecoveryManager` reallocates on loss |
| **Docker** | `/opt/homebrew/bin/docker` | `0` (daemon stopped) | `unavailable` (`dial unix /var/run/docker.sock: connect: no such file or directory`) | `temporarily_unavailable` | `temporarily_unavailable` | `temporarily_unavailable` | `unsupported` | Container restart / new ephemeral container (`docker run --rm`) |
| **OpenCode** | `/opt/homebrew/bin/opencode` (v2.5.1) | Host CLI | `verified` (host) | N/A | `verified` | N/A | N/A | Probes sandbox first; fails closed without real command/file/test evidence |
| **OpenClaw** | Not installed | `0` | `unsupported` | N/A | `unsupported` | N/A | N/A | `OpenClawWorker` fails explicitly with `CapabilityStatus.UNSUPPORTED` |
