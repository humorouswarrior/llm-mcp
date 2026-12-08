#!/usr/bin/env python3
"""Tests for llm-mcp's security layer: the authorization policy, the hash-chained audit log, mutual TLS with
certificate rotation, and rate limits shared through Redis.

  python3 tests/test_security.py               all (the Redis group needs Docker, or LLM_MCP_TEST_REDIS_URL)
  python3 tests/test_security.py Policy        one group: Policy, AuditChain, MutualTLS, SharedLimits

Servers run as real subprocesses over their real transports; certificates are made with the openssl command;
Redis is a real Redis (a throwaway container, or the one LLM_MCP_TEST_REDIS_URL points at, as in CI).
"""
import http.client, importlib.machinery, importlib.util, json, os, re, shutil, socket, ssl, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_mcp as T  # noqa: E402  (shared fixtures: a sample repository, free ports, HTTP helpers)

SERVER = T.SERVER
_loader = importlib.machinery.SourceFileLoader("llm_mcp_module", SERVER)
_spec = importlib.util.spec_from_loader("llm_mcp_module", _loader)
M = importlib.util.module_from_spec(_spec)
_loader.exec_module(M)  # the server's classes, for unit-level checks (Audit, Redis)


def run(*args, env, check=False):
    r = subprocess.run([sys.executable, SERVER, *args], env=env, capture_output=True, text=True, timeout=60)
    if check and r.returncode:
        raise AssertionError(r.stdout + r.stderr)
    return r


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=T.TMP, prefix="sec-")
        self.env = {**T.ENV, "LLM_MCP_USERS": os.path.join(self.dir, "users.json"), "LLM_MCP_DATA": os.path.join(self.dir, "data"),
                    "LLM_MCP_POLICY": os.path.join(self.dir, "policy.json")}

    def add_user(self, name, *opts):
        out = run("users", "add", name, *opts, env=self.env, check=True).stdout
        return re.search(r"(lmcp_\S+)", out).group(1)

    def server(self, *args, env=None, scheme="http"):
        port = T.free_port()
        p = subprocess.Popen([sys.executable, SERVER, "--http", str(port), *args], env={**self.env, **(env or {})},
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stderr.close()))
        for _ in range(200):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                if p.poll() is not None:
                    raise AssertionError(p.stderr.read().decode())
                time.sleep(0.05)
        return p, f"{scheme}://127.0.0.1:{port}"

    def call(self, base, key, sid, name, args, rid=1):
        code, ev, _ = T.http_call(base + "/mcp", {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                                                  "params": {"name": name, "arguments": args}}, sid, key)
        self.assertEqual(code, 200, ev)
        return ev[-1]["result"] if isinstance(ev, list) else ev["result"]

    def audit(self):
        with open(os.path.join(self.dir, "data", "audit.log")) as f:
            return [json.loads(l) for l in f]

    def write_policy(self, policy):
        path = self.env["LLM_MCP_POLICY"]
        with open(path + ".tmp", "w") as f:
            json.dump(policy, f)
        os.replace(path + ".tmp", path)


