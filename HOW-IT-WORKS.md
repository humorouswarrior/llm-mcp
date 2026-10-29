# How `llm-mcp` Works

The internals of the MCP server: how the protocol is handled, how calls are scheduled on one GPU, what is cached, and how it was made fast at scale. For setup see [HOW-TO-USE.md](HOW-TO-USE.md); for the measurements see [README.md](README.md).

---

## Contents

1. [The big picture](#1-the-big-picture)
2. [The protocol](#2-the-protocol)
3. [Scheduling: one GPU, many callers](#3-scheduling-one-gpu-many-callers)
4. [Caches and change detection](#4-caches-and-change-detection)
5. [Making search fast at scale](#5-making-search-fast-at-scale)
6. [Wrapping tools that were written for a terminal](#6-wrapping-tools-that-were-written-for-a-terminal)
7. [Results that agents can use](#7-results-that-agents-can-use)
8. [The HTTP transport and security](#8-the-http-transport-and-security)
9. [When things go wrong](#9-when-things-go-wrong)
10. [Several users](#10-several-users)
11. [Explaining changes](#11-explaining-changes)
12. [How it was tested](#12-how-it-was-tested)
13. [Limits](#13-limits)

---

## 1. The big picture

```mermaid
flowchart LR
    subgraph Clients
        CC["Claude Code<br/><small>stdio</small>"]
        SDK["any MCP client<br/><small>stdio or HTTP</small>"]
    end
    subgraph Server["llm-mcp (one process)"]
        P["protocol<br/><small>JSON-RPC, validation</small>"]
        L["local pool<br/><small>8 threads</small>"]
        W["model worker<br/><small>1 thread, FIFO, bounded</small>"]
        C[("caches<br/><small>repos · indexes · documents</small>")]
    end
    subgraph Engines["the existing tools, imported"]
        CG["codeguide"]
        DC["docchat"]
        QB["qbuild"]
        GC["git-ai-commit<br/><small>(subprocess)</small>"]
    end
    LLM["llama-server<br/><small>one slot</small>"]
    CC --> P
    SDK --> P
    P -->|"overview, search,<br/>read, status"| L
    P -->|"ask, explain, docs,<br/>regex, SQL, commit"| W
    L --> C
    W --> C
    C --> CG
    C --> DC
    W --> QB
    W --> GC
    CG --> LLM
    DC --> LLM
    QB --> LLM
    GC --> LLM
```

- **No logic is copied.** The server loads `codeguide`, `docchat` and `qbuild` as Python modules (they're single files without a `.py` extension, loaded with `SourceFileLoader`) and calls their functions. Answers, checks and caches are exactly the command-line tools'. `git-ai-commit` reads the staged diff from its current folder, so it runs as a subprocess in the repository.
- **One file, standard library only,** like every other project here: no `pip install` needed to run it.

---

## 2. The protocol

MCP is JSON-RPC 2.0: requests with an `id` get exactly one response, notifications get none.

| Message | What the server does |
|---|---|
| `initialize` | agrees on the protocol version: the client's own if supported (`2024-11-05`, `2025-03-26`, `2025-06-18`, `2025-11-25`), else the newest. Declares the `tools` capability |
| `tools/list` | the 12 tools with JSON-Schema `inputSchema`; from `2025-06-18`, also `title` and `outputSchema`; from `2025-03-26`, `annotations` (read-only, not destructive, closed world) |
| `tools/call` | validates the arguments, then runs the tool on the pool or the model worker (§3) |
| `ping` | `{}` |
| `notifications/cancelled` | marks the call cancelled (§3); no response, as the spec requires |
| `server/discover` | "method not found". Newer SDK clients probe it first for the newer per-request protocol (`2026-07-28`) and fall back to `initialize` on any error. The official Python SDK 2.3 does exactly that (tested) |
| batches (`[...]`) | each message is handled. Batches were part of `2025-03-26`, and accepting them costs nothing |

Errors follow the spec's split:

| Kind | Example | Sent as |
|---|---|---|
| Protocol problem | unparseable JSON | `-32700` |
| | not JSON-RPC | `-32600` |
| | unknown method | `-32601` |
| | unknown tool | `-32602` (with the tool list) |
| Problem the model can fix | a missing argument, a wrong type, an unknown key, a bad path, nothing staged | a normal result with `isError: true` and a sentence saying what to change. Models read results, not protocol errors, so they can correct the call |

Argument checking is a small JSON-Schema subset written for these tools:
- types (a boolean is not an integer);
- required and unknown keys;
- string lengths and `enum`;
- number ranges;
- array sizes and items.

---

## 3. Scheduling: one GPU, many callers

llama-server runs with one slot (`-np 1`, the VRAM budget), so two model requests at once would only queue inside llama-server, where nothing could cancel or order them. The server does the queueing itself:

- **Model tools → one worker thread.** Waiting calls are queued per user and served round-robin between users ([§10](#10-several-users)); a single user's calls keep their order. A caller whose request waits gets a progress note: "waiting for 2 earlier model request(s)…".
- **The queue is bounded** (`--max-queue`, default 64). Beyond that, a call is refused at once with `isError` ("busy…"), so a looping agent can't pile up hours of work.
- **No-model tools → a pool of 8 threads.** They never wait behind model work. Tested: an overview returns in under 1 s while 1.2 s of model work is queued, and a search returns in under 1 s while `codebase_ask` runs.
- **Progress.** When a call carries `_meta.progressToken`, every progress line of the underlying tool becomes a `notifications/progress`, with a strictly increasing `progress` value and a message. Sources:
  - codeguide and docchat: each already had a single `progress()` function, which codeguide now routes through a `PROGRESS` callback, as docchat did for its web UI;
  - qbuild: its stderr lines.
- **Cancellation.**
  - A cancelled call that is still waiting is dropped when its turn comes; it never starts.
  - A running call is stopped **at once**: the model request in flight is cut off (§9), and if the tool is between requests, its next progress step raises.
  - `commit_message`'s subprocess is killed.
  - Cancelled calls send no response.
- **Stalls.** A watchdog aborts a model call that has reported no progress for `--stall-timeout` seconds (default 300) and returns an error, so a stuck LLM server can't hold the queue. Long jobs such as `codebase_docs` report progress after every batch, so they're never mistaken for a stall.
- **A failing tool never takes the server down.**
  - A tool's own error (`sys.exit("tool: …")` in the CLIs) becomes `isError` with that sentence.
  - Any other exception becomes `isError` with its type, and is logged to stderr.
- **Leaving.** When the client closes stdin, the server exits at once, even with a model call running (`os._exit`). It doesn't hang around holding the slot.

---

## 4. Caches and change detection

The command-line tools start cold on every run: `codeguide ask` on llama.cpp scans 3,215 files and builds its search index each time. A long-lived server can keep that work:

| Cache | Key | Kept | Rebuilt when |
|---|---|---|---|
| Repository scan (files, symbols, imports, modules) | real path + `exclude` + vendored | 6 repositories (least recently used dropped) | a file is added, removed or changed |
| Search index | the scan + which model's file summaries | with its scan | the scan changes, `codebase_docs` writes new summaries, or another model's summaries are asked for |
| Overview | the scan | with its scan | the scan changes |
| Documents (a docchat `Chat`: pages, search index) | every file's path, size and mtime | 12 document sets | any of them changes |

**Change detection without rescanning.** Before using a cached scan, the server lists the repository's files (`git ls-files` or a walk) and hashes each file's path, size and modification time. On llama.cpp that takes about 50 ms, against 1.8 s for a scan. Calls within 1 s of the last check reuse it, because agents fire bursts of searches. Tests cover a new function being found, a renamed function disappearing from results, and a deleted file dropping out.

**What the caches don't change: model time.** A model question takes the same through MCP as with the command-line tool (on llama.cpp, 21–33 s through MCP vs 25 s with `codeguide ask` in the final run, and the order flipped between runs). The model's work dominates, and the variation between runs is bigger than the few seconds of scanning saved. What caching wins is the no-model tools (milliseconds instead of seconds) and follow-up questions about documents (below).

**No hidden conversation.** codeguide's and docchat's sessions remember earlier questions (for follow-ups in their own chat modes). The server clears that before every call, so one agent's question never colours another's answer. What's kept across calls is only what's safe to share: scans, indexes, loaded documents, and llama-server's prompt cache. That last one is why the second question about the same document takes 3–4 s instead of 50.

**Index building is single-flight.** The index is built outside the repository's lock by one thread; calls that arrive meanwhile wait for that build instead of starting their own. `codebase_overview` starts the build in the background, because a search usually follows. Measured on llama.cpp: the first search 3.6 s with no overview; 0.03 s once the background build has finished (~2 s after the overview).

---

## 5. Making search fast at scale

The first benchmark showed a problem single calls had hidden:
- 1,000 pipelined searches on llama.cpp ran at **15 calls/s**, although one search took 23 ms;
- under 8 concurrent HTTP clients, the median latency was **416 ms**.

The profile showed two hot spots in codeguide's `Index`. Both were fixed in codeguide itself, so `codeguide ask` and its web UI got faster too:

| | Before | Change | After |
|---|---|---|---|
| **Ranking a query** | scored all 27,412 code sections of llama.cpp: 19 ms per query, CPU-bound Python, so threads didn't help (GIL) | an **inverted index**: for each word, the sections containing it and its count; a query scores only those sections. Same BM25 formula, same summation order, same tie-break | **1.4 ms** (13×) |
| **Building the index** | 95% of the time splitting identifiers into words (`parseHTTPRequest` → `parse`, `http`, `request`, …) 4 million times | **memoized per identifier** (code repeats the same identifiers thousands of times; the memo is capped at 400k entries) | **2.0 s** instead of 5.2 s |

**Results are identical, not just similar.** The old and new implementations were compared on the invented repository, gguf-py and llama.cpp: the ranking and the selected code sections were the same for every test query, and so were the extracted words for 300 files. codeguide's own 29 tests and its web UI's 26 tests still pass.

**Effect on the server** (llama.cpp):

| | Before | After |
|---|---|---|
| 1,000 pipelined searches over stdio | 15 calls/s | **443 calls/s** |
| HTTP, 8 clients at once | 19 calls/s, median 416 ms | **143 calls/s, median 46 ms** |
| One warm search, through the protocol | 23 ms | **5 ms** |

**Results are capped for agents.** Claude Code gives the model the `structuredContent` JSON, so its size is context the agent pays for. On llama.cpp the overview's JSON was 24,573 characters: it repeated each module's dependencies, and listed all 300 module-to-module links. It now has:
- the **60 strongest links**, with their total;
- the **40 largest modules**;
- no repeated dependency lists.

That's **13,649 characters**. Searches asking for more than 10 results get shorter code excerpts.

---

## 6. Wrapping tools that were written for a terminal

| Problem | Solution |
|---|---|
| **stdout is the protocol channel** (stdio transport): one stray `print` corrupts it, and qbuild prints its JSON result to stdout | at start-up `sys.stdout` is pointed at stderr, and protocol messages go to the saved real stdout. qbuild calls run inside a capture: stdout is collected as its result, stderr lines become progress. A test checks that every line the server writes is valid JSON-RPC, including during `regex_build` |
| The CLIs exit with `sys.exit("tool: message")` | caught (`SystemExit`). The tool prefix is removed and the sentence returned as `isError` |
| codeguide and docchat are module-level singletons with a global `PROGRESS` | only the single model worker sets them, so there's never a second caller |
| `git-ai-commit` reads its current folder | run as a subprocess with `cwd` = the repository, `--print` only. Before the model is asked, the server checks that it's a git repository and that something is staged |
| qbuild's `sql` needs a schema file | an inline `schema` argument is written to a temporary file and removed afterwards. `db` paths go through the path checks; qbuild opens the database read-only |

---

## 7. Results that agents can use

Each tool returns two forms:
- **`structuredContent`**: JSON matching the tool's `outputSchema`. The official SDK validates it against that schema (tested), and Claude Code passes it to the model.
- **A text rendering**: concise Markdown with ✓ / ✗ marks, for clients and people that read text, and for protocol revisions before `2025-06-18`, which have no structured results.

The tool descriptions say when to use each tool, how long it takes, and what "verified" means. That's what a model reads when it chooses a tool, so they're written for a model, not for a man page.

---

## 8. The HTTP transport and security

Streamable HTTP, as in the `2025-03-26`+ revisions:
- **One endpoint, `/mcp`.**
- **`initialize` creates a session,** with a random `Mcp-Session-Id` header. Other requests without it are refused (400); with an unknown one, 404, so the client initializes again. `DELETE` ends a session and cancels its calls. Sessions idle for an hour are forgotten.
- **Responses:**
  - a POST with only notifications gets `202`;
  - other requests get `application/json`;
  - a `tools/call` gets an **SSE stream**: its progress notifications, then the result. A keep-alive comment goes out every 15 s.
  - `GET` (a server-initiated stream) is `405`: nothing here starts on the server's own initiative.
- **Disconnects.** A client that disconnects doesn't cancel its call (the spec says so); a `notifications/cancelled` does, and closes that stream.

**Lifecycle, for running it as a service:**
- `GET /health` (no token, no data): `ok`, `draining` or `worker-down`, with load and whether llama-server answers.
- **SIGTERM drains**: new requests get 503 with `Retry-After`; running calls get `--grace` seconds (30) to finish; the rest end with an error result rather than silence. Then it exits 0. A second signal exits at once.
- **Configuration** also comes from `LLM_MCP_*` variables and a token file, so systemd and Docker need no command-line flags. Bad values fail at start with the reason.
- See [DEPLOY.md](DEPLOY.md) for the systemd unit and the container.

Security (it's a local tool that reads your files):
- it binds to **127.0.0.1**; another address needs a token, or it refuses to start;
- it refuses requests whose **`Origin`** isn't localhost, so a web page can't reach it by DNS rebinding;
- **`--token`** requires `Authorization: Bearer`;
- **`--allow`** limits paths, after resolving symlinks;
- request bodies are capped at 4 MB.

---

## 9. When things go wrong

The robustness work started with a fault-injection probe:
- a **fake LLM server** that hangs, drops the connection or answers HTTP 500, standing in for llama-server;
- hostile input on both transports;
- a deliberately broken tool file;
- oversized folders.

It found nine real failures. The README lists them with before and after; the mechanisms behind the fixes:

**Cutting off a model request in flight.** The four tools wait on llama-server through Python's `http.client`, with their own timeouts (up to 20 minutes). A cancel used to take effect only at the tool's next progress step, after that wait. Now:
- `http.client.HTTPConnection.connect` is wrapped once at start-up. Every connection the model worker opens is recorded on the call it belongs to (a thread-local says which call is running).
- `Call.abort()` shuts those sockets down. The tool's blocked read fails at once; it reports "cannot reach the server" and exits, and the server turns that into a silent cancel or a stall error, because it knows it caused it.
- llama-server sees its client go away and stops generating, so the GPU is free too. The test's fake server records the hang-up within 2 s of the cancel.
- Subprocesses (`git-ai-commit`) are recorded the same way, and killed.

**Tools written for one run per process.** The CLIs keep some module-level state that a long-lived server would accumulate:
- every request's timings (`TIMINGS`, appended forever);
- docchat's reading budget, which shrinks by 40% after a context overflow and is never restored, so every later document answer would read less.

After every model call the server resets both, and the progress callbacks. A test-only tool dirties that state on purpose; the test then checks it's clean on the next call.

**A broken tool is only a broken tool.** Each tool file is imported separately, and a failure is recorded instead of raised. Only that tool's MCP tools return *unavailable: … could not be loaded (SyntaxError …)*, and `llm_status` lists it. Tested with a half-written `docchat` copied into a scratch layout via `LLM_MCP_PROJECTS`.

**Input that used to crash or confuse.**
- *Parsing.* 100,000 nested brackets overflow Python's JSON parser (`RecursionError`, not a `ValueError`), which ended the stdio loop. Every parse failure is now a `-32700`. Messages over 16 MB are skipped to the next newline without being held in memory (`readline` with a limit). One bad message can never end the session.
- *Ids.* MCP ids must be strings or integers. Objects used to be echoed back (which broke the test client's own reader, an instructive accident); `true`, `null` and fractions were accepted. Now all four are `-32600`.
- *Names, arguments, progress tokens and paths* are type-checked, so a list as a name gets `-32602` rather than an internal error, and a NUL in a path a plain sentence.
- *The commit hint* is passed as `--hint=…`, so a hint starting with `-` can't be read as an option.

**Size limits, before the work.**
- *Folders:* the file count is checked before scanning. For a folder outside git, the count stops as soon as it passes the limit, so pointing the server at `/` is refused in moments instead of scanning for minutes.
- *Documents per call* are capped.
- *Memory:* the cache is bounded by estimated memory as well as by count. Each repository's code size is multiplied by 4 (scan) or 9 (with its index), factors measured on llama.cpp's 35.7 MB of code. The least recently used entries go first; the newest always stays.

**HTTP threads.** Each connection has a thread, and the handler had no timeout, so idle or half-sent connections held threads forever: 300 connections → 297 threads. Now:
- connections time out after 60 s idle (tested with 50, all released);
- a negative or non-numeric `Content-Length` is a 400 instead of a read that never returns;
- the listen backlog is 128 instead of 5 (a burst of 300 connections: 42 s → 2 s to open);
- sessions are capped at 512.

**The worker can't die.** It catches everything a tool can raise, `BaseException` included. If its thread were ever gone, the next model request starts a new one, and `llm_status` reports `worker_alive`.

---

## 10. Several users

What changes when the server is shared. All of it is in the one file, with the standard library only.

**Keys.**
- **What's stored:** `llm-mcp users add` creates a random key (`lmcp_` + 43 URL-safe characters, 256 bits) and stores only its SHA-256 in `users.json`.
- **Edits are safe:** the file is written under an exclusive lock (`fcntl`), to a temporary file that's renamed into place, mode `600`. Tested: ten `users add` commands at the same moment all survive.
- **Live reload:** the server re-reads the file when its modification time changes, checked at most every 2 s. A file that doesn't parse leaves the previous users in force, reported in `/health`.
- **Matching:** a request's key is hashed and looked up. The single `--token` (compared in constant time) still works, as an admin.
- **Sessions:** a session remembers the user who opened it; any later request on it with another key gets 403. A session id is something a client can leak, so it must not work as a credential.

**Per-user folders.**
- Each call runs with its user in a thread-local, and the one path check every tool goes through (`Paths.resolve`) applies the server's `--allow` and the user's folders.
- `explain_changes` checks the repository's root as well, because git reads the whole repository even when given a subfolder (tested).
- Non-admins see the *number* of cached repositories in `llm_status`, not their paths.

**Fairness and limits.**
- **Round-robin queue:** waiting model calls sit in one queue per user, and a turn list visits those users in order. Tested: Bob's request, sent after four of Alice's, ran before her last two.
- **Per-user cap:** waiting model requests are capped per user (default 8), on top of the global cap (64).
- **Rate limits:** two sliding windows per user, model calls per hour (default 120) and all calls per minute (default 600). A refused call doesn't count against the window.

**Audit log.**
- **What each line says:** one JSON line per call, with time, request id, user, tool, arguments, outcome, milliseconds, `verified` when the result has it, and the job id for background work. Plus a line for every failed authentication, with the remote address.
- **What it leaves out:** text arguments are cut at 200 characters, and an inline SQL schema is replaced by its size. Nothing of a result is written except the verdict.
- **Storage:** mode `600`, rotated at 10 MB with 5 kept (`LLM_MCP_AUDIT_MAX_BYTES` to change). A full disk is reported once in the log, and calls never fail because of it.

**Metrics.**
- **`/metrics`** gives Prometheus text: calls by tool, user and outcome; a duration histogram per tool; verified vs unverified results; rate-limit refusals; authentication failures; cache events; finished background jobs. Gauges cover queue length, active calls, llama-server up, estimated cache size, users and build version.
- **Access:** admin keys only, because it names users. With no keys configured, anyone on loopback can read it.
- **Correlation:** every result carries `_meta["llm-mcp/request-id"]`, the same id as in the log and the audit, so a user's bug report can be matched to its log lines. `--log-format json` writes the log as JSON for log collectors.

**HTTPS.**
- **Built in:** `--tls-cert/--tls-key` use the standard `ssl` module, TLS 1.2 or newer.
- **No stalls:** the server accepts a connection, wraps it without handshaking, and does the handshake in that connection's own thread under the idle timeout. Tested: a client that connects and never handshakes doesn't delay anyone else.
- **Bad clients are quiet:** plain HTTP to the TLS port, and broken handshakes, are dropped without a traceback.
- **Start-up rules:** a non-loopback `--host` requires authentication (keys or token) *and* TLS, unless `--allow-plain-http` says a TLS proxy is in front ([`deploy/Caddyfile`](deploy/Caddyfile) is an example; it wasn't run here, because Caddy isn't installed).

**Background jobs.**
- **Storage:** a model call with `background: true` becomes a row in `jobs.sqlite3` (WAL mode, the file and its `-wal`/`-shm` all `600`) and a normal call in the queue. Its progress and result go to the row instead of a connection, and it obeys the same fairness and limits.
- **Ownership:** each row records the process that queued it. At start-up a server takes over only the jobs whose process is gone, so several servers can share the database (e.g. one per stdio client) without running a job twice. Tested both ways: `kill -9` during a job, after which the next server finishes both jobs; and a second server starting while the first works, where the job runs once.
- **Damage and permissions:** a database that doesn't open is moved aside (`jobs.sqlite3.corrupt-…`) and a new one started. If the data folder isn't writable, only `background` is unavailable; everything else works.
- **Shutdown:** a drain doesn't wait for background jobs. They're in the database, so they continue after the restart.

---

## 11. Explaining changes

`explain_changes` (also `codeguide diff` on the command line) is two halves, like the other tools:

| Half | What |
|---|---|
| **Facts from git, no model** | which commits; each file's status (added, deleted, modified, renamed with its old name, binary, untracked) and line counts; and **which functions and classes were added, removed or changed**. The last comes from parsing both versions with codeguide's own symbol extraction and intersecting their line ranges with the changed lines |
| **The explanation, checked** | the model gets those facts and the diff, with each line numbered on its side (new or old), and writes a summary, per-file explanations and reviewer risks. Every claim cites `file, side, line, quoted line`. The quote must be on that side of that file's hunks (near the line, or elsewhere, then corrected), and any name it uses must exist in the repository or the diff, or the model is asked again |

Details that make it hold up:
- **Refs are checked** (`rev-parse --verify --end-of-options`), and anything starting with `-` is refused, so a ref can't become a git option.
- **Your git configuration can't change the output:** `diff.noprefix`, `diff.external`, `color.ui` and quoted paths are all overridden.
- **The default base** is where the branch left `main` (or `master`, or `origin`'s), else the parent commit, else the empty tree for a first commit. **A shallow clone is reported as such,** instead of treating the whole repository as new.
- **Big diffs** get a 30,000-character budget with at least 2,500 per file, so one huge file can't hide the others. Lockfiles and binaries are only named.
- **Measured** on the invented branch: 15–18 s, one attempt, every quote verified. On a 5-file, 2-commit refactor of gguf-py (300 lines removed): 33 s, 11 of 11 quotes verified.
- **It found an old codeguide bug.** The name check's backtick pattern required 2+ characters, so `` `a` `` made it pair the wrong backticks, and phrases like "will now get" became "unknown names". That caused needless retries in `codebase_ask` too. Fixed, with a regression test.

---

## 12. How it was tested

The server is always tested as a **real subprocess over its real transports**, never by calling its functions:

| Group | What it proves |
|---|---|
| **Protocol** (8) | version negotiation for all four revisions plus unknown ones, with fields matching each revision; well-formed tool schemas; every error code; notifications and stray responses ignored; batches; duplicate in-flight IDs refused; stdout carries nothing but protocol |
| **Local tools** (11) | overview = the code (the invented repository's 10 dependencies exactly); search ranks the right file first; edits, renames and deletions picked up without a restart; repeated calls hit the cache (no rescans or rebuilds); `exclude`; path errors; `--allow` including symlink escapes; document pages, folders, truncation; mistakes reported before any model work |
| **Concurrency** (7) | 350 pipelined calls each answered with its own result; model calls never overlap and keep arrival order while local calls answer in under 1 s; progress notifications (increasing, before the result); cancelling a waiting and a running call; a flood refused beyond the queue limit; a failing tool; prompt exit |
| **HTTP** (5) | session lifecycle; Origin, token and path checks; SSE progress then result; batches and cancelling over HTTP; 16 clients × 15 calls at once |
| **Robustness** (9) | against a fake LLM server: a stuck request cut off by a cancel, a stall timeout, dropped connections and errors, an unknown model; hostile input; a broken tool file; the file, document and memory limits; tool state reset between calls; HTTP bad lengths and idle connections |
| **Interop** (2) | the **official MCP Python SDK** as client, over stdio and HTTP: its probe-then-handshake, validation of every structured result against the output schema, and a real model call with progress |
| **Deploy** (6) | health without a token; configuration from the environment; bad configuration fails at start; graceful drain; calls past the grace period get an error; `--check` |
| **Stage1** (15) | user keys (add / list / rotate / set / remove, hashes only, `600`, ten concurrent edits); 401 without or with a wrong key; sessions bound to their user; keys added / disabled while running; a broken users file keeps the last good one; per-user folders; rate limits; per-user queue limit and round-robin fairness; audit entries, request ids, JSON logs, audit rotation; `/metrics` format, admin-only; HTTPS with a stalled client, plain HTTP to the TLS port, untrusted certificate, exposure rules; background jobs (status, list, cancel, other users can't see them, `600` files); jobs surviving `kill -9`; two servers never running one job; a corrupt jobs database; an unwritable data folder; `explain_changes` refusing paths outside a user's folders and bad refs before any model work |
| **With the model** (9) | every model tool against the real model (including `explain_changes`, verified): verified answers and "not found"; a step-by-step explanation; a document question then a fast follow-up; a summary; a regex (and stdout still clean); SQL run on a database and from an inline schema; a commit message (nothing committed); docs with progress, after which search uses the new summaries |

Separately, **Claude Code itself** (on the local model, `claude-local -p --mcp-config`) connected to the server, saw the 12 tools, called `codebase_search` and answered correctly.

---

## 13. Limits

- **A no-model call can't be interrupted** (scans, OCR in `documents_read`): it runs to the end on a pool thread. The size limits keep those bounded; scanned PDFs are the slow case (OCR runs once, then it's cached on disk).
- **The stall timeout can't tell a stuck server from a very slow one.** A single model request that takes longer than `--stall-timeout` without progress (e.g. a huge document read on a slow machine) is stopped. 300 s is ~6× the longest single request measured here.
- **One model request at a time** is the hardware's limit, not the server's. A long `codebase_docs` (minutes on a large repository) delays model questions; the no-model tools keep answering.
- **Memory grows with what's cached.** Measured: ~33 MB with a small repository loaded, ~400 MB with llama.cpp's scan and index loaded. Python doesn't return freed memory to the system, so after the cache drops repositories the process stays around its peak (332 MB after cycling 12 repositories). Restart the server, or use `--allow` to keep it to the repositories you work on.
- **Pure Python search is CPU-bound,** so extra threads don't make one server faster (the GIL). ~380-440 searches per second over stdio is far beyond what an agent needs.
- **Capacity for users is the GPU's:** one model request at a time, ~10-40 s each, so roughly 100-300 model questions per hour in total, shared fairly. More users need more GPU slots or backends (stage 2), not a faster server.
- **Model answers are only as good as the model.** The server passes on the verdicts the tools compute: citations checked, tests run, SQL cross-checked. A regex can be "not verified" because the model's own test strings were wrong (seen in about 1 run in 4 on one task); the result lists the failing strings so you can judge.
- **Not implemented:**
  - MCP resources and prompts (the lists are empty);
  - sampling (the server never asks the client's model for anything);
  - the newer per-request protocol (`2026-07-28`); clients fall back to the handshake, as tested.
