# Security design of `llm-mcp`

`llm-mcp` lets AI clients run tools that read code, documents and databases on a machine. That is a privileged
position, so the server treats it the way network devices treat management access: every caller has a verified
identity, every call is authorized against an explicit policy, and every decision leaves a record that can't be
quietly edited.

The design borrows from **[gNSI](https://github.com/openconfig/gnsi)**, the OpenConfig gRPC Network Security
Interface that routers use for exactly these jobs. The ideas map closely; the code is mine and built only from the
public specifications.

| gNSI service | What it does on a router | What `llm-mcp` does |
|---|---|---|
| **certz** | installs and rotates TLS certificates; a bad bundle is refused and the old one keeps serving | **mutual TLS** with client certificates as identities, and **hot certificate rotation**: changed files are validated (key matches certificate, not expired, CA loads) before they replace the running context; a broken or half-written rotation is rejected and audited |
| **authz** | a gRPC authorization policy: which principals may call which RPCs | **tool authorization**: rules name principals (users, `group:NAME`, `*`) and tools (glob patterns) |
| **pathz** | OpenConfig path-based authorization: who may read or write which parts of the config tree | **path authorization**: rules can restrict the filesystem paths a call may touch, resolved through symlinks so a link can't escape a pattern |
| policy versions | each policy carries a version; a rotation is all or nothing | `policy.json` carries a `version`; a new one is validated completely before it replaces the running policy, and an invalid edit keeps the last good one (reported in `/health`, audited) |
| **acctz** | streams accounting records of every command and RPC | a **hash-chained audit log** (optionally HMAC-keyed), verifiable with `llm-mcp audit verify`, and copied to a **Redis stream** for central collection |
| **credentialz** | manages SSH credentials and keys | per-user API keys stored only as SHA-256 hashes, rotated with `llm-mcp users rotate`; every secret (Redis password, audit key, token) is read from a file, never from the command line or the environment |

## Identity: who is calling

- **Client certificates (mutual TLS).** Start with `--tls-cert`, `--tls-key` and `--tls-client-ca`. A user is bound
  to a certificate's Common Name with `llm-mcp users add NAME --cert-cn CN`. A certificate signed by another CA fails
  the handshake. A valid certificate that isn't mapped to an enabled user gets `401`, and so does a certificate
  presented together with an API key that belongs to someone else. `--tls-client-auth optional` also accepts API
  keys on their own, for clients that can't hold a certificate.
- **API keys.** One per person, stored as SHA-256 hashes in `users.json` (mode 600, replaced atomically under a
  lock). A running server picks up changes within 2 seconds, so revoking a key takes effect without a restart.
  Keys are compared in constant time.
- **Certificate rotation.** The certificate, key and CA files are checked every 5 seconds. New connections use the
  new certificate as soon as it validates; connections already open keep theirs. Rotations and rejected rotations
  are both audited, and `/health` shows the serial number, expiry and the last rotation error. Prometheus gets
  `llm_mcp_tls_cert_expiry_days`, so expiry can be alerted on.

## Authorization: what a caller may do

`policy.json` (`LLM_MCP_POLICY`) is checked on every tool call, before rate limits and before any work starts.

- **Deny by default.** With a policy present, a call that no rule allows is refused.
- **Deny rules win** over every allow rule, so "nobody reads `.ssh`, `.env` or private keys" holds whatever the
  allow rules say.
- **Paths.** An allow rule with `paths` covers a call only if *every* path the call touches matches (a call that
  touches no file, like `sql_build` from a schema, is covered). A deny rule with `paths` covers a call that touches
  *any* matching path. `file` arguments are resolved inside their repository, and every path is resolved through
  symlinks before matching.
- **Explainable.** `llm-mcp policy check --user alice --tool codebase_search --repo ~/code/app` prints the decision
  and the rule that made it; denials returned to clients and written to the audit log name the policy version and
  rule. `llm-mcp policy validate` checks a file before it goes live.
- The local stdio user (the person who started the server) is never restricted; the policy is for remote callers.

See [`deploy/policy.example.json`](deploy/policy.example.json).

## Accounting: what happened

Every call, failed login, denial, rate-limit refusal, policy change and certificate rotation is one JSON line in
`audit.log` (mode 600, rotated at 10 MB). Each line carries a sequence number, the hash of the previous line and its
own hash over its canonical JSON, so the log is a **hash chain**:

```text
$ llm-mcp audit verify
ok: 2,431 chained records (HMAC), seq 1–2431
$ llm-mcp audit verify                # after someone edited one line
BROKEN: audit.log:1187: record changed (hash mismatch, seq 1187) (after 1186 good records)
```

Edits, insertions and deletions are all detected, across rotated files and restarts. Without a key the hash is
SHA-256, which catches accidental or careless tampering. With `LLM_MCP_AUDIT_KEY_FILE` it is an HMAC, so someone who
can write the log but can't read the key cannot rebuild a valid chain. With `LLM_MCP_REDIS_URL`, records are also
copied to the Redis stream `llm-mcp:audit` from a background thread, so a slow or missing Redis never delays a call.

## Abuse limits

- Per-user rate limits (calls per minute, model calls per hour) and queue caps, with round-robin fairness between
  users.
- **Shared across instances through Redis:** both windows are checked and recorded in one atomic Lua script on
  sorted sets, so several instances behind a load balancer enforce one limit. If Redis is unreachable each instance
  falls back to its own windows and says so in its log.
- Size limits on messages, files scanned and documents per call; a stall timeout for model calls that stop making
  progress.

## The public demo and playground

`LLM_MCP_PUBLIC_DEMO=1` lets callers without a key in, each as their own non-admin user, `public-<hash of their
address>`. The address is the last `X-Forwarded-For` entry, the one the TLS proxy appends. Each of these users has
small limits (`LLM_MCP_PUBLIC_MODEL_PER_HOUR`, default 20; `LLM_MCP_PUBLIC_CALLS_PER_MINUTE`, default 20; two queued
calls). They are in the built-in policy group **`group:public`**, so the policy decides exactly what they may call. On
a network address the server **refuses to start in this mode without a policy file**. The hosted playground's policy
allows only `regex_build`, `sql_build`, `commit_message` (from a pasted diff) and `llm_status`, with no server paths.
Browsers are accepted only from the origins in `LLM_MCP_ALLOWED_ORIGINS` (or from the server's own page).

`LLM_MCP_PLAYGROUND=1` also serves [`playground/index.html`](playground/index.html) at `/`. The page is
same-origin with `/mcp`, has a strict Content-Security-Policy (no other origins, no framing), and builds every result
with `textContent`, so model output can't inject markup.

## Transport and deployment hardening

- Refuses plain HTTP on any non-loopback address unless TLS is configured (or a TLS proxy is declared); TLS 1.2 or
  newer; the handshake runs in the connection's own thread so a slow client can't stall others.
- Browser requests from foreign `Origin`s are refused (DNS-rebinding protection).
- The container runs as a non-root user with a **read-only filesystem**, **all Linux capabilities dropped**,
  `no-new-privileges`, a process limit, a memory limit, and the code it may read mounted read-only. CI scans the
  image for known vulnerabilities.
- The optional Redis service in [`deploy/compose.yaml`](deploy/compose.yaml) listens on loopback only, requires a
  password read from a file, keeps nothing on disk, runs read-only without capabilities, and has `CONFIG`,
  `FLUSHALL` and `DEBUG` disabled.

## Threat model, honestly

| Threat | Covered by |
|---|---|
| A stranger on the network calls the server | TLS, API keys or client certificates; no plain HTTP off loopback |
| A user reads files they shouldn't | per-user folders, the path policy, symlink resolution, deny rules for secrets |
| A stolen certificate from another CA | the handshake fails: only the configured CA is trusted |
| A user floods the model | per-user limits, shared across instances |
| Someone edits the audit log to hide a call | the hash chain; the HMAC key if they can't read it; the Redis copy elsewhere |
| A bad certificate or policy deployment | validated before use; the previous one keeps serving |

Not covered: someone with root on the host can do anything the server can (including reading the HMAC key), and
the tools themselves run with the server's own permissions. Model output is checked against sources but is still
model output.

## Checks

[`tests/test_security.py`](tests/test_security.py) exercises all of this against real servers: policies over real
HTTP sessions, hot reload and rejected edits; edits, deletions and forged hashes in the audit chain; mutual TLS with
real certificates from a throwaway CA (missing, untrusted, unmapped and mismatched certificates) and live
certificate rotation; and rate limits shared by two server instances through a real Redis.

## Reporting a vulnerability

Please email **khandelwalv971@gmail.com** rather than opening a public issue. I'll reply within a few days.
