# Deploying `llm-mcp`

How to run the MCP server for real: per session, as a service that's always on, or in a container. Every command here was run while writing this guide; [§12](#12-what-was-verified) lists the checks.

> 📚 Also: [HOW-TO-USE.md](HOW-TO-USE.md), using the tools · [HOW-IT-WORKS.md](HOW-IT-WORKS.md), the internals · [README.md](README.md), the measurements.

---

## Contents

1. [Choose a deployment](#1-choose-a-deployment) (and [what else gets deployed](#what-else-gets-deployed))
2. [Before you deploy](#2-before-you-deploy)
3. [Option A: per session (stdio)](#3-option-a-per-session-stdio)
4. [Option B: an always-on service (systemd)](#4-option-b-an-always-on-service-systemd)
5. [Option C: a container (Docker)](#5-option-c-a-container-docker)
6. [Serving a team](#6-serving-a-team): keys, HTTPS on your network, monitoring, audit, backups
7. [Configuration reference](#7-configuration-reference)
8. [Security checklist](#8-security-checklist)
9. [Health and monitoring](#9-health-and-monitoring)
10. [Upgrades and rollback](#10-upgrades-and-rollback)
11. [Troubleshooting](#11-troubleshooting)
12. [What was verified](#12-what-was-verified)

---

## 1. Choose a deployment

| | **A. Per session** | **B. Service (systemd)** | **C. Container (Docker)** |
|---|---|---|---|
| What runs | Claude Code starts `llm-mcp` over stdio and stops it at the end | one HTTP server, started at login, restarted on failure | the same HTTP server in an isolated, read-only container |
| Shared by several clients | no (each client has its own server and caches) | yes | yes |
| Survives a client restart (warm caches) | no | yes | yes |
| Isolation | runs as you | runs as you, memory-capped | read-only image and code, no capabilities, memory-capped |
| Setup | one command | `deploy/install.sh install` | `docker compose … up -d` |
| Best for | trying it; one Claude Code session at a time | daily use, several clients, one machine | a stricter sandbox; a machine where you'd rather not run it directly |

### What else gets deployed

`llm-mcp` depends on the other projects, but only one of them is a separate service:

| Component | What it is to `llm-mcp` | Deploy it separately? |
|---|---|---|
| **codeguide, docchat, qbuild** | Python files the server **imports**: they run inside its process | **No.** They're deployed with it: B runs them from this folder, and C copies them into the image. A broken edit to one of them is a broken deployment, which is why [`deploy/preflight.sh`](#before-every-deploy-or-upgrade-preflight) exists |
| **git-ai-commit** | a program the server **runs** for `commit_message`, once per call | **No**, for the same reason |
| **docchat-ui, codeguide-ui** | separate web apps, started from the app menu | **No**: `llm-mcp` doesn't use them |
| **llama-server** (`llm start`) | a **separate service** the model tools call over HTTP | **Yes, if** you want the model tools to work right after a reboot. `llm start` runs a one-off server that isn't restarted after a crash and stops at logout. `llm service install` makes it a real service ([below](#llama-server-as-a-service)) |

To see which version of each project a running server has, check its fingerprints. `/health`, `llm_status` and `llm-mcp --check` show a short hash of each tool's file, e.g. `codeguide 01d358fe5b99`, so you can compare a running service or image with the files on disk.

**Recommendation:** start with **A**. Move to **B** when you use several clients, or want caches to stay warm between sessions. Choose **C** if you want the read-only sandbox.

All three use the same llama-server on this machine (port 8080). That stays where it is, because it owns the GPU.

---

## 2. Before you deploy

```fish
llm start                 # the local LLM server (model tools need it; the others don't)
llm-mcp --check           # does everything load?
```

```text
llm-mcp 1.1.0 · Python 3.14.8 · tools from …/projects
  ✓ codeguide
  ✓ docchat
  ✓ qbuild
  ✓ git-ai-commit
  ✓ git
  ✓ pdftotext
  ✓ tesseract
  ✓ LLM server http://127.0.0.1:8080: coder
```

`--check` exits with 1 if a tool file fails to load, so scripts can rely on it. It needs **Python 3.12 or newer**; older versions get a clear error. 3.12 is tested in the container image, 3.14 on this machine.

### Before every deploy or upgrade: preflight

```fish
deploy/preflight.sh          # ~1 minute: every project's tests that need no model, the MCP server's, the installer's, --check
deploy/preflight.sh --full   # + every test against the real model (needs llm start; ~15-20 minutes)
```

```text
project          tests                      result   time
commit-writer    test_git_ai_commit.py      ok         1s  Ran 18 tests in 0.580s OK
query-builder    test_qbuild.py             ok         1s  Ran 23 tests in 0.592s OK
doc-chat         test_docchat.py            ok        12s  Ran 28 tests in 12.305s OK
codebase-guide   test_codeguide.py          ok         1s  Ran 24 tests in 0.578s OK
mcp-server       test_mcp.py                ok        31s  Ran 45 tests in 30.881s OK
mcp-server       test_install.py            ok         7s  Ran 6 tests in 7.052s OK
…
preflight passed: safe to deploy (restart the service, or rebuild the image)
```

It exits with 1 if anything fails, and shows the failing tests. (Tested: a syntax error planted in a copy of codeguide fails it.)

### llama-server as a service

Only needed for B or C, when model tools should work without you running `llm start` first:

```fish
llm service install              # a persistent unit: restarted after a crash (3 tries / 5 min); start it with llm start
llm service install --at-login   # … and started at every login (coder then holds ~6.5 GB RAM + the GPU all the time)
llm service status               # installed? enabled at login? running?
llm service uninstall            # back to one-off servers
```

- **`llm start`, `llm stop`, `llm restart` and `llm status`** work as before; with the service installed, they use it. The unit has the same command line, 11 GB memory cap and log as `llm start`.
- **The `llm-mcp` unit is ordered after it** (`After=llm-server.service`), but doesn't require it: the no-model tools work without llama-server, and nothing forces the model into memory.
- **Docker (C) uses the same llama-server on the host,** so the same command applies.

---

## 3. Option A: per session (stdio)

```fish
claude mcp add --scope user llm-tools -- llm-mcp
claude mcp list                                   # llm-tools: llm-mcp - ✔ Connected
```

Claude Code starts the server when a session begins and stops it at the end. Options go after `llm-mcp`, e.g. to limit what it may read:

```fish
claude mcp add --scope user llm-tools -- llm-mcp --allow ~/code --allow ~/Documents
```

To undo: `claude mcp remove --scope user llm-tools`.

---

## 4. Option B: an always-on service (systemd)

### Install

```fish
cd ~/Desktop/llamacpp-setup/projects/mcp-server
deploy/install.sh install --allow ~/code                    # port 8767; add --port N to change it
deploy/install.sh install --allow ~/code --register-claude  # … and register it with Claude Code
```

What it does:
1. **Checks the installation** (`llm-mcp --check`) and that the port is free. If the port is taken by another program, it stops and says so.
2. **Creates a random token** in `~/.config/llm-mcp/token`. The folder is `700` and the token file `600`.
3. **Writes the settings** to `~/.config/llm-mcp/env` (`600`): the port, the bind address, the token file, and the allowed folders.
4. **Installs the user unit** `~/.config/systemd/user/llm-mcp.service`, from [`deploy/llm-mcp.service`](deploy/llm-mcp.service), and starts it.
5. **Waits until `/health` says ok,** or shows the last log lines and stops.
6. **Prints how to connect a client.** It never prints the token: the command reads it from the file.

Running it again is safe:
- the token is kept (`--new-token` replaces it);
- the port is remembered;
- any lines you added to `env` are kept.

### Connect clients

```fish
claude mcp add --scope user --transport http llm-tools http://127.0.0.1:8767/mcp \
    --header "Authorization: Bearer "(cat ~/.config/llm-mcp/token)
```

(In bash: `--header "Authorization: Bearer $(cat ~/.config/llm-mcp/token)"`.) Any MCP client that supports Streamable HTTP works the same way: the URL plus that header.

### Operate

| Task | Command |
|---|---|
| Is it up? | `deploy/install.sh status` (systemd status + `/health`) |
| Logs | `deploy/install.sh logs` or `journalctl --user -u llm-mcp -f` |
| Restart (after editing `env` or upgrading) | `deploy/install.sh restart` (running calls get 30 s to finish first) |
| The token | `deploy/install.sh token` |
| Keep it running when you're logged out | `loginctl enable-linger $USER` (user services stop at logout otherwise) |
| Remove the service | `deploy/install.sh uninstall` (keeps settings and token) |
| … and the settings, token and Claude Code registration | `deploy/install.sh uninstall --purge` |

### What the unit does

[`deploy/llm-mcp.service`](deploy/llm-mcp.service):

| Setting | Why |
|---|---|
| `Restart=on-failure`, `RestartSec=3` | comes back after a crash |
| `StartLimitBurst=5` in 120 s | …but a crash loop stops instead of spinning forever |
| `KillSignal=SIGTERM`, `TimeoutStopSec=45` | the server drains: no new calls, and running ones get `LLM_MCP_GRACE` (30 s) |
| `MemoryMax=3G`, `TasksMax=1024` | hard ceilings. The cache stays under `LLM_MCP_CACHE_MB` (1500) by itself |
| `NoNewPrivileges=yes` | the server and the tools it starts can't gain privileges |
| `EnvironmentFile=~/.config/llm-mcp/env` | all settings in one file ([§7](#7-configuration-reference)) |
| `ExecStart=… "…/llm-mcp"` | quoted, so a path with spaces works (systemd splits unquoted paths; this setup's folder had one until it was renamed) |

---

## 5. Option C: a container (Docker)

The image is about 500 MB: Python 3.12 slim, git, poppler and tesseract, plus the five tool files. The container:
- uses the **host network** and listens on **127.0.0.1** only. It reaches llama-server at 127.0.0.1:8080, and nothing outside the machine can reach it;
- runs as **your user id**, with a **read-only** root filesystem, no Linux capabilities, `no-new-privileges`, and a 3 GB memory limit;
- mounts your code **read-only**, at the **same path** as on the host, with `HOME` at the same path too. So `/home/you/code/app` and `~/code/app` mean the same inside and outside;
- keeps its cache (file summaries, PDF text) and generated docs in two named volumes;
- reads its token and users file from `~/.config/llm-mcp`, mounted read-only (the folder, so key changes made on the host are seen within 2 s), not from environment variables.

### Build and start

```fish
cd ~/Desktop/llamacpp-setup/projects/mcp-server
deploy/install.sh token-file                 # creates ~/.config/llm-mcp/token (only the token, no service)
set -x LLM_MCP_CODE ~/code                   # bash: export LLM_MCP_CODE=~/code
docker compose -f deploy/compose.yaml up -d --build
curl -s http://127.0.0.1:8767/health         # {"status": "ok", …}
```

`LLM_MCP_CODE` is the folder the tools may read (and the only one). It's mounted read-only, and also set as the allow-list. To use several folders, point it at a common parent.

Connect clients exactly as in [§4](#connect-clients) (same URL, port and token file).

### Operate

| Task | Command |
|---|---|
| Status / health | `docker compose -f deploy/compose.yaml ps` (shows `healthy` from the built-in health check) |
| Logs | `docker compose -f deploy/compose.yaml logs -f` |
| Stop (drains, exits 0) | `docker compose -f deploy/compose.yaml stop` |
| Restart after an upgrade | `docker compose -f deploy/compose.yaml up -d --build` |
| Remove (keeps the cache volumes) | `docker compose -f deploy/compose.yaml down` |
| … and the cache volumes | `docker compose -f deploy/compose.yaml down -v` |
| Check inside | `docker compose -f deploy/compose.yaml exec llm-mcp python3 /opt/llm-tools/mcp-server/llm-mcp --check` |

`restart: unless-stopped` brings it back after a reboot, as long as Docker starts at boot.

### Things to know

- **Writes.** `codebase_docs` writes to the data volume (`~/.local/share/llm-mcp/docs/…` inside). An `out` inside your code fails with *Read-only file system*, by design.
- **Building on this machine.**
  - **Memory:** with llama-server loaded, memory and swap can be so full that `systemd-oomd` kills the build (exit code 137). Build while the model is unloaded, or cap the build: `docker build --memory 1500m --memory-swap 1500m …`. Its real peak is under 100 MB.
  - **Package downloads:** if Debian's servers are unreachable over IPv6 (downloads stall with `Ign:` lines), pass `--build-arg APT_OPTS="-o Acquire::ForceIPv4=true"`.
  - **No `buildx`:** Compose falls back to the legacy builder, which works (and warns that it's deprecated).
- **Writing your own `docker run` command in zsh?** Use braces: `-v "${CODE}:${CODE}:ro"`. Without them, `$CODE:r` is a zsh modifier: the mount lands at the wrong path, and *read-write*. Fish, bash and the Compose file aren't affected.

---

## 6. Serving a team

For several people sharing one server (stage 1). It builds on Option B or C.

### 1. A key per person

```fish
llm-mcp users add alice --allow ~/code/team          # prints her key once
llm-mcp users add bob --allow ~/code/team --model-per-hour 60
llm-mcp users add ops --admin                         # for /metrics and support
```

Send each key privately. A running server picks up the users file within 2 s, the first user included, with no restart. From then on, every request needs a key. The token from `install.sh` keeps working as an admin key; remove `LLM_MCP_TOKEN_FILE` from `~/.config/llm-mcp/env` if you'd rather only have personal keys. See [HOW-TO-USE §4](HOW-TO-USE.md#4-several-users-keys-limits-background-jobs) for limits, rotation and background jobs.

### 2. HTTPS on your network

By default the server listens on 127.0.0.1 only. To serve other machines, use one of these:

| | How | Notes |
|---|---|---|
| **Built-in TLS** (tested) | in `~/.config/llm-mcp/env`: `LLM_MCP_HOST=0.0.0.0`, `LLM_MCP_TLS_CERT=…/cert.pem`, `LLM_MCP_TLS_KEY=…/key.pem`; then `deploy/install.sh restart` | You need a certificate the clients trust: from your network's CA, or self-signed and distributed. A self-signed one: `openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem -days 365 -subj /CN=llm-box -addext subjectAltName=DNS:llm-box,IP:192.168.1.20` |
| **Caddy in front** (example config, not run here) | keep llm-mcp on 127.0.0.1; run Caddy with [`deploy/Caddyfile`](deploy/Caddyfile) | Caddy manages certificates (`tls internal` for a LAN-only name, or a real certificate for a public domain), and keeps `/metrics` local |
| **SSH tunnel** | `ssh -L 8767:127.0.0.1:8767 llm-box` on each client | No certificates; each user needs SSH access |

The server refuses a non-loopback address without authentication, and without TLS, unless `--allow-plain-http` says a TLS proxy is in front. Open the port in your firewall only to your network.

Clients then use `https://llm-box:8767/mcp` with `Authorization: Bearer <their key>`.

### 3. Monitoring

- **`/health`** (no key): for uptime checks and load balancers.
- **`/metrics`** (admin key): Prometheus text. A scrape job:

```yaml
scrape_configs:
  - job_name: llm-mcp
    scheme: https            # http if it listens on 127.0.0.1 only
    authorization: {credentials_file: /etc/prometheus/llm-mcp-admin-key}
    tls_config: {ca_file: /etc/prometheus/llm-mcp-cert.pem}
    static_configs: [{targets: ["llm-box:8767"]}]
```

Worth alerting on:
- `llm_mcp_llm_server_up == 0` (model tools down);
- `llm_mcp_model_queue > 10` for 10 minutes (more demand than one GPU);
- a rising `llm_mcp_verification_total{result="unverified"}` rate (answers whose citations didn't check out);
- `llm_mcp_auth_failures_total` jumps;
- `llm_mcp_rate_limited_total` by user.

- **Logs:** `LLM_MCP_LOG_FORMAT=json` writes one JSON object per line, with `request` and `user` fields. Every result carries the same request id in `_meta["llm-mcp/request-id"]`, so ask users to quote it.

### 4. Audit and data

| What | Where | Notes |
|---|---|---|
| Audit log | `~/.local/share/llm-mcp/audit.log` (Docker: the data volume) | one JSON line per call and per failed login; `600`; rotated at 10 MB, 5 kept (`LLM_MCP_AUDIT_MAX_BYTES`). Arguments are shortened; results aren't logged, only whether they were verified |
| Background jobs | `~/.local/share/llm-mcp/jobs.sqlite3` (+ `-wal`, `-shm`) | `600`; finished jobs kept 7 days. **Back up** with `sqlite3 jobs.sqlite3 ".backup jobs-backup.sqlite3"` (safe while running), not `cp` |
| Keys | `~/.config/llm-mcp/users.json` | hashes only; back it up with your other configuration |
| Generated docs | `~/.local/share/llm-mcp/docs/<user>/…` | one folder per user |

**Capacity:** one GPU slot means roughly 100–300 model questions per hour *in total* (10–40 s each), shared round-robin between users. If `llm_mcp_model_queue` stays high, the answer is more GPU (stage 2), not a bigger queue.

---

## 7. Configuration reference

Every option is a flag and an environment variable. Flags win over variables, and variables over defaults. For the service, edit `~/.config/llm-mcp/env` and then `deploy/install.sh restart`.

| Flag | Variable | Default | Meaning |
|---|---|---|---|
| `--http PORT` | `LLM_MCP_HTTP` | (stdio) | serve Streamable HTTP on `PORT`, endpoint `/mcp` |
| `--host ADDR` | `LLM_MCP_HOST` | `127.0.0.1` | address to listen on. **Anything but loopback requires authentication and TLS** (it refuses to start otherwise) |
| `--tls-cert F`, `--tls-key F` | `LLM_MCP_TLS_CERT`, `LLM_MCP_TLS_KEY` | none | serve HTTPS (TLS 1.2+) |
| `--allow-plain-http` | `LLM_MCP_ALLOW_PLAIN_HTTP=1` | off | a non-loopback address without TLS: only behind a TLS proxy |
| `--log-format F` | `LLM_MCP_LOG_FORMAT` | `text` | `json`: one JSON object per log line |
| `users …` | `LLM_MCP_USERS` | `~/.config/llm-mcp/users.json` | per-user keys ([§6](#6-serving-a-team)) |
| `--token T` | `LLM_MCP_TOKEN` | none | require `Authorization: Bearer T` |
| `--token-file F` | `LLM_MCP_TOKEN_FILE` | none | read the token from a file (keeps it out of `ps` and the environment) |
| `--allow DIR` | `LLM_MCP_ALLOW` (`:`-separated) | everything | only paths under these folders (symlinks resolved first) |
| `--max-queue N` | `LLM_MCP_MAX_QUEUE` | 64 | model requests that may wait; more are refused with "busy" |
| `--stall-timeout S` | `LLM_MCP_STALL_TIMEOUT` | 300 | stop a model call that reports no progress for S seconds (0 = never) |
| `--grace S` | `LLM_MCP_GRACE` | 30 | on SIGTERM, how long running calls may finish |
| `--cache-mb N` | `LLM_MCP_CACHE_MB` | 1500 | memory for cached scans and documents (estimated) |
| `--max-files N` | `LLM_MCP_MAX_FILES` | 50,000 | refuse bigger folders |
| `--max-documents N` | `LLM_MCP_MAX_DOCUMENTS` | 500 | documents per call |
| | `LLM_HOST`, `LLM_PORT` | 127.0.0.1, 8080 | where llama-server is |
| | `LLM_MCP_DATA` | `~/.local/share/llm-mcp` | generated docs, the audit log, the jobs database |
| | `LLM_MCP_AUDIT`, `LLM_MCP_AUDIT_MAX_BYTES` | `$LLM_MCP_DATA/audit.log`, 10 MB | audit log location and rotation size |
| | `LLM_BACKEND` | `local` | the default model backend, `local` (llama-server) or `cloud`; each call can override it with `backend` |
| | `LLM_CLOUD_URL`, `LLM_CLOUD_MODEL`, `LLM_CLOUD_KEY_FILE` | Groq, `openai/gpt-oss-120b`, none | the cloud backend: an OpenAI-compatible API, its model, and a file holding its key |
| | `LLM_MCP_PUBLIC_DEMO` | off | let callers without a key in as limited `group:public` users (needs a policy on a network address; see SECURITY.md) |
| | `LLM_MCP_PUBLIC_MODEL_PER_HOUR`, `LLM_MCP_PUBLIC_CALLS_PER_MINUTE` | 20, 20 | those users' limits |
| | `LLM_MCP_ALLOWED_ORIGINS` | none | browser origins allowed besides loopback (comma-separated) |
| | `LLM_MCP_PLAYGROUND` | off | also serve the playground page at `/` |
| | `CODEGUIDE_CACHE`, `DOCCHAT_CACHE` | `~/.cache/codeguide`, `~/.cache/docchat` | the tools' caches (shared with the command-line tools) |

A bad value fails at start with the reason, e.g. `LLM_MCP_HTTP='8x' is not a valid int`, so systemd shows it in `status`.

---

## 8. Security checklist

| | A (stdio) | B (systemd) | C (Docker) |
|---|---|---|---|
| Reachable from other machines | no (no network) | no: 127.0.0.1 | no: 127.0.0.1 on the host network |
| Authentication | the client starts it | bearer token, created for you; per-user keys for a team | the same token and keys, from `~/.config/llm-mcp` mounted read-only |
| Per-user limits and audit | n/a (one user) | yes ([§6](#6-serving-a-team)) | yes |
| Web pages on this machine | n/a | refused (`Origin` check, against DNS rebinding) | same |
| What it can read | everything you can, unless `--allow` | `--allow` folders (set it!) | only `LLM_MCP_CODE`, read-only |
| What it can write | `codebase_docs` output only | same | only its two volumes |
| Secrets on disk | none | `~/.config/llm-mcp/token`, `600` | the same file, mounted read-only |

Recommended:
- **Always set `--allow`** (B) or a narrow `LLM_MCP_CODE` (C).
- **Don't put the HTTP port on a public interface.** On your network, use TLS and per-user keys ([§6](#6-serving-a-team)); the server refuses to listen beyond loopback without both. Across the internet, put it behind a proper reverse proxy and VPN, or don't.
- **Rotate the token** with `deploy/install.sh install --new-token`, then update your clients.
- **Mind what a cloud client sees.** Tool results are sent to whatever model your client uses (see [HOW-TO-USE §2](HOW-TO-USE.md#2-connect-claude-code)); with `claude-local`, nothing leaves the machine.

---

## 9. Health and monitoring

`GET /health` needs no token and returns no data from your files:

```json
{"status": "ok", "version": "1.2.0", "uptime_s": 3, "llm_server": true, "worker_alive": true,
 "model_queue": 0, "active_calls": 0, "unavailable": [], "users": 3, "users_file_error": null,
 "tools": {"codeguide": "01d358fe5b99", …}}
```

| Field | Meaning |
|---|---|
| `status` | `ok` (HTTP 200); `draining` while shutting down, or `worker-down` (HTTP 503) |
| `llm_server` | llama-server reachable (checked at most every 5 s). It's informational: the no-model tools work without it, so it doesn't fail the check |
| `model_queue`, `active_calls` | load |
| `unavailable` | tool files that failed to load |
| `users`, `users_file_error` | keys loaded; a broken edit of `users.json` (the last good version stays in force) |
| `tools` | fingerprints of the code that's running |

For metrics, see [§6](#3-monitoring).

The tool `llm_status` gives more: per-tool call counts, latency, errors, cache hits, the cache's estimated size, and the limits in force.

---

## 10. Upgrades and rollback

This setup is a git repository (initialized 2026-10-29, nothing committed yet). Commit before an upgrade; then a rollback is `git checkout <commit>` (or `git stash`), followed by the restart or rebuild below. Run `./ci.sh` (every test that needs no model, all projects) before committing; `git config core.hooksPath .githooks` makes `git push` run it for you:

| Deployment | Upgrade | Roll back |
|---|---|---|
| A | nothing: the next session uses the new files | restore the old files |
| B | `deploy/preflight.sh`, then `deploy/install.sh restart` (drains first) | restore the old files, `restart` |
| C | `deploy/preflight.sh`, then `docker compose -f deploy/compose.yaml up -d --build` | tag before upgrading (`docker tag llm-mcp:1.2.0 llm-mcp:previous`) and point `image:` back at it |

The version is in `/health`, `llm_status` and `llm-mcp --version`. Each tool's fingerprint is there too (`"tools": {"codeguide": "01d358fe5b99", …}`): compare it with `llm-mcp --check` on the host to know whether a running service or image has your latest edits. Compare the **hashes**: the dates are shown in each machine's time zone, and the container uses UTC.

---

## 11. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `install.sh: port 8767 is already in use by another program` | `deploy/install.sh install --port 8768` |
| `the service did not become healthy` | the last log lines are shown; usually a broken tool file (`llm-mcp --check`) or a bad value in `env` |
| The service is gone after logging out | `loginctl enable-linger $USER` |
| Every call: `missing or wrong bearer token` | the client's header doesn't match `~/.config/llm-mcp/token` (after `--new-token`, update clients) |
| `refusing to listen on 0.0.0.0 without a token` | give `--token-file`, or keep the default `127.0.0.1` |
| Container: `not found: /home/you/code/…` | the path isn't under `LLM_MCP_CODE`, or the mount is wrong: `docker inspect llm-mcp-llm-mcp-1 --format '{{json .Mounts}}'` |
| Container build killed (exit 137) | `systemd-oomd` under memory pressure: see [§5](#things-to-know) |
| Model calls fail, the other tools work | llama-server isn't running (`llm start`); `/health` shows `"llm_server": false`. After every reboot? `llm service install --at-login` |
| A fix to codeguide (or docchat, qbuild…) doesn't show up | the service runs the files it loaded at start, and the image has the files it was built with: `deploy/install.sh restart`, or rebuild the image. The fingerprints in `/health` tell you which code is running |
| `… was stopped: no progress for 300 s` | llama-server stuck or swapping models: check `llm status`. The next call runs normally |

---

## 12. What was verified

- **Server features** (6 `Deploy` tests in [`tests/test_mcp.py`](tests/test_mcp.py), with the other 50):
  - `/health` without a token, while the API requires one;
  - configuration from environment variables and a token file;
  - bad configuration failing at start with its reason (a bad number, a non-loopback address without a token, an empty or missing token file, a port in use);
  - **graceful shutdown**: a running call finishes, new requests get 503 with `Retry-After`, `/health` says `draining`, and the process exits as soon as it's done;
  - calls that outlast the grace period end with an error rather than silence;
  - `--check` exit codes.
- **The install script** ([`tests/test_install.py`](tests/test_install.py), 6 tests). These run in a sandbox: a temporary home, and a stand-in `systemctl` that starts the unit's `ExecStart` with its `EnvironmentFile`, as systemd does. Covered:
  - install → a healthy, token-protected service;
  - file permissions (700 / 600);
  - re-install keeping the token and your settings;
  - `--register-claude`;
  - a busy or invalid port refused;
  - restart, status, logs, uninstall and `--purge`;
  - the generated unit passing the real `systemd-analyze verify`.

  The test found three bugs, all fixed:
  - the unquoted path with a space in `ExecStart`, which would have broken the service on this machine;
  - an unescaped `%` in the unit;
  - two settings placed in the wrong section, which systemd would have ignored.

  The script wasn't run against your real systemd: installing a persistent service is your call.
- **`llm service` and the preflight** ([`tests/test_llm_service.py`](https://github.com/humorouswarrior/llamacpp-setup/blob/main/tests/test_llm_service.py), 8 tests). These run in a sandbox, with stand-ins for `systemctl`, `systemd-run`, `pgrep` and `curl`; your real llama-server was never stopped. Covered:
  - the unit it writes (quoted path, restart limits in `[Unit]`, memory cap, passing `systemd-analyze verify`);
  - install with and without `--at-login`;
  - `llm start` using the service, and a preset run as a one-off under another name;
  - a running one-off server moved over to the service;
  - uninstall;
  - the preflight failing on a planted syntax error.
- **The container**, run with exactly the Compose settings:
  - the image builds (Python 3.12.14, so 3.12 is enough), and `--check` passes inside;
  - the **official MCP SDK client** with the token: 12 tools, overview, search, and a model question answered and verified through the host's llama-server;
  - without the token: 401;
  - PDF text and **OCR of a scanned PDF** inside the image;
  - paths outside `LLM_MCP_CODE` refused; writing into the read-only code fails cleanly; docs written to the volume;
  - `docker stop` → drained and exited 0 in 0.17 s;
  - `docker compose … build` builds the shipped file.
