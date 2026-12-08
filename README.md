<p align="center"><img src="assets/banner.svg" alt="llm-mcp: 16 local AI tools behind one MCP server" width="100%"></p>

# MCP server for the local tools: `llm-mcp`

[![CI](https://github.com/humorouswarrior/llm-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/humorouswarrior/llm-mcp/actions/workflows/ci.yml) [![Live demo](https://img.shields.io/badge/live%20demo-try%20it-e0a85a)](https://tools.130-210-42-157.sslip.io/) [![Security: gNSI-style](https://img.shields.io/badge/security-mTLS%20·%20authz%20·%20audit%20chain-0b6e69)](SECURITY.md) [![Docs](https://img.shields.io/badge/docs-humorouswarrior.github.io%2Fllm--mcp-e0a85a)](https://humorouswarrior.github.io/llm-mcp/) [![Image](https://img.shields.io/badge/image-ghcr.io%2Fhumorouswarrior%2Fllm--mcp-025579)](https://github.com/humorouswarrior/llm-mcp/pkgs/container/llm-mcp) [![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

> **TL;DR**
>
> - **What:** one Model Context Protocol server that gives coding assistants and any MCP client 16 local tools: code Q&A, document Q&A, SQL and regex builders, commit messages, change reviews.
> - **Why trust it:** every answer carries its verification: citations checked against the code or document, SQL compiled, run and cross-checked, regexes run against test strings.
> - **Security:** mutual TLS with live certificate rotation, a deny-by-default authorization policy and a hash-chained audit log, modelled on OpenConfig gNSI ([SECURITY.md](SECURITY.md)).
> - **Try it:** `claude mcp add --scope user llm-tools -- llm-mcp`, then `llm-mcp --check`.

**▶ [Try the live demo](https://tools.130-210-42-157.sslip.io/)**: a web page that calls three of the tools (SQL, regex, commit messages) through this server's `/mcp` endpoint. The demo runs on a free cloud model; run it yourself and it uses your own llama.cpp server (or the cloud, if you give it a key).

**Project 7.1** from [PROJECT-IDEAS](https://github.com/humorouswarrior/llamacpp-setup/blob/main/docs/PROJECT-IDEAS.md#level-7--new-stack-adjacent-technologies). Every tool built in this setup, offered as one [Model Context Protocol](https://modelcontextprotocol.io) server, so Claude Code (local or cloud) and any other MCP client can call them:

![llm-mcp demo: initialize, list tools, a code search, a code question answered with verified citations, and SQL that is compiled, run and cross-checked](assets/demo.gif)

*Real calls to the real server over stdio, with real results and timings (local `coder` model on an RX 7700 XT). The model's thinking time is played faster, and the elapsed time on screen is the real one.*

| From | Tools |
|---|---|
| [`codeguide`](https://github.com/humorouswarrior/codebase-guide/blob/main/README.md) | `codebase_overview`, `codebase_search`, `codebase_ask`, `codebase_explain`, `codebase_docs` |
| [`docchat`](https://github.com/humorouswarrior/doc-chat/blob/main/README.md) | `documents_read`, `documents_ask`, `documents_summarize` |
| [`qbuild`](https://github.com/humorouswarrior/query-builder/blob/main/README.md) | `regex_build`, `sql_build` |
| [`git ai-commit`](https://github.com/humorouswarrior/commit-writer/blob/main/README.md) | `commit_message` |
| `codeguide diff` (new) | `explain_changes`: a branch, a range or uncommitted work, with reviewer risks; every claim cites a diff line |
| the server | `llm_status`, `job_status`, `job_list`, `job_cancel` (background jobs) |

> 📦 **It needs its sibling projects.** The server loads codeguide, docchat, qbuild and git-ai-commit from the folders next to its own (`../codebase-guide/` and so on), so use it from the parent repository, cloned with `git clone --recurse-submodules`. Or point `LLM_MCP_PROJECTS` at a folder that holds those projects.

### 🔐 Security, modelled on gNSI

The server is treated like network-device management access, borrowing the ideas of OpenConfig **gNSI**
([details](SECURITY.md)):

- **Mutual TLS** with client certificates as identities, and **certificate rotation without a restart**: a new
  certificate is validated before use, and a bad one is rejected while the old one keeps serving (like *certz*).
- **Authorization policy**: deny by default, deny rules win, rules per user or group for tools and filesystem paths,
  versioned, validated before going live, with `llm-mcp policy check` to explain any decision (like *authz* and *pathz*).
- **Tamper-evident accounting**: a hash-chained (optionally HMAC) audit log with `llm-mcp audit verify`, copied to a
  Redis stream (like *acctz*).
- **Redis-shared rate limits** across instances (one atomic Lua script), falling back to local limits if Redis is down.
- **Hardened containers**: non-root, read-only, no capabilities, no-new-privileges; a loopback-only Redis with a
  password file and dangerous commands disabled.

Every answer carries its **verification**: citations checked against the code or document, regexes run against independent tests, SQL compiled, run and cross-checked.

> 📚 **Guides:** [HOW-TO-USE.md](HOW-TO-USE.md), step by step · [DEPLOY.md](DEPLOY.md), running it per session, as a systemd service or in Docker · [HOW-IT-WORKS.md](HOW-IT-WORKS.md), the internals. This README covers what it does and how well, measured.

| | Result (2026-10-29) |
|---|---|
| **Protocol** | MCP revisions 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25; stdio and Streamable HTTP. Works with the **official MCP Python SDK** client (both transports, structured results validated against the schemas) and with **Claude Code** |
| **Deployment** | per session (stdio), an always-on **systemd** user service (`deploy/install.sh`: token, restart, health checks, graceful drain), or a read-only **Docker** container (`deploy/compose.yaml`). See [DEPLOY.md](DEPLOY.md) |
| **Several users** (stage 1) | a key per person (hashed, live reload), per-user folders, sessions bound to their key; round-robin fairness, per-user queue caps and rate limits; audit log; Prometheus `/metrics`; request ids; JSON logs; built-in HTTPS; durable background jobs (SQLite, survive `kill -9`) |
| **Tests** | **72 / 72** through the real transports (+ 6 for the installer): protocol, tools, concurrency, HTTP, robustness (a stuck or failing LLM server, hostile input, broken tools, resource limits), SDK interop, and every model tool against the real model |
| **Speed** (llama.cpp, 3,215 files) | warm search **5 ms** through the protocol (3.8 ms of it protocol overhead) · overview 16 ms warm, 1.9 s cold · change check 40 ms |
| **Memory** | 33 MB with a small repository; ~390 MB with all of llama.cpp scanned and indexed |
| **Dependencies** | none: Python standard library, like every project here |

```text
$ claude-local -p "Find where MAX_SYNC_RETRIES is defined in ~/…/lumen-ledger and how long the worker waits" \
    --mcp-config llm-tools.json
  → ToolSearch · mcp__llm-tools__codebase_search {"repo": "…/lumen-ledger", "query": "MAX_SYNC_RETRIES"}
`ledger/sync/worker.py:7` — 45 seconds
```

*(A real run: Claude Code on the local `coder` model, with this server. Its search result included the file's cached summary, "retrying up to 7 times with a 45-second pause", so no second tool call was needed.)*

---

## Quick start

```fish
claude mcp add --scope user llm-tools -- llm-mcp     # Claude Code, every project (per session)
llm-mcp --check                                      # everything loads? LLM server reachable?
deploy/install.sh install --allow ~/code             # or: an always-on service with a token (DEPLOY.md)
```

Or run the published image (every push to `main` that passes the checks and the vulnerability scan):

```bash
docker pull ghcr.io/humorouswarrior/llm-mcp:latest     # then see DEPLOY.md, "Option C", for the volumes and settings
```

A web page that calls three of the tools (SQL, regex and commit messages) through `/mcp`, with a Local GPU / Cloud
switch, is in [`playground/`](playground/index.html). Run it with `LLM_MCP_PLAYGROUND=1 llm-mcp --http 8000` and open
http://127.0.0.1:8000/. Every model tool takes `backend: "local" | "cloud"`. The cloud is any OpenAI-compatible API
(`LLM_CLOUD_KEY_FILE`; by default Groq's free tier), and its rate limits are waited out instead of failing.

---

## Scale and speed, measured

[`tests/bench_mcp.py`](tests/bench_mcp.py) drives the real server over its real transports; the raw numbers are in [`tests/results/bench-results.json`](tests/results/bench-results.json).

**Protocol:** start-up (spawn → initialized) 73 ms · `ping` < 0.1 ms · `tools/list` 3.6 ms.

**Repositories** (no model):

| Repository | Files | Code sections | Overview cold → warm | First search | Warm search p50 / p95 | With change check | Server RSS |
|---|---|---|---|---|---|---|---|
| lumen-ledger (invented test repo) | 29 | 64 | 10 → 1.5 ms | 0 ms | 0.9 / 1.7 ms | 14 ms | 33 MB |
| gguf-py | 25 | 808 | 151 → 1.5 ms | 3 ms | 3.0 / 4.5 ms | 28 ms | 44 MB |
| this setup | 416 | 3,808 | 579 → 21 ms | 11 ms | 4.0 / 5.1 ms | 30 ms | 84 MB |
| **llama.cpp** | **3,215** | **27,412** | 1,854 → 16 ms | 1,839 ms | **5.3 / 8.6 ms** | 40 ms | 390 MB |

- **First search:** the overview starts building the index in the background, so in this run the search waited for that build. Measured separately on llama.cpp:
  - 0.03 s once the build has finished (~2 s after the overview);
  - 3.6 s with no overview first.
- **Warm overview** is slower on the bigger repositories while that background build is still running.

**Throughput** (llama.cpp, warm):

| | Calls | Rate | Latency | Errors |
|---|---|---|---|---|
| stdio, pipelined | 1,000 searches in 2.3 s | **439 calls/s** | | 0 |
| Streamable HTTP, 8 clients at once | 480 searches | **124 calls/s** | p50 39 ms, p95 91 ms | 0 |

**Documents:**
- `documents_read` on the 477-page Ghostscript manual: 1.35 s the first time (text extraction), then **0.7 ms** per page.
- `documents_ask` on the 65-page Speex manual: **51.7 s, 4.7 s, 3.6 s** for three questions. The first reads the whole manual; the server keeps the document and llama-server keeps its reading cached.

**Model tools:** the protocol adds nothing measurable. A question about llama.cpp took 21–33 s through MCP and 25 s with `codeguide ask`, and the order flipped between runs. The model's own time dominates, and runs vary more than the difference.

### How we got here: every change, measured

| Change | Why | Result | Kept? |
|---|---|---|---|
| **Fair queue per user** (stage 1) | with several users, one person's burst would make everyone wait behind it | round-robin between users: a request sent after four of another user's ran before that user's last two (test) | ✅ |
| **Per-user keys, limits, audit, metrics, HTTPS, background jobs** (stage 1) | a shared server needs identities, limits and records | 15 tests | ✅ |
| **Jobs database created `600` first** | found while checking the container: SQLite's `-wal` / `-shm` files came out `644` (they hold job arguments and results) | all three files `600` (test) | ✅ |
| **Mount the config *folder* into the container** | found by testing: `llm-mcp users` replaces `users.json`, and a single-file Docker mount keeps showing the old file | a key added on the host works in the running container within 2.5 s | ✅ |
| **Inverted index in codeguide's search** | the first benchmark showed each query scoring all 27,412 sections in Python, which threads can't help with | same rankings, now looked up through an index | ✅ |
| **Memoized identifier splitting** | the profile: most of index building was splitting the same identifiers into words millions of times | identical words, each split once | ✅ |
| Single-flight index build + background start after an overview | concurrent searches would each have built the index; the first search after an overview waited for a full build | one build, started in the background | ✅ |
| Smaller structured results | Claude Code gives the model the JSON, not the text; llama.cpp's overview was 24,573 characters | **13,649** (the 60 strongest module links instead of 300, no repeated dependency lists); fixture links still exact | ✅ |
| `sys.stdout` → stderr; qbuild calls captured | qbuild prints its result to stdout, which is the protocol channel | a test checks that every line out is valid JSON-RPC, during `regex_build` too | ✅ |
| Session history cleared per call | codeguide and docchat remember earlier questions; one agent's question must not colour the next answer | stateless calls; documents and indexes still shared | ✅ |
| SDK stdio clients get the test hook via `env` | found by the interop test: the SDK starts stdio servers with a minimal environment | test-only (the real tools don't depend on the environment) | ✅ |

---

## Robustness

Found by deliberately breaking things: a fake LLM server that hangs, drops connections or fails, hostile input, a broken tool file, oversized folders. Bold rows were real failures of the first version, now fixed; all rows are covered by tests.

**When the LLM server misbehaves**

| Situation | First version | Now |
|---|---|---|
| **A model request hangs, and the client cancels** | the model queue stayed blocked: the next model call was still waiting after 15 s, and would have waited up to the tool's 20-minute timeout | the request in flight is cut off (its connection closed, so llama-server stops generating): the next call runs **within 1 s**, and the fake server sees the hang-up in under 2 s |
| **A model request hangs, nobody cancels** | same: the queue blocked for up to 20 minutes | after `--stall-timeout` seconds without progress (default 300) the call ends with *"no progress for 300 s … the next request runs normally"* |
| The LLM server drops the connection / answers HTTP 500 | `isError` (*cannot reach…* / *server error 500*) | the same; the server keeps serving |
| **An unknown model name** | llama-server's raw error | *unknown model 'gpt-9': this server has coder, fast*, before any model work |
| **A long-running server** | each model call left state behind in the tools: request timings appended forever; docchat's reading budget cut by 40% after a context overflow, never restored (later answers would read less) | reset after every model call (tested) |

**Bad input**

| Input | Result |
|---|---|
| Unparseable JSON / not JSON-RPC / unknown method / unknown tool | `-32700` / `-32600` / `-32601` / `-32602` (with the tool list) |
| Missing, wrong-typed, unknown, too long or out-of-range arguments | `isError` with one sentence saying what to change (e.g. ``unknown argument(s): colour (allowed: repo, query, limit, exclude, model)``) |
| A missing path, a file instead of a folder, a folder with no code, an unsupported document | `isError`: `not found: …` / `not a folder` / `no source files found` / `unsupported format` |
| A path outside `--allow`, including through a symlink | refused (symlinks are resolved first) |
| Nothing staged / not a git repository / no database or schema | refused before any model work |
| The LLM server stopped | model tools say `start it with llm start`; the no-model tools keep working |
| 65 model requests at once | the 65th is refused at once with "busy" (`--max-queue`, default 64) |
| A client cancels | a waiting request never starts; a running one stops at its next step; no response is sent (spec) |
| A tool crashes | `isError` with the exception; the server keeps serving |
| The same request id twice while the first runs | `-32600` |
| **100,000 nested brackets** | **the server crashed** (Python's parser overflowed) → now `-32700`, and it keeps serving |
| **An `id` that is an object, `true`, `null` or a fraction** | **answered as if valid** → `-32600` (MCP ids are strings or integers) |
| **A tool `name` that isn't a string** | `-32603` internal error → `-32602` with a sentence |
| **A NUL character in a path** | an internal `ValueError` → *a path cannot contain a NUL character* |
| A message over 16 MB, bytes that aren't UTF-8, an empty batch | `-32600` / `-32700` / `-32600`; the rest of the stream is still read |
| A malformed progress token | no progress notifications, the call still runs |
| **A commit hint starting with `-`** | git-ai-commit read it as an option and failed → passed as data (`--hint=…`) |
| **A tool file that doesn't load** (e.g. a half-saved edit with a syntax error) | the server didn't start → only that tool's MCP tools answer *unavailable: docchat could not be loaded (SyntaxError…)*; the rest work; `llm_status` lists it |
| **A folder with too many files** (e.g. `/`) | scanned it all → refused at once past `--max-files` (default 50,000; for folders outside git, counting stops at the limit) |
| **Too many documents in one call** | all loaded → refused past `--max-documents` (default 500) |
| **Cache memory** | bounded only by count (6 repositories) → also by estimated memory, `--cache-mb` (default 1500; the estimate is 4× the code's size for a scan, 9× with its index, measured on llama.cpp) |
| Very long SQL result cells | clipped to 500 characters |
| HTTP: wrong Origin / no token / no session / unknown session / body > 4 MB | 403 / 401 / 400 / 404 / 413 |
| **HTTP: `Content-Length: -1`** | **the handler waited forever** → 400 |
| **HTTP: idle or half-sent connections** | **each held a thread forever** (300 connections → 297 threads) → closed after 60 s idle (tested: 50 idle connections released) |
| **HTTP: a burst of clients** | the default backlog of 5 made 300 connections take 42 s to open → backlog 128: 2 s |
| HTTP: more than 512 sessions | the least recently used idle one makes room; 503 if all are busy |
| The client goes away mid-call | the server exits in under 2 s (stdio) |
| Ctrl+C / SIGTERM | exits quietly at once |
| The model worker thread dies (it shouldn't: it catches everything) | a new one starts with the next model request; `llm_status` shows `worker_alive` |

---

## Files

```text
projects/mcp-server/
├── README.md            this file: what it does, how well (measured)
├── DEPLOY.md            deploying: per session, systemd service, Docker; configuration, security, operations
├── HOW-TO-USE.md        connecting Claude Code and other clients, the tools, reading results
├── HOW-IT-WORKS.md      protocol, scheduling, caches, the search speed-up, HTTP and security
├── llm-mcp              the server (Python 3.12+, standard library) → ~/.local/bin/llm-mcp
├── deploy/
│   ├── install.sh       installs / operates the systemd user service (status, logs, restart, uninstall)
│   ├── preflight.sh     run before every deploy: all projects' no-model tests + the server's + --check (~1 min)
│   ├── llm-mcp.service  the unit template
│   ├── Dockerfile       the image (+ Dockerfile.dockerignore)
│   ├── compose.yaml     the container: host network on 127.0.0.1, read-only, ~/.config/llm-mcp mounted read-only
│   └── Caddyfile        example: HTTPS for your network in front of llm-mcp (not run here: Caddy isn't installed)
└── tests/
    ├── test_mcp.py      72 tests through the real transports (9 need the model)
    ├── test_install.py  6 tests of deploy/install.sh in a sandbox (stand-in systemctl; real systemd-analyze)
    ├── sdk_client.py    interop client run with the official MCP Python SDK
    ├── bench_mcp.py     the scale / speed benchmark
    └── results/bench-results.json
```

---

## Tests

```fish
python3 projects/mcp-server/tests/test_mcp.py                  # all 72 (9 need llm start), ~5 min
python3 projects/mcp-server/tests/test_install.py              # the installer, in a sandbox, ~10 s
python3 projects/mcp-server/tests/test_mcp.py Protocol LocalTools Concurrency HTTP Robustness Deploy Stage1   # no model, ~1 min
MCP_SDK_PYTHON=/path/to/venv/bin/python python3 projects/mcp-server/tests/test_mcp.py Interop
python3 projects/mcp-server/tests/bench_mcp.py [--no-model]
```

The `Interop` group needs a Python with the SDK (`python3 -m venv v && v/bin/pip install mcp`). The server itself needs nothing.

| Group | Tests | Checks |
|---|---|---|
| Protocol | 8 | version negotiation (4 revisions + unknown, fields per revision); tool schemas; error codes; notifications; batches; duplicate ids; clean stdout |
| Local tools | 11 | overview = the code; search ranking; edits, renames, deletions picked up; cache hits; `exclude`; path errors; `--allow` and symlinks; documents; early errors; status |
| Concurrency | 7 | 350 pipelined calls; model calls serial and in order while local calls answer; progress; cancel waiting and running; flood refused; failing tool; prompt exit |
| HTTP | 5 | sessions; Origin / token / path; SSE progress then result; batch and cancel; 16 clients at once |
| Deploy | 6 | `/health` (no token) vs the API (token); configuration from the environment and a token file; bad configuration fails at start with the reason; graceful shutdown (running calls finish, new ones get 503, `/health` says draining); calls past the grace period get an error; `--check` |
| Robustness | 9 | against a fake LLM server: a stuck request cut off on cancel (and the server sees the hang-up), a stall timeout, dropped connections and HTTP 500, an unknown model; hostile input (deep nesting, bad bytes, 17 MB, bad ids, names, tokens, NUL); a broken tool file; `--max-files` (git and plain folders), `--max-documents`, `--cache-mb`; tool state reset; HTTP bad lengths, idle connections released |
| Stage1 | 15 | user keys (hashes only, `600`, ten concurrent edits, live add / disable, a broken file keeps the last good one); sessions bound to their user; per-user folders; rate limits; per-user queue cap and round-robin fairness; audit entries, request ids, JSON logs, rotation; `/metrics` (admin-only, valid format); HTTPS with a stalled client and plain HTTP to the TLS port; background jobs (only your own, cancel, `600` files); jobs surviving `kill -9`; two servers never running one job; a corrupt jobs database; no writable data folder; `explain_changes` refusing bad refs and paths outside a user's folders |
| Interop | 2 | the official MCP Python SDK over stdio and HTTP, including a real model call with progress |
| With the model | 9 | every model tool: verified answers and "not found"; explanation; document follow-up; summary; regex; SQL on a database and a schema; commit message; docs with progress; `explain_changes` verified |

**Last run (2026-10-29): 72/72 passed**, with `-W error::ResourceWarning`, plus the installer's 6/6. The Docker image (1.2.0) was rebuilt and checked: HTTPS, JSON logs, the jobs database on its volume, and a key added on the host accepted by the running container within 2.5 s (see [DEPLOY §12](DEPLOY.md#12-what-was-verified)). After the codeguide search change, codeguide's own tests (29/29) and its web interface's (26/26) pass too. Claude Code (local model, `--mcp-config`) connected, listed the 12 tools and answered through `codebase_search`.

---

## Limits and ideas

- **One model request at a time** (the GPU's limit). The no-model tools never wait behind it.
- **Memory stays near its peak** after the cache drops repositories (Python keeps freed memory): restart, or use `--allow`.
- **Not implemented:** MCP resources and prompts, sampling, and the newer per-request protocol (`2026-07-28`); clients fall back to the handshake, as tested.
- **Ideas:**
  - a disk cache of search indexes, so a restart skips the 2 s build;
  - `documents_*` over a folder index shared with `codeguide`;
  - the gRPC front (project 7.3) and metrics (7.2) on top of the same worker.