# ── authorization policy ──────────────────────────────────────────────────────
class Policy(Base):
    def policy(self, version="v1"):
        code = os.path.dirname(T.REPO)
        return {"version": version, "groups": {"devs": ["alice"], "admins": ["root"]}, "rules": [
            {"id": "admins-all", "effect": "allow", "principals": ["group:admins"], "tools": ["*"]},
            {"id": "devs-code", "effect": "allow", "principals": ["group:devs"], "tools": ["codebase_*"], "paths": [code + "/**"]},
            {"id": "everyone-status", "effect": "allow", "principals": ["*"], "tools": ["llm_status"]},
            {"id": "no-secrets", "effect": "deny", "principals": ["*"], "tools": ["*"], "paths": ["**/secrets/**", "**/.ssh/**"]}]}

    def check(self, *args):
        r = run("policy", "check", "--json", *args, env=self.env)
        return r.returncode, json.loads(r.stdout)

    def test_validate_reports_each_kind_of_mistake(self):
        good = os.path.join(self.dir, "good.json")
        with open(good, "w") as f:
            json.dump(self.policy(), f)
        r = run("policy", "validate", good, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("4 rules (1 deny)", r.stdout)
        bad = {"version is required": {"rules": self.policy()["rules"]},
               "unknown top-level field": {**self.policy(), "extra": 1},
               "unknown group": {"version": "x", "rules": [{"id": "a", "effect": "allow", "principals": ["group:nope"], "tools": ["*"]}]},
               "no tool matches": {"version": "x", "rules": [{"id": "a", "effect": "allow", "principals": ["*"], "tools": ["shell_*"]}]},
               "must be absolute": {"version": "x", "rules": [{"id": "a", "effect": "allow", "principals": ["*"], "tools": ["*"], "paths": ["code/**"]}]},
               "duplicate rule id": {"version": "x", "rules": [{"id": "a", "effect": "allow", "principals": ["*"], "tools": ["*"]}] * 2},
               "effect must be": {"version": "x", "rules": [{"id": "a", "effect": "maybe", "principals": ["*"], "tools": ["*"]}]}}
        for expect, policy in bad.items():
            with open(good, "w") as f:
                json.dump(policy, f)
            r = run("policy", "validate", good, env=self.env)
            self.assertEqual(r.returncode, 1, (expect, r.stdout))
            self.assertIn(expect, r.stdout, (expect, r.stdout))

    def test_decisions_name_the_rule_that_decides(self):
        self.write_policy(self.policy())
        os.makedirs(os.path.join(T.REPO, "secrets"), exist_ok=True)
        code, d = self.check("--user", "alice", "--tool", "codebase_search", "--repo", T.REPO)
        self.assertEqual((code, d["allowed"], d["rule"]), (0, True, "devs-code"))
        code, d = self.check("--user", "alice", "--tool", "codebase_overview", "--repo", os.path.join(T.REPO, "secrets"))
        self.assertEqual((d["allowed"], d["rule"]), (False, "no-secrets"), "a deny rule wins over a matching allow")
        code, d = self.check("--user", "alice", "--tool", "documents_read", "--path", T.REPO)
        self.assertEqual((code, d["allowed"], d["rule"]), (3, False, None))
        self.assertIn("deny by default", d["reason"])
        code, d = self.check("--user", "bob", "--tool", "codebase_search", "--repo", T.REPO)
        self.assertFalse(d["allowed"], "bob is in no group")
        self.assertTrue(self.check("--user", "bob", "--tool", "llm_status")[1]["allowed"])
        self.assertTrue(self.check("--user", "root", "--tool", "sql_build")[1]["allowed"])
        # a path-scoped allow restricts the paths a call may touch; a call touching none (sql from a schema) is covered
        self.write_policy({"version": "v1b", "rules": [
            {"id": "sql-data", "effect": "allow", "principals": ["*"], "tools": ["sql_build"], "paths": [T.TMP + "/data/**"]}]})
        time.sleep(0.05)
        self.assertTrue(self.check("--user", "eve", "--tool", "sql_build")[1]["allowed"])
        self.assertTrue(self.check("--user", "eve", "--tool", "sql_build", "--db", T.TMP + "/data/shop.db")[1]["allowed"])
        self.assertFalse(self.check("--user", "eve", "--tool", "sql_build", "--db", "/etc/shop.db")[1]["allowed"])
        # a file argument is resolved inside its repository; a symlink can't lead out of an allowed folder
        outside = tempfile.mkdtemp(dir=T.TMP, prefix="outside-")
        link = os.path.join(os.path.dirname(T.REPO), "sneaky-link")
        if not os.path.lexists(link):
            os.symlink(outside, link)
        self.assertFalse(self.check("--user", "alice", "--tool", "codebase_overview", "--repo", link)[1]["allowed"])
        d = self.check("--user", "alice", "--tool", "codebase_explain", "--repo", T.REPO, "--file", "../../etc/passwd")[1]
        self.assertFalse(d["allowed"])

    def test_server_enforces_audits_and_reloads_safely(self):
        key = self.add_user("alice")
        self.write_policy({"version": "v1", "rules": [
            {"id": "overview-only", "effect": "allow", "principals": ["alice"], "tools": ["codebase_overview"]}]})
        _, base = self.server()
        sid = T.http_session(base + "/mcp", key)
        self.assertFalse(self.call(base, key, sid, "codebase_overview", {"repo": T.REPO}).get("isError"))
        res = self.call(base, key, sid, "codebase_search", {"repo": T.REPO, "query": "ledger"}, rid=2)
        self.assertTrue(res["isError"])
        self.assertIn("denied by policy v1", res["content"][0]["text"])
        denied = [e for e in self.audit() if e.get("outcome") == "denied"]
        self.assertEqual((denied[0]["tool"], denied[0]["policy"]), ("codebase_search", "v1"))
        # a valid new version is picked up without a restart
        self.write_policy({"version": "v2", "rules": [
            {"id": "code", "effect": "allow", "principals": ["alice"], "tools": ["codebase_*"]}]})
        time.sleep(2.6)
        self.assertFalse(self.call(base, key, sid, "codebase_search", {"repo": T.REPO, "query": "ledger"}, rid=3).get("isError"))
        # an invalid edit is rejected: v2 keeps working, /health and the audit log say why
        with open(self.env["LLM_MCP_POLICY"], "w") as f:
            f.write('{"version": "v3", "rules": [{"id": "x", "effect": "allow"}]}')
        time.sleep(2.6)
        self.assertFalse(self.call(base, key, sid, "codebase_search", {"repo": T.REPO, "query": "ledger"}, rid=4).get("isError"))
        _, h = T.get_json(base + "/health")
        self.assertEqual(h["policy"]["version"], "v2")
        self.assertIn("principals", h["policy"]["error"])
        outcomes = [e["outcome"] for e in self.audit() if str(e.get("outcome", "")).startswith("policy")]
        self.assertEqual(outcomes, ["policy-loaded", "policy-loaded", "policy-rejected"])


# ── tamper-evident audit log ──────────────────────────────────────────────────
class AuditChain(Base):
    def log(self, n=20, key=None, max_bytes=10 * 2 ** 20):
        a = M.Audit(os.path.join(self.dir, "audit.log"), max_bytes=max_bytes, keep=5, key=key)
        for i in range(n):
            a.write(user="alice", tool="codebase_search", outcome="ok", n=i)
        return a

    def lines(self, path=None):
        with open(path or os.path.join(self.dir, "audit.log")) as f:
            return f.readlines()

    def rewrite(self, lines, path=None):
        with open(path or os.path.join(self.dir, "audit.log"), "w") as f:
            f.writelines(lines)

    def test_a_clean_log_verifies_across_restarts_and_rotation(self):
        a = self.log(30, max_bytes=2000)
        self.assertGreater(len(a.files()), 2, "the small limit rotated the log")
        b = M.Audit(a.path, max_bytes=2000, keep=5)  # a restart continues the chain from the newest record
        b.write(outcome="restart")
        r = b.verify()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["last_seq"], 31)

    def test_edits_insertions_and_deletions_are_found(self):
        a = self.log(10)
        good = self.lines()
        edited = good[:]
        edited[4] = edited[4].replace('"outcome":"ok"', '"outcome":"denied"')
        self.rewrite(edited)
        self.assertIn("audit.log:5", a.verify()["problem"])
        self.assertIn("record changed", a.verify()["problem"])
        self.rewrite(good[:3] + good[4:])
        self.assertIn("chain broken", a.verify()["problem"])
        self.rewrite(good[:6] + [good[2]] + good[6:])
        self.assertFalse(a.verify()["ok"])
        self.rewrite(good)
        self.assertTrue(a.verify()["ok"])

    def test_hmac_key_needed_to_verify_and_to_forge(self):
        a = self.log(5, key=b"k" * 32)
        self.assertTrue(a.verify()["ok"])
        self.assertFalse(M.Audit(a.path, key=b"wrong").verify()["ok"])
        # someone who can write the file but lacks the key can recompute plain SHA-256 hashes, not HMACs
        lines = self.lines()
        rec = json.loads(lines[2])
        rec["outcome"] = "forged"
        rec["hash"] = M.Audit.digest(rec)  # unkeyed: what an attacker without the key could compute
        lines[2] = json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n"
        self.rewrite(lines)
        self.assertIn("record changed", a.verify()["problem"])

    def test_command_line_verify(self):
        env = {**self.env, "LLM_MCP_AUDIT": os.path.join(self.dir, "audit.log")}
        self.log(4)
        r = run("audit", "verify", env=env)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("ok: 4 chained records", r.stdout)
        lines = self.lines()
        self.rewrite(lines[:1] + lines[2:])
        r = run("audit", "verify", env=env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("BROKEN", r.stdout)


# ── mutual TLS and certificate rotation ───────────────────────────────────────
def openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


class PKI:
    """A throwaway CA with server and client certificates (EC keys, SAN for 127.0.0.1)."""

    def __init__(self, d):
        self.d = d
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key",
                "-out", "ca.pem", "-days", "2", "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash", "-subj", "/CN=llm-mcp test CA", cwd=d)
        with open(os.path.join(d, "san.ext"), "w") as f:
            f.write("subjectAltName=IP:127.0.0.1,DNS:localhost\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                    "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n")
        with open(os.path.join(d, "client.ext"), "w") as f:  # strict X.509 checks (Python 3.13+) want the key identifiers
            f.write("extendedKeyUsage=clientAuth\nbasicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nsubjectKeyIdentifier=hash\n"
                    "authorityKeyIdentifier=keyid,issuer\n")
        self.serial = 1000

    def issue(self, name, cn, kind="client", ca="ca"):
        self.serial += 1
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", f"{name}.key",
                "-out", f"{name}.csr", "-subj", f"/CN={cn}", cwd=self.d)
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key", "-out", f"{name}.pem",
                "-days", "1", "-set_serial", str(self.serial), "-extfile", "san.ext" if kind == "server" else "client.ext",
                cwd=self.d)
        return os.path.join(self.d, f"{name}.pem"), os.path.join(self.d, f"{name}.key")

    def rogue_ca(self):
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "rogue.key",
                "-out", "rogue.pem", "-days", "2", "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash", "-subj", "/CN=rogue CA", cwd=self.d)


