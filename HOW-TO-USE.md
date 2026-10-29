# How to Use `llm-mcp`

A step-by-step guide to giving Claude Code, or any MCP client, the tools of this setup: code search and questions over a repository, questions about documents, verified regex and SQL, and commit messages. All of it runs on the local LLM. For the internals see [HOW-IT-WORKS.md](HOW-IT-WORKS.md); for the measurements see [README.md](README.md).

---

## Contents

1. [Before you start](#1-before-you-start)
2. [Connect Claude Code](#2-connect-claude-code)
3. [Other clients, and sharing one server](#3-other-clients-and-sharing-one-server)
4. [Several users: keys, limits, background jobs](#4-several-users-keys-limits-background-jobs)
5. [The tools](#5-the-tools)
6. [Reading the results](#6-reading-the-results)
7. [Getting the most speed](#7-getting-the-most-speed)
8. [Safety](#8-safety)
9. [Troubleshooting](#9-troubleshooting)
10. [Cheat sheet](#10-cheat-sheet)

---

## 1. Before you start

| Check | Command | Expected |
|---|---|---|
| The local LLM server is running (needed by the model tools only) | `llm status` | `server: running` (if not: `llm start`) |
| The server is installed | `llm-mcp --list-tools` | 12 tools, each marked `model` or `local` |

The `local` tools (overview, search, reading document pages, status) work even when the LLM server is stopped.

---

## 2. Connect Claude Code

Register the server once:

```fish
claude mcp add llm-tools -- llm-mcp                  # this project only (scope "local", the default)
claude mcp add --scope user llm-tools -- llm-mcp     # every project
claude mcp list                                      # llm-tools: … ✔ Connected
```

Claude Code starts `llm-mcp` itself when a session begins and stops it at the end. In a session, the tools appear as `mcp__llm-tools__codebase_search` and so on. You don't call them yourself: ask for what you want and the model picks the tool. You can also name the tool to be sure:

```text
> Use codebase_overview on ~/code/myproject, then tell me where requests are authenticated.
> Use documents_ask on ~/Downloads/contract.pdf: what is the notice period?
> Use sql_build with db ~/data/shop.db: top 5 customers by spend, and run it.
```

**With `claude-local`** (Claude Code on this machine's model), everything stays on this machine. The tool calls happen between the model's turns, so the session and the tools share llama-server's one slot without getting in each other's way.

**With plain `claude`** (Anthropic's models), the tools still run locally, but their results (code excerpts, answers) are sent to the cloud model as part of the conversation, like any other tool output.

To try it without registering it, pass a config for one session:

```fish
echo '{"mcpServers": {"llm-tools": {"command": "llm-mcp"}}}' > /tmp/llm-tools.json
claude-local --mcp-config /tmp/llm-tools.json
```

To remove it: `claude mcp remove llm-tools`.

---

## 3. Other clients, and sharing one server

**Any stdio MCP client** (Claude Desktop, Cursor, Continue, your own SDK script): the command is `llm-mcp`, with no arguments.

```json
{"mcpServers": {"llm-tools": {"command": "/home/you/.local/bin/llm-mcp", "args": ["--allow", "/home/you/code"]}}}
```

**For an always-on service** (systemd, with a token and health checks) **or a container**, see [DEPLOY.md](DEPLOY.md). By hand:

**One server for several clients (Streamable HTTP).** With stdio, each client starts its own server, which keeps its own caches. One HTTP server is shared, so a repository scanned for one client is ready for all of them:

```fish
llm-mcp --http 8767 --token (openssl rand -hex 16)      # → http://127.0.0.1:8767/mcp
claude mcp add --transport http llm-tools http://127.0.0.1:8767/mcp --header "Authorization: Bearer <token>"
```

It listens on 127.0.0.1 only. It refuses browser pages from other sites (via the `Origin` header), and with `--token` it refuses any request without that token.

---

## 4. Several users: keys, limits, background jobs

For a server that other people use (the HTTP mode, usually as a service: [DEPLOY.md](DEPLOY.md)), give **each person their own key** instead of one shared token:

```fish
llm-mcp users add alice --allow ~/code/team          # prints alice's key once: send it to her
llm-mcp users add ops --admin                         # an admin may read /metrics and see every job
llm-mcp users list                                    # names, limits, folders (never the keys)
llm-mcp users rotate alice                            # a new key; the old one stops working
llm-mcp users set alice --model-per-hour 30 --enabled no
llm-mcp users remove alice
```

| What a key gives | Detail |
|---|---|
| **Its own identity** | each call is logged with the user's name in the audit log and the metrics. A session belongs to the key that opened it, so another key can't use or end it |
| **Its own folders** | `--allow` per user, *within* the server's own `--allow`. Paths outside are refused |
| **Limits** (defaults) | 120 model calls per hour, 600 calls per minute, 8 model requests waiting at once. `--model-per-hour`, `--calls-per-minute` and `--max-queued` change them (0 = unlimited) |
| **A fair share of the model** | waiting model requests are served **round-robin between users**: one person's burst doesn't make everyone else wait behind it |

- **Keys are stored only as SHA-256 hashes** in `~/.config/llm-mcp/users.json` (`600`), so a lost key can't be recovered: rotate it.
- **Changes apply while the server runs,** within 2 s, no restart. A broken edit of the file keeps the last good version, and `/health` shows `users_file_error`.
- **Without any keys** (and without `--token`), the server only accepts connections from this machine (stdio, or HTTP on 127.0.0.1), as before.

**Background jobs.** Every model tool accepts `"background": true`: it answers at once with a `job_id` and runs in the queue like any other call.

| Tool | Gives |
|---|---|
| `job_status {"job_id": …}` | `queued` / `running` (with the latest progress) / `done` (with the full result) / `error` / `cancelled` |
| `job_list` | your jobs, newest first |
| `job_cancel {"job_id": …}` | cancels a queued or running job |

- **Jobs survive a restart, even `kill -9`:** queued and interrupted jobs run again when the server is back.
- **Each user sees only their own jobs** (admins see all).
- **Finished jobs are kept 7 days.**

Use it for anything long, like `codebase_docs` on a big repository, or when a client has a short timeout.

## 5. The tools

| Tool | Model? | Use it for | Example arguments |
|---|---|---|---|
| `codebase_overview` | no | the shape of an unfamiliar repository: modules and their real dependencies, entry points, run/test commands, a Mermaid diagram | `{"repo": "~/code/app"}` |
| `codebase_search` | no | finding code by words: identifiers (camelCase and snake_case are split), file names, concepts | `{"repo": "~/code/app", "query": "session token expiry", "limit": 5}` |
| `codebase_ask` | yes | a question answered from the code, with checked `file:line` citations | `{"repo": "~/code/app", "question": "How long does a session stay valid?"}` |
| `codebase_explain` | yes | a step-by-step walk through a file, or one function, class or `Class.method` | `{"repo": "~/code/app", "file": "auth/sessions.py", "symbol": "require_session"}` |
| `codebase_docs` | yes | onboarding docs: README, ARCHITECTURE, MODULES, ONBOARDING, FILES | `{"repo": "~/code/app", "out": "~/notes/app-guide"}` |
| `documents_read` | no | the text of PDF / DOCX / HTML / TXT / MD files, whole or by pages (scanned PDFs are OCR'd) | `{"paths": ["~/Downloads/manual.pdf"], "pages": "10-12"}` |
| `documents_ask` | yes | a question answered from documents, with checked page quotes | `{"paths": ["~/Downloads/manual.pdf"], "question": "What is the warranty period?"}` |
| `documents_summarize` | yes | a cited summary; big documents are summarised part by part | `{"paths": ["~/papers/"]}` |
| `regex_build` | yes | a regex tested against independent test strings and your examples | `{"description": "a UK postcode", "match": ["SW1A 1AA"], "no_match": ["12345"]}` |
| `sql_build` | yes | SQL compiled, run and cross-checked; optionally the result rows | `{"question": "monthly revenue in 2025", "db": "~/data/shop.db", "run": true}` |
| `commit_message` | yes | a Conventional Commits message for what's staged. It never commits | `{"repo": ".", "body": true}` |
| `explain_changes` | yes | what a branch, a commit range or uncommitted work changes, and what a reviewer should check; every claim cites a line of the diff (checked) | `{"repo": "~/code/app"}` · `{"repo": ".", "base": "v1.2", "head": "v1.3"}` · `{"repo": ".", "uncommitted": true}` |
| `job_status` / `job_list` / `job_cancel` | no | background jobs ([§4](#4-several-users-keys-limits-background-jobs)) | `{"job_id": "…"}` |
| `llm_status` | no | is the LLM server up, which model is loaded, the queue, the cache, call statistics | `{}` |

- **Paths** can be absolute, start with `~`, or be relative to the folder the server was started in (for Claude Code, the project folder).
- **`model`** (on the model tools) picks `coder`, `fast` or `chat`. Leave it out: the default is whichever model is loaded, so nothing swaps.
- **`exclude`** (on the codebase tools) takes glob patterns, e.g. `["generated/*", "docs/*"]`.

---

## 6. Reading the results

Every result has a short text for people and, for clients that support it, the same data as JSON (`structuredContent`). Claude Code passes the JSON to the model.

| Field | Meaning |
|---|---|
| `found: false` | the code or document doesn't answer the question. The model is told never to guess, and the answer says what it did find |
| `verified: true` | every citation was found in the code or document (whitespace and quote style don't matter) |
| a citation's `status: "ok"` / `"missing"` | that quoted line is / is NOT in the source. Treat a claim with a missing citation with care |
| `moved_from` | the quote is real, but the model gave the wrong line; this is the corrected one |
| `unverified_names` | names in the answer that exist nowhere in the repository (rare: the model is asked to fix them first) |
| regex `verified: false` | at least one independent test string disagrees. The tests are written by the model too and are sometimes wrong themselves. The failing ones are listed: judge them |
| SQL `cross_check: "agree"` | a second query written a different way gave the same result |
| `isError: true` | the call couldn't be done: the text says why and how to fix it (a bad path, nothing staged, the LLM server stopped, a wrong argument) |

---

## 7. Getting the most speed

| Do | Why |
|---|---|
| Call `codebase_overview` first | it starts building the search index in the background. On llama.cpp (3,215 files) the build takes ~2 s; a search after that takes 0.03 s (a search sent at once waits for the build instead of starting another; with no overview first, the first search takes ~3.6 s) |
| Ask follow-up questions about the same documents | the server keeps the loaded document, and llama-server keeps it in its cache. On the 65-page Speex manual: the first question takes ~50 s (the whole manual is read), the next ones ~3–4 s |
| Run `codebase_docs` once on a repository you'll keep using | its file summaries are used by search and by `codebase_ask` from then on (they find code by what it *does*) |
| Use the HTTP mode for several clients | one cache for all of them |
| Leave `model` out | no model swaps (a swap costs 5–12 s) |

Model tools run **one at a time**, in the order they arrive, because llama-server has one slot. If you start a long `codebase_docs`, model questions wait their turn; the client sees "waiting for 1 earlier model request(s)…". The no-model tools never wait.

---

## 8. Safety

- **Read-only, except `codebase_docs`,** which writes only into its output folder (by default `~/.local/share/llm-mcp/docs/`, never the repository unless you choose that as `out`). `sql_build` opens your database read-only. `commit_message` never commits.
- **`--allow DIR`** (repeatable) limits every path to those folders. Symlinks are resolved first, so a link can't lead outside them.
- **Nothing leaves the machine** except what your MCP client does with the results (see §2 on plain `claude`).
- **Cancelling works.** A client's cancel stops a waiting request at once, and a running one at its next step.

---

## 9. Troubleshooting

| Symptom | Fix |
|---|---|
| A model tool says *the local LLM server is not running* | `llm start` (the no-model tools keep working meanwhile) |
| `claude mcp list` doesn't show ✔ | run `llm-mcp --list-tools` in a terminal: an error there is the reason. Check that `~/.local/bin` is on `PATH` for the client, or give the full path |
| *outside the folders this server may read* | the path isn't under any `--allow` folder |
| *busy: 64 model requests are already waiting* | a client is flooding the queue; wait, or raise `--max-queue` |
| *was stopped: no progress for 300 s* | the LLM server didn't answer for 5 minutes: check `llm status` (a model swap, or the server stuck). The next request runs normally. A slow but healthy machine can use `--stall-timeout 600` |
| *… has more than 50,000 files* | the folder is too big to read whole (often a home folder): pass a subfolder or `exclude` patterns, or raise `--max-files` |
| *more than one call reads (--max-documents 500)* | pass fewer files or a narrower folder |
| *X is unavailable: docchat could not be loaded (…)* | that tool's file is broken or missing (e.g. a half-saved edit); the other tools work. Fix the file and restart the server |
| *unknown model 'x': this server has …* | use one of the names listed, or leave `model` out |
| HTTP 401 *missing or wrong API key* | the key is wrong, rotated, removed or disabled (`llm-mcp users list`) |
| HTTP 403 *this session belongs to another user* | a client reused a session id with a different key: open a new session |
| *rate limit for alice: 120 model calls per hour; try again in N s* | the user's limit: wait, or `llm-mcp users set alice --model-per-hour N` |
| *busy: you already have 8 model requests waiting* | that user's queue is full: wait for answers, or use `background` |
| *explain_changes: this is a shallow clone* | the parent commit wasn't fetched: `git fetch --deepen=10`, or give a `base` that exists |
| A search misses a file you just created | changes are picked up automatically. Repeated calls within one second reuse the last check, so try again a second later |
| An answer is slow | see `llm_status`: the queue length, and which model is loaded |
| The server's own log | stderr: in Claude Code, `claude --debug`; over HTTP, the terminal it runs in |

---

## 10. Cheat sheet

```fish
claude mcp add --scope user llm-tools -- llm-mcp      # connect Claude Code (all projects)
llm-mcp --list-tools                                   # what's available
llm-mcp --allow ~/code --allow ~/Documents             # limit the paths it may read
llm-mcp --http 8767 --token SECRET                     # one shared server: http://127.0.0.1:8767/mcp
llm-mcp users add alice --allow ~/code                 # a key per person (printed once); list / rotate / set / remove
llm-mcp --stall-timeout 600 --cache-mb 800            # limits: give up on a silent model after 10 min; less memory
        --max-files 100000 --max-documents 1000 --max-queue 16
python3 projects/mcp-server/tests/test_mcp.py          # the tests (model tests need llm start)
python3 projects/mcp-server/tests/bench_mcp.py         # the scale / speed benchmark
```