class MutualTLS(Base):
    @classmethod
    def setUpClass(cls):
        cls.pki = PKI(tempfile.mkdtemp(dir=T.TMP, prefix="pki-"))
        cls.server_cert = cls.pki.issue("server", "llm-mcp", "server")
        cls.alice_cert = cls.pki.issue("alice", "alice")
        cls.mallory_cert = cls.pki.issue("mallory", "mallory")
        cls.pki.rogue_ca()
        cls.forged_alice = cls.pki.issue("forged", "alice", ca="rogue")

    def tls_server(self, *extra):
        live = os.path.join(self.dir, "live")
        os.makedirs(live)
        shutil.copy(self.server_cert[0], os.path.join(live, "cert.pem"))
        shutil.copy(self.server_cert[1], os.path.join(live, "key.pem"))
        p, base = self.server("--host", "127.0.0.1", "--tls-cert", os.path.join(live, "cert.pem"), "--tls-key",
                              os.path.join(live, "key.pem"), "--tls-client-ca", os.path.join(self.pki.d, "ca.pem"), *extra,
                              scheme="https")
        return p, base, live

    def ctx(self, client=None):
        c = ssl.create_default_context(cafile=os.path.join(self.pki.d, "ca.pem"))
        if client:
            c.load_cert_chain(*client)
        return c

    def post(self, base, body, client=None, key=None, sid=None):
        host, port = base.split("//")[1].split(":")
        conn = http.client.HTTPSConnection(host, int(port), context=self.ctx(client), timeout=20)
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             **({"Authorization": f"Bearer {key}"} if key else {}), **({"Mcp-Session-Id": sid} if sid else {})}
        try:
            conn.request("POST", "/mcp", json.dumps(body), h)
            r = conn.getresponse()
            raw = r.read().decode()
        finally:
            conn.close()
        if "event-stream" in (r.getheader("Content-Type") or ""):
            raw = [json.loads(l[6:]) for l in raw.splitlines() if l.startswith("data: ")][-1]
            return r.status, raw, r.getheader("Mcp-Session-Id")
        return r.status, json.loads(raw) if raw else None, r.getheader("Mcp-Session-Id")

    INIT = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}

    def test_a_client_certificate_identifies_its_user(self):
        self.add_user("alice", "--cert-cn", "alice")
        _, base, _ = self.tls_server()
        code, _, sid = self.post(base, self.INIT, client=self.alice_cert)
        self.assertEqual(code, 200)
        code, body, _ = self.post(base, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": "codebase_overview", "arguments": {"repo": T.REPO}}},
                                  client=self.alice_cert, sid=sid)
        self.assertEqual(code, 200)
        self.assertFalse(body["result"].get("isError"))
        self.assertIn("alice", [e.get("user") for e in self.audit()])

    def test_missing_untrusted_unmapped_and_mismatched_certificates_are_refused(self):
        self.add_user("alice", "--cert-cn", "alice")
        bob = self.add_user("bob")
        _, base, _ = self.tls_server()
        for client in (None, self.forged_alice):  # no certificate, or one from a CA the server doesn't trust
            with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
                self.post(base, self.INIT, client=client, key=bob)
        code, body, _ = self.post(base, self.INIT, client=self.mallory_cert)
        self.assertEqual(code, 401)
        self.assertIn("not mapped", body["error"]["message"])
        code, body, _ = self.post(base, self.INIT, client=self.alice_cert, key=bob)
        self.assertEqual(code, 401)
        self.assertIn("different users", body["error"]["message"])
        reasons = [e.get("reason", "") for e in self.audit() if e.get("outcome") == "auth-failed"]
        self.assertTrue(any("not mapped" in r for r in reasons) and any("different users" in r for r in reasons))

    def test_optional_mode_also_accepts_keys_alone(self):
        bob = self.add_user("bob")
        _, base, _ = self.tls_server("--tls-client-auth", "optional")
        self.assertEqual(self.post(base, self.INIT, key=bob)[0], 200)

    def test_rotation_swaps_valid_certificates_and_rejects_broken_ones(self):
        bob = self.add_user("bob")
        _, base, live = self.tls_server("--tls-client-auth", "optional")
        status = lambda: json.loads(urllib_get(base + "/health", self.ctx()))["tls"]  # noqa: E731
        first = status()["serial"]
        new_cert, new_key = self.pki.issue("server2", "llm-mcp", "server")
        shutil.copy(new_key, os.path.join(live, "key.pem.tmp"))
        shutil.copy(new_cert, os.path.join(live, "cert.pem.tmp"))
        os.replace(os.path.join(live, "key.pem.tmp"), os.path.join(live, "key.pem"))
        os.replace(os.path.join(live, "cert.pem.tmp"), os.path.join(live, "cert.pem"))
        deadline = time.time() + 15
        while status()["serial"] == first and time.time() < deadline:
            time.sleep(0.5)
        second = status()["serial"]
        self.assertNotEqual(second, first, "a valid new certificate is picked up without a restart")
        self.assertEqual(peer_serial(base, self.ctx()), second, "new connections are served the new certificate")
        # a certificate whose key wasn't replaced with it: rejected, the previous one keeps serving
        third_cert, _ = self.pki.issue("server3", "llm-mcp", "server")
        shutil.copy(third_cert, os.path.join(live, "cert.pem"))
        deadline = time.time() + 15
        while not status()["rotation_error"] and time.time() < deadline:
            time.sleep(0.5)
        s = status()
        self.assertEqual(s["serial"], second)
        self.assertIn("SSLError", s["rotation_error"])
        self.assertEqual(self.post(base, self.INIT, key=bob)[0], 200, "still serving")
        outcomes = [e["outcome"] for e in self.audit() if str(e.get("outcome", "")).startswith("tls")]
        self.assertEqual(outcomes, ["tls-rotated", "tls-rotation-rejected"])


def urllib_get(url, ctx):
    host, rest = url.split("//")[1].split("/", 1)
    h, p = host.split(":")
    conn = http.client.HTTPSConnection(h, int(p), context=ctx, timeout=10)
    conn.request("GET", "/" + rest)
    body = conn.getresponse().read().decode()
    conn.close()
    return body


def peer_serial(base, ctx):
    host, port = base.split("//")[1].split(":")
    with socket.create_connection((host, int(port)), 10) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
        return s.getpeercert()["serialNumber"]


# ── rate limits shared through Redis ──────────────────────────────────────────
REDIS_PW = "s3cret-" + os.urandom(4).hex()


def start_redis():
    """(url, password, cleanup) for a real Redis: LLM_MCP_TEST_REDIS_URL, or a throwaway container."""
    if os.environ.get("LLM_MCP_TEST_REDIS_URL"):
        return os.environ["LLM_MCP_TEST_REDIS_URL"], os.environ.get("LLM_MCP_TEST_REDIS_PASSWORD"), lambda: None
    if not shutil.which("docker"):
        return None, None, lambda: None
    port = T.free_port()
    name = f"llm-mcp-test-redis-{port}"
    r = subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:6379", "redis:7-alpine",
                        "redis-server", "--requirepass", REDIS_PW, "--save", "", "--appendonly", "no"],
                       capture_output=True, text=True, timeout=180)
    if r.returncode:
        return None, None, lambda: None
    cleanup = lambda: subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)  # noqa: E731
    url = f"redis://127.0.0.1:{port}/0"
    for _ in range(100):
        try:
            if M.Redis(url, password=REDIS_PW).call("PING") == "PONG":
                return url, REDIS_PW, cleanup
        except (M.RedisError, OSError):
            time.sleep(0.2)
    cleanup()
    return None, None, lambda: None


class SharedLimits(Base):
    @classmethod
    def setUpClass(cls):
        cls.url, cls.pw, cls.cleanup = start_redis()
        if not cls.url:
            raise unittest.SkipTest("no Redis: Docker unavailable and LLM_MCP_TEST_REDIS_URL not set")

    @classmethod
    def tearDownClass(cls):
        cls.cleanup()

    def setUp(self):
        super().setUp()
        self.r = M.Redis(self.url, password=self.pw)
        self.r.call("FLUSHDB")
        pw_file = os.path.join(self.dir, "redis-password")
        with open(pw_file, "w") as f:
            f.write(self.pw or "")
        self.env.update({"LLM_MCP_REDIS_URL": self.url, **({"LLM_MCP_REDIS_PASSWORD_FILE": pw_file} if self.pw else {})})

    def test_resp_client(self):
        self.assertEqual(self.r.call("SET", "k", "v ü"), "OK")
        self.assertEqual(self.r.call("GET", "k"), "v ü")
        self.assertIsNone(self.r.call("GET", "missing"))
        self.assertEqual(self.r.call("RPUSH", "l", "a", "b"), 2)
        self.assertEqual(self.r.call("LRANGE", "l", 0, -1), ["a", "b"])
        with self.assertRaises(M.RedisError):
            self.r.call("NOSUCHCOMMAND")
        if self.pw:
            with self.assertRaises(M.RedisError):
                M.Redis(self.url, password="wrong").call("PING")

    def test_instances_share_one_limit_and_stream_the_audit_log(self):
        key = self.add_user("carol", "--calls-per-minute", "3")
        _, a = self.server()
        _, b = self.server()
        sa, sb = T.http_session(a + "/mcp", key), T.http_session(b + "/mcp", key)
        results = [self.call(a, key, sa, "llm_status", {}, 1), self.call(a, key, sa, "llm_status", {}, 2),
                   self.call(b, key, sb, "llm_status", {}, 3), self.call(b, key, sb, "llm_status", {}, 4)]
        self.assertEqual([bool(r.get("isError")) for r in results], [False, False, False, True])
        self.assertIn("rate limit for carol: 3 calls per minute", results[3]["content"][0]["text"])
        deadline = time.time() + 10
        while self.r.call("XLEN", "llm-mcp:audit") < 4 and time.time() < deadline:
            time.sleep(0.2)
        entries = self.r.call("XRANGE", "llm-mcp:audit", "-", "+")
        records = [json.loads(fields[1]) for _, fields in entries]
        self.assertIn("rate-limited", [r.get("outcome") for r in records])
        self.assertTrue(all("hash" in r for r in records), "stream records keep their chain hashes")

    def test_falls_back_to_local_limits_when_redis_is_down(self):
        key = self.add_user("dave", "--calls-per-minute", "2")
        _, base = self.server(env={"LLM_MCP_REDIS_URL": f"redis://127.0.0.1:{T.free_port()}/0"})
        sid = T.http_session(base + "/mcp", key)
        out = [bool(self.call(base, key, sid, "llm_status", {}, i).get("isError")) for i in range(3)]
        self.assertEqual(out, [False, False, True])



# ── commit messages from a pasted diff; public-demo mode ──────────────────────
DIFF = """diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -10,4 +10,5 @@ import math
 
-def area(r):
-    return 3.14 * r * r
+def area(r: float) -> float:
+    \"\"\"Area of a circle.\"\"\"
+    return math.pi * r * r
diff --git a/new.txt b/new.txt
new file mode 100644
--- /dev/null
+++ b/new.txt
@@ -0,0 +1,2 @@
+hello
+world
"""


class DiffRepo(unittest.TestCase):
    def test_a_pasted_diff_becomes_exactly_the_staged_change(self):
        root = M.repo_from_diff(DIFF)
        try:
            staged = subprocess.run(["git", "-C", root, "diff", "--cached", "--stat"], capture_output=True, text=True).stdout
            self.assertIn("calc.py", staged)
            self.assertIn("new.txt", staged)
            body = subprocess.run(["git", "-C", root, "diff", "--cached"], capture_output=True, text=True).stdout
            self.assertIn("+    return math.pi * r * r", body)
            self.assertIn("-    return 3.14 * r * r", body)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_bad_diffs_are_refused(self):
        with self.assertRaises(M.ToolError):
            M.repo_from_diff("just some text, no hunks")
        with self.assertRaises(M.ToolError):  # a path that would escape the throwaway repository
            M.repo_from_diff("--- a/../../evil.txt\n+++ b/../../evil.txt\n@@ -1 +1 @@\n-a\n+b\n")
        with self.assertRaises(M.ToolError):
            M.repo_from_diff("@@" + "x" * (M.MAX_DIFF + 1))


class PublicDemo(Base):
    def test_anonymous_visitors_are_separate_limited_users_and_origins_are_checked(self):
        _, base = self.server(env={"LLM_MCP_PUBLIC_DEMO": "1", "LLM_MCP_PUBLIC_CALLS_PER_MINUTE": "2",
                                   "LLM_MCP_ALLOWED_ORIGINS": "https://tools.example.org"})
        self.add_user("alice")  # keys exist, but the demo still lets keyless visitors in
        time.sleep(2.2)

        def call(ip, rid, origin=None):
            h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "X-Forwarded-For": ip,
                 **({"Origin": origin} if origin else {})}
            init = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
            import urllib.request, urllib.error
            req = urllib.request.Request(base + "/mcp", json.dumps(init).encode(), h)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    sid = r.headers["Mcp-Session-Id"]
            except urllib.error.HTTPError as e:
                return e.code, None
            body = {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": "llm_status", "arguments": {}}}
            req = urllib.request.Request(base + "/mcp", json.dumps(body).encode(), {**h, "Mcp-Session-Id": sid})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode()
                if "event-stream" in r.headers.get("Content-Type", ""):
                    msg = [json.loads(l[6:]) for l in raw.splitlines() if l.startswith("data: ")][-1]
                else:
                    msg = json.loads(raw)
                return r.status, msg["result"]

        code, res = call("198.51.100.1", 1)
        self.assertEqual(code, 200)
        you = res["structuredContent"]["you"]
        self.assertTrue(you["user"].startswith("public-"))
        self.assertFalse(you["admin"])
        self.assertTrue(call("198.51.100.1", 2)[1].get("isError") in (None, False))
        self.assertTrue(call("198.51.100.1", 3)[1]["isError"], "the third call in a minute is over this visitor's limit")
        self.assertFalse(call("198.51.100.2", 4)[1].get("isError"), "another visitor has their own limit")
        self.assertEqual(call("198.51.100.3", 5, origin="https://tools.example.org")[0], 200)
        self.assertEqual(call("198.51.100.3", 6, origin="https://evil.example.com")[0], 403)

    def test_public_demo_on_the_network_needs_a_policy(self):
        r = run("--http", str(T.free_port()), "--host", "0.0.0.0", "--allow-plain-http",
                env={**self.env, "LLM_MCP_PUBLIC_DEMO": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("group:public", r.stderr)
        # with a policy it starts (no user keys needed: visitors are the public group)
        self.write_policy({"version": "demo", "groups": {}, "rules": [
            {"id": "public", "effect": "allow", "principals": ["group:public"], "tools": ["llm_status"]}]})
        _, base = self.server("--host", "0.0.0.0", "--allow-plain-http", env={"LLM_MCP_PUBLIC_DEMO": "1"})
        self.assertEqual(T.http_call(base + "/mcp", {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})[0], 200)

    def test_policy_group_public_covers_only_anonymous_visitors(self):
        self.write_policy({"version": "demo", "groups": {},
                           "rules": [{"id": "public-tools", "effect": "allow", "principals": ["group:public"],
                                      "tools": ["llm_status", "regex_build"], "paths": [self.dir + "/**"]},
                                     {"id": "alice", "effect": "allow", "principals": ["alice"], "tools": ["*"]}]})
        key = self.add_user("alice")
        _, base = self.server(env={"LLM_MCP_PUBLIC_DEMO": "1"})
        time.sleep(1)
        anon = {"X-Forwarded-For": "198.51.100.9"}
        code, _, h = T.http_call(base + "/mcp", {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}, None, None, headers=anon)
        self.assertEqual(code, 200)
        sid = h["Mcp-Session-Id"]

        def anon_call(name, args, rid):
            code, ev, _ = T.http_call(base + "/mcp", {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                                                      "params": {"name": name, "arguments": args}}, sid, None, headers=anon)
            return (ev[-1] if isinstance(ev, list) else ev)["result"]
        self.assertFalse(anon_call("llm_status", {}, 1).get("isError"))
        res = anon_call("codebase_overview", {"repo": T.REPO}, 2)
        self.assertTrue(res["isError"])
        self.assertIn("deny by default", json.dumps(res))
        res = anon_call("regex_build", {"description": "x", "db": "/etc/passwd"}, 3)  # a path outside the rule's paths
        self.assertTrue(res["isError"])
        ksid = T.http_session(base + "/mcp", key)
        self.assertFalse(self.call(base, key, ksid, "codebase_overview", {"repo": T.REPO}).get("isError"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
