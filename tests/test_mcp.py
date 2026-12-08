#!/usr/bin/env python3
"""Tests for llm-mcp, the MCP server for this setup's tools.

  python3 tests/test_mcp.py                all (model tests need `llm start`)
  python3 tests/test_mcp.py Protocol       one group: Protocol, LocalTools, Concurrency, HTTP, Interop, WithModel

The server is always run as a real subprocess and spoken to over its real transports (stdio, Streamable HTTP).
`Interop` drives it with the official MCP Python SDK when a Python with `mcp` installed is found
(MCP_SDK_PYTHON, or the scratch virtualenv used during development).
"""
import glob, hashlib, json, os, queue, re, select, shutil, signal, socket, ssl, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "llm-mcp")
PROJECTS = os.path.dirname(ROOT)
sys.path.insert(0, os.path.join(PROJECTS, "codebase-guide", "tests"))
import fixtures as code_fixtures  # noqa: E402
sys.path.insert(0, os.path.join(PROJECTS, "doc-chat", "tests"))
import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location("doc_fixtures", os.path.join(PROJECTS, "doc-chat", "tests", "fixtures.py"))
doc_fixtures = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(doc_fixtures)

TMP = tempfile.mkdtemp(prefix="llm-mcp-test-")
ENV = {**os.environ, "LLM_MCP_TEST": "1", "LLM_MCP_DATA": os.path.join(TMP, "data"), "LLM_MCP_USERS": os.path.join(TMP, "no-users.json"),
       "CODEGUIDE_CACHE": os.path.join(TMP, "cg-cache"), "DOCCHAT_CACHE": os.path.join(TMP, "dc-cache")}
REPO = code_fixtures.build_repo(os.path.join(TMP, "repos"))
SDK_PYTHON = os.environ.get("MCP_SDK_PYTHON") or next(iter(glob.glob(
    "/tmp/claude-*/*/*/scratchpad/mcpvenv/bin/python")), None)


def llm_up():
    try:
        urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=3)
        return True
    except OSError:
        return False


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stdio:
    """llm-mcp as a subprocess; responses are matched to requests by id, notifications collected."""

    def __init__(self, *args, init=True, version="2025-06-18"):
        self.p = subprocess.Popen([sys.executable, SERVER, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=ENV, bufsize=0)
        self.responses, self.notes, self.bad_lines, self.next_id = {}, [], [], 0
        self.null_errors = []  # errors with "id": null (unparseable / invalid requests): they can't be keyed
        self.cond = threading.Condition()
        self.order = []  # (time, kind, id) of every message received
        threading.Thread(target=self._read, daemon=True).start()
        self.stderr = []
        threading.Thread(target=lambda: [self.stderr.append(l.decode(errors="replace")) for l in self.p.stderr], daemon=True).start()
        if init:
            self.init = self.request("initialize", {"protocolVersion": version, "capabilities": {},
                                                    "clientInfo": {"name": "test", "version": "1"}})
            self.notify("notifications/initialized")

    def _read(self):
        for line in self.p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                self.bad_lines.append(line)
                continue
            with self.cond:
                if msg.get("id") is None and "error" in msg:
                    self.null_errors.append(msg["error"])
                if "id" in msg and "method" not in msg:
                    key = msg["id"]
                    try:
                        hash(key)
                    except TypeError:
                        key = json.dumps(key)  # a malformed id echoed back must not kill the reader
                    self.responses[key] = msg
                    self.order.append((time.time(), "response", msg["id"]))
                else:
                    self.notes.append(msg)
                    self.order.append((time.time(), "note", (msg.get("params") or {}).get("progressToken")))
                self.cond.notify_all()

    def send(self, obj):
        self.p.stdin.write(obj if isinstance(obj, bytes) else json.dumps(obj).encode())
        self.p.stdin.write(b"\n")
        self.p.stdin.flush()

    def start(self, method, params=None, req_id=None):
        if req_id is None:
            self.next_id += 1
            req_id = self.next_id
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, **({"params": params} if params is not None else {})})
        return req_id

    def wait(self, req_id, timeout=600):
        with self.cond:
            if not self.cond.wait_for(lambda: req_id in self.responses, timeout):
                raise AssertionError(f"no response to {req_id} within {timeout} s; stderr: {''.join(self.stderr[-5:])}")
            return self.responses[req_id]

    def request(self, method, params=None, timeout=600):
        return self.wait(self.start(method, params), timeout)

    def notify(self, method, params=None):
        self.send({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})

    def call(self, name, args=None, token=None, timeout=600):
        return self.wait(self.start_call(name, args, token), timeout)

    def start_call(self, name, args=None, token=None):
        params = {"name": name, "arguments": args or {}}
        if token is not None:
            params["_meta"] = {"progressToken": token}
        return self.start("tools/call", params)

    def close(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        for f in (self.p.stdout, self.p.stderr):
            try:
                f.close()
            except OSError:
                pass


def result(resp):
    assert "result" in resp, resp
    return resp["result"]


def text(resp):
    return result(resp)["content"][0]["text"]


def structured(resp):
    r = result(resp)
    assert not r["isError"], r["content"][0]["text"]
    return r["structuredContent"]


class Protocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = Stdio()

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_initialize_negotiates_the_version(self):
        for want, got in [("2025-11-25", "2025-11-25"), ("2025-06-18", "2025-06-18"), ("2025-03-26", "2025-03-26"),
                          ("2024-11-05", "2024-11-05"), ("1999-01-01", "2025-11-25"), ("2026-07-28", "2025-11-25")]:
            s = Stdio(version=want)
            try:
                r = result(s.init)
                self.assertEqual(r["protocolVersion"], got, want)
                self.assertEqual(r["serverInfo"]["name"], "llm-mcp")
                self.assertIn("tools", r["capabilities"])
                tools = result(s.request("tools/list"))["tools"]
                if got >= "2025-06-18":
                    self.assertTrue(all("outputSchema" in t and "title" in t for t in tools))
                else:  # older clients get only the fields their revision defines
                    self.assertFalse(any("outputSchema" in t or "title" in t for t in tools))
                self.assertEqual(all("annotations" in t for t in tools), got >= "2025-03-26")
                if got < "2025-06-18":
                    r = result(s.call("codebase_overview", {"repo": REPO}))
                    self.assertNotIn("structuredContent", r)
                    self.assertIn("modules", r["content"][0]["text"].lower())
            finally:
                s.close()

    def test_tools_are_well_formed(self):
        tools = result(self.s.request("tools/list"))["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(len(tools), 12)
        for t in tools:
            self.assertRegex(t["name"], r"^[a-z][a-z0-9_]{2,63}$")
            self.assertGreater(len(t["description"]), 40, t["name"])
            sch = t["inputSchema"]
            self.assertEqual((sch["type"], sch["additionalProperties"]), ("object", False))
            self.assertTrue(set(sch["required"]) <= set(sch["properties"]), t["name"])
            for p, ps in sch["properties"].items():
                self.assertIn("type", ps, f"{t['name']}.{p}")
            self.assertEqual(t["outputSchema"]["type"], "object")
            self.assertIn("readOnlyHint", t["annotations"])
        self.assertFalse(next(t for t in tools if t["name"] == "codebase_docs")["annotations"]["readOnlyHint"])

    def test_protocol_errors(self):
        s = self.s
        s.send(b"{not json")
        time.sleep(0.3)
        parse = next(r for r in s.responses.values() if r.get("error", {}).get("code") == -32700)
        self.assertIsNone(parse["id"])
        rid = s.next_id = s.next_id + 1
        s.send({"id": rid, "method": "ping"})  # no "jsonrpc"
        self.assertEqual(s.wait(rid)["error"]["code"], -32600)
        self.assertEqual(s.request("no/such/method")["error"]["code"], -32601)
        self.assertEqual(s.request("server/discover", {})["error"]["code"], -32601)  # modern clients fall back to initialize
        self.assertEqual(result(s.request("ping")), {})
        err = s.call("no_such_tool")["error"]
        self.assertEqual(err["code"], -32602)
        self.assertIn("codebase_search", err["data"]["tools"])
        for m in ("resources/list", "prompts/list"):
            self.assertEqual(list(result(s.request(m)).values()), [[]])

    def test_notifications_and_stray_responses_get_no_reply(self):
        before = len(self.s.responses)
        self.s.notify("notifications/initialized")
        self.s.notify("notifications/whatever", {"x": 1})
        self.s.send({"jsonrpc": "2.0", "id": 999999, "result": {}})  # a response to nothing
        time.sleep(0.4)
        self.assertEqual(len(self.s.responses), before)

    def test_batches_are_answered(self):
        a, b = self.s.next_id + 1, self.s.next_id + 2
        self.s.next_id += 2
        self.s.send([{"jsonrpc": "2.0", "id": a, "method": "ping"}, {"jsonrpc": "2.0", "id": b, "method": "tools/list"}])
        self.assertEqual(result(self.s.wait(a)), {})
        self.assertIn("tools", result(self.s.wait(b)))

    def test_argument_validation_errors_are_readable(self):
        cases = [({}, "missing required argument `repo`"),
                 ({"repo": REPO, "query": 5}, "`query` must be a string"),
                 ({"repo": REPO, "query": "x", "colour": "red"}, "unknown argument(s): colour"),
                 ({"repo": REPO, "query": "x" * 501}, "longer than 500"),
                 ({"repo": REPO, "query": "x", "limit": 0}, "between 1 and 50"),
                 ({"repo": REPO, "query": "x", "limit": True}, "`limit` must be an integer"),
                 ({"repo": REPO, "query": "x", "exclude": "web/*"}, "`exclude` must be an array"),
                 ({"repo": REPO, "query": ""}, "`query` is empty")]
        for args, want in cases:
            r = result(self.s.call("codebase_search", args))
            self.assertTrue(r["isError"], args)
            self.assertIn(want, r["content"][0]["text"], args)
        r = result(self.s.call("sql_build", {"question": "x", "dialect": "oracle"}))
        self.assertIn("must be one of sqlite, postgres, mysql", r["content"][0]["text"])

    def test_duplicate_in_flight_id_is_refused(self):
        rid = 424242
        self.s.start("tools/call", {"name": "debug_sleep", "arguments": {"seconds": 0.5}}, req_id=rid)
        time.sleep(0.05)
        self.s.responses.pop(rid, None)
        self.s.start("tools/call", {"name": "llm_status", "arguments": {}}, req_id=rid)
        time.sleep(0.2)
        first = self.s.responses.get(rid)
        self.assertEqual(first["error"]["code"], -32600)
        self.s.responses.pop(rid)
        self.assertEqual(result(self.s.wait(rid))["structuredContent"]["slept"] > 0, True)

    def test_stdout_carries_only_protocol_messages(self):
        self.s.request("ping")
        self.assertEqual(self.s.bad_lines, [])


class LocalTools(unittest.TestCase):
    """The tools that need no model, on the invented repository and generated documents."""

    @classmethod
    def setUpClass(cls):
        cls.s = Stdio()
        cls.docs = os.path.join(TMP, "docs")
        os.makedirs(cls.docs, exist_ok=True)
        cls.pdf = doc_fixtures.build_handbook(cls.docs)

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_overview_comes_from_the_code(self):
        o = structured(self.s.call("codebase_overview", {"repo": REPO}))
        self.assertEqual(o["files"], len(code_fixtures.FILES))
        self.assertEqual({(e["from"], e["to"]) for e in o["module_edges"]}, code_fixtures.EXPECTED_EDGES)
        self.assertIn("ledger/server.py", [e["path"] for e in o["entry_points"]])
        self.assertIn("make run", [c["command"] for c in o["commands"]])
        self.assertTrue(o["mermaid"].startswith("flowchart"))
        t = text(self.s.call("codebase_overview", {"repo": REPO}))
        self.assertIn("```mermaid", t)
        self.assertIn("ledger/billing", t)

    def test_search_finds_the_right_code(self):
        o = structured(self.s.call("codebase_search", {"repo": REPO, "query": "MAX_SYNC_RETRIES", "limit": 3}))
        top = o["results"][0]
        self.assertEqual(top["file"], "ledger/sync/worker.py")
        self.assertTrue(any("MAX_SYNC_RETRIES = 7" in l for l in top["lines"]))
        self.assertLessEqual(len(o["results"]), 3)
        o = structured(self.s.call("codebase_search", {"repo": REPO, "query": "password hashing scrypt"}))
        self.assertEqual(o["results"][0]["file"], "ledger/auth/passwords.py")
        o = structured(self.s.call("codebase_search", {"repo": REPO, "query": "zzqxqzz"}))
        self.assertEqual(o["results"], [])
        self.assertIn("No code matches", text(self.s.call("codebase_search", {"repo": REPO, "query": "zzqxqzz"})))
        self.assertTrue(result(self.s.call("codebase_search", {"repo": REPO, "query": "   "}))["isError"])

    def test_changes_are_picked_up_without_a_restart(self):
        repo = code_fixtures.build_repo(tempfile.mkdtemp(dir=TMP), git=False)
        self.assertEqual(structured(self.s.call("codebase_search", {"repo": repo, "query": "frobnicate_widgets"}))["results"], [])
        path = os.path.join(repo, "ledger", "widgets.py")
        with open(path, "w") as f:
            f.write("def frobnicate_widgets(n):\n    return n * 2\n")
        time.sleep(1.1)  # past the re-check window
        hits = structured(self.s.call("codebase_search", {"repo": repo, "query": "frobnicate_widgets"}))["results"]
        self.assertEqual(hits[0]["file"], "ledger/widgets.py")
        with open(path, "w") as f:
            f.write("def renamed_entirely(n):\n    return n * 3\n")
        os.utime(path, (time.time() + 5, time.time() + 5))
        time.sleep(1.1)
        hits = structured(self.s.call("codebase_search", {"repo": repo, "query": "frobnicate_widgets"}))["results"]
        self.assertFalse(any("frobnicate" in l for h in hits for l in h["lines"]))  # the edited code is what's indexed
        self.assertTrue(any("renamed_entirely" in l for h in hits for l in h["lines"]))  # (the file name still matches)
        os.remove(path)
        time.sleep(1.1)
        self.assertEqual(structured(self.s.call("codebase_overview", {"repo": repo}))["files"], len(code_fixtures.FILES))

    def test_repeated_calls_hit_the_cache(self):
        self.s.call("codebase_search", {"repo": REPO, "query": "settle_up"})
        before = structured(self.s.call("llm_status"))["server_stats"]["cache"]
        for q in ("settle_up", "round_half_even", "SESSION_TTL", "backup vault", "list_entries"):
            self.s.call("codebase_search", {"repo": REPO, "query": q})
        after = structured(self.s.call("llm_status"))["server_stats"]["cache"]
        self.assertEqual(after.get("repo_scan"), before.get("repo_scan"))  # no rescans
        self.assertEqual(after.get("index_build"), before.get("index_build"))  # no index rebuilds
        self.assertGreaterEqual(after.get("index_hit", 0) - before.get("index_hit", 0), 5)

    def test_exclude_patterns(self):
        o = structured(self.s.call("codebase_overview", {"repo": REPO, "exclude": ["web/*", "docs/*"]}))
        self.assertEqual(o["files"], len(code_fixtures.FILES) - 5)
        self.assertNotIn("web", [m["name"] for m in o["modules"]])

    def test_path_errors(self):
        for args, want in [({"repo": "/no/such/repo"}, "not found: /no/such/repo"),
                           ({"repo": os.path.join(REPO, "README.md")}, "not a folder"),
                           ({"repo": tempfile.mkdtemp(dir=TMP)}, "no source files found")]:
            r = result(self.s.call("codebase_overview", args))
            self.assertTrue(r["isError"])
            self.assertIn(want, r["content"][0]["text"])

    def test_allow_list_restricts_paths(self):
        s = Stdio("--allow", os.path.dirname(REPO))
        try:
            self.assertFalse(result(s.call("codebase_overview", {"repo": REPO}))["isError"])
            r = result(s.call("documents_read", {"paths": ["/etc/hostname"]}))
            self.assertTrue(r["isError"])
            self.assertIn("outside the folders this server may read", r["content"][0]["text"])
            link = os.path.join(os.path.dirname(REPO), "escape")
            os.symlink("/etc", link)
            r = result(s.call("documents_read", {"paths": [os.path.join(link, "hostname")]}))
            self.assertTrue(r["isError"])  # symlinks are resolved before the check
        finally:
            s.close()

    def test_documents_read(self):
        o = structured(self.s.call("documents_read", {"paths": [self.pdf], "pages": "3"}))
        self.assertEqual(o["documents"], [{"name": "handbook.pdf", "pages": 10}])
        self.assertEqual([p["page"] for p in o["pages"]], [3])
        self.assertIn("27 days of paid annual leave", " ".join(o["pages"][0]["text"].split()))
        o = structured(self.s.call("documents_read", {"paths": [self.pdf], "max_chars": 1500}))
        self.assertTrue(o["truncated"])
        self.assertIsNotNone(o["next_page"])
        note = os.path.join(self.docs, "notes.md")
        with open(note, "w") as f:
            f.write("# Notes\n\nThe launch code word is TANGERINE.\n")
        o = structured(self.s.call("documents_read", {"paths": [self.docs], "pages": "notes.md 1"}))
        self.assertIn("TANGERINE", o["pages"][0]["text"])
        self.assertEqual(len(o["documents"]), 2)
        for args, want in [({"paths": [self.pdf], "pages": "99"}, "page"), ({"paths": [SERVER]}, "unsupported format"),
                           ({"paths": ["/no/file.pdf"]}, "not found")]:
            r = result(self.s.call("documents_read", args))
            self.assertTrue(r["isError"], args)
            self.assertIn(want, r["content"][0]["text"].lower(), args)

    def test_checks_before_the_model(self):
        """Mistakes the caller can fix are reported at once, before any model work."""
        cases = [("commit_message", {"repo": tempfile.mkdtemp(dir=TMP)}, "not inside a git repository"),
                 ("commit_message", {"repo": REPO}, "nothing is staged"),
                 ("sql_build", {"question": "count rows"}, "give exactly one of `db`"),
                 ("sql_build", {"question": "count rows", "db": "/no/x.db"}, "not found"),
                 ("codebase_explain", {"repo": REPO, "file": "ledger/billing/splits.py", "symbol": "nope"}, "found: split_evenly"),
                 ("codebase_explain", {"repo": REPO, "file": "nope.py"}, "not a source file")]
        for name, args, want in cases:
            t0 = time.time()
            r = result(self.s.call(name, args))
            self.assertTrue(r["isError"], (name, args))
            self.assertIn(want, r["content"][0]["text"], (name, args))
            self.assertLess(time.time() - t0, 5)

    def test_status_reports_stats(self):
        self.s.call("codebase_search", {"repo": REPO, "query": "x y"})
        o = structured(self.s.call("llm_status"))
        self.assertIn("codebase_search", o["server_stats"]["tools"])
        self.assertIn(REPO, o["cached"]["repositories"])
        self.assertIsInstance(o["llm_server"], bool)


class Concurrency(unittest.TestCase):
    """Local tools in parallel, model tools one at a time in order; cancelling; refusing floods."""

    def test_hundreds_of_pipelined_local_calls(self):
        s = Stdio()
        try:
            s.call("codebase_search", {"repo": REPO, "query": "warm"})  # build the index once
            qs = ["settle_up", "MAX_SYNC_RETRIES", "scrypt", "round_half_even", "X-Lumen-Session"]
            t0 = time.time()
            ids = [(s.start_call("codebase_search", {"repo": REPO, "query": qs[i % 5], "limit": 2}), qs[i % 5]) for i in range(300)]
            ids += [(s.start_call("codebase_overview", {"repo": REPO}), None) for _ in range(50)]
            for rid, q in ids:
                r = s.wait(rid, 60)
                self.assertFalse(r["result"]["isError"])
                if q:
                    self.assertEqual(r["result"]["structuredContent"]["query"], q)  # each answer belongs to its request
            took = time.time() - t0
            self.assertLess(took, 20, f"350 calls took {took:.1f} s")
            self.assertEqual(s.bad_lines, [])
        finally:
            s.close()

    def test_model_calls_run_one_at_a_time_in_order_and_dont_block_local_calls(self):
        s = Stdio()
        try:
            ids = [s.start_call("debug_sleep", {"seconds": 0.4}) for _ in range(3)]
            time.sleep(0.1)
            t0 = time.time()
            self.assertFalse(result(s.call("codebase_overview", {"repo": REPO}))["isError"])
            self.assertLess(time.time() - t0, 1.0)  # not stuck behind 1.2 s of model work
            starts = [structured(s.wait(i))["started"] for i in ids]
            self.assertEqual(starts, sorted(starts))  # arrival order
            for a, b in zip(starts, starts[1:]):
                self.assertGreaterEqual(b - a, 0.39)  # never overlapping
            done = [t for t, k, i in s.order if k == "response" and i in ids]
            self.assertEqual(done, sorted(done))
        finally:
            s.close()

    def test_progress_notifications(self):
        s = Stdio()
        try:
            rid = s.start_call("debug_sleep", {"seconds": 0.5}, token="tok-1")
            s.wait(rid)
            notes = [n for n in s.notes if n.get("method") == "notifications/progress"]
            self.assertGreater(len(notes), 3)
            self.assertTrue(all(n["params"]["progressToken"] == "tok-1" for n in notes))
            values = [n["params"]["progress"] for n in notes]
            self.assertEqual(values, sorted(set(values)))  # strictly increasing
            last_note = max(t for t, k, tok in s.order if k == "note")
            reply = next(t for t, k, i in s.order if k == "response" and i == rid)
            self.assertLess(last_note, reply)
            s.notes.clear()
            s.call("debug_sleep", {"seconds": 0.2})  # no token, no progress
            self.assertEqual(s.notes, [])
            a = s.start_call("debug_sleep", {"seconds": 0.3}, token=7)  # a waiting call is told so
            b = s.start_call("debug_sleep", {"seconds": 0.1}, token=8)
            s.wait(a), s.wait(b)
            self.assertIn("waiting for 1 earlier", next(n for n in s.notes if n["params"]["progressToken"] == 8)["params"]["message"])
        finally:
            s.close()

    def test_cancelling_a_queued_and_a_running_call(self):
        s = Stdio()
        try:
            running = s.start_call("debug_sleep", {"seconds": 3}, token="r")
            queued = s.start_call("debug_sleep", {"seconds": 3})
            time.sleep(0.3)
            s.notify("notifications/cancelled", {"requestId": queued, "reason": "test"})
            s.notify("notifications/cancelled", {"requestId": running})
            t0 = time.time()
            after = s.call("debug_sleep", {"seconds": 0.1})
            self.assertLess(time.time() - t0, 1.5)  # neither sleep ran to the end
            self.assertFalse(result(after)["isError"])
            time.sleep(0.2)
            self.assertNotIn(running, s.responses)  # cancelled requests get no response (spec)
            self.assertNotIn(queued, s.responses)
            stats = structured(s.call("llm_status"))["server_stats"]["tools"]["debug_sleep"]
            self.assertEqual(stats["calls"], 2)  # the running one (cancelled) + the last one; the queued never started
        finally:
            s.close()

    def test_a_flood_of_model_calls_is_refused_not_buffered(self):
        s = Stdio("--max-queue", "3")
        try:
            first = s.start_call("debug_sleep", {"seconds": 0.6})
            time.sleep(0.2)  # running: it no longer counts as waiting
            ids = [s.start_call("debug_sleep", {"seconds": 0.1}) for _ in range(5)]
            refused = [i for i in ids if result(s.wait(i, 10))["isError"]]
            self.assertEqual(refused, ids[3:])  # 3 may wait; the 4th and 5th are refused at once
            self.assertIn("busy: 3 model requests are already waiting", text(s.wait(ids[4])))
            for i in [first] + ids[:3]:
                self.assertFalse(result(s.wait(i))["isError"])
            self.assertFalse(result(s.call("debug_sleep", {"seconds": 0.01}))["isError"])  # room again
        finally:
            s.close()

    def test_a_failing_tool_does_not_take_the_server_down(self):
        s = Stdio()
        try:
            r = result(s.call("debug_sleep", {"seconds": 0.01, "fail": True}))
            self.assertTrue(r["isError"])
            self.assertIn("asked to fail", r["content"][0]["text"])
            self.assertFalse(result(s.call("debug_sleep", {"seconds": 0.01}))["isError"])
        finally:
            s.close()

    def test_exits_promptly_when_the_client_goes_away(self):
        s = Stdio()
        s.start_call("debug_sleep", {"seconds": 30})
        time.sleep(0.2)
        t0 = time.time()
        s.p.stdin.close()
        s.p.wait(timeout=5)
        self.assertLess(time.time() - t0, 2)
        s.close()


class HTTP(unittest.TestCase):
    """Streamable HTTP: sessions, origin and token checks, JSON and SSE responses, many clients at once."""

    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.token = "s3cret"
        cls.p = subprocess.Popen([sys.executable, SERVER, "--http", str(cls.port), "--token", cls.token], env=ENV,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.url = f"http://127.0.0.1:{cls.port}/mcp"
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.p.terminate()
        cls.p.wait(10)

    def post(self, body, sid=None, headers=None, method="POST", raw=None):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "Authorization": f"Bearer {self.token}", **({"Mcp-Session-Id": sid} if sid else {}), **(headers or {})}
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                ctype, out = r.headers.get("Content-Type", ""), r.read()
                if "event-stream" in ctype:
                    events = [json.loads(l[6:]) for l in out.decode().splitlines() if l.startswith("data: ")]
                    return r.status, events, r.headers
                return r.status, json.loads(out) if out else None, r.headers
        except urllib.error.HTTPError as e:
            with e:
                body = e.read()
                return e.code, json.loads(body) if body else None, e.headers

    def session(self):
        code, body, h = self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        self.assertEqual(code, 200)
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        sid = h["Mcp-Session-Id"]
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)[0], 202)
        return sid

    def test_session_lifecycle(self):
        sid = self.session()
        code, body, _ = self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(body["result"]["tools"]), 12)
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 3, "method": "ping"})[0], 400)  # no session header
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 3, "method": "ping"}, "nope")[0], 404)
        self.assertEqual(self.post(None, sid, method="DELETE")[0], 200)
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 4, "method": "ping"}, sid)[0], 404)  # ended
        self.assertEqual(self.post(None, sid, method="GET")[0], 405)

    def test_security_checks(self):
        body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(body, headers={"Origin": "https://evil.example"})[0], 403)  # DNS rebinding
        self.assertEqual(self.post(body, headers={"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.post(body, headers={"Authorization": ""})[0], 401)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/other", data=b"{}", headers={"Authorization": f"Bearer {self.token}"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 404)
        cm.exception.close()
        self.assertEqual(self.post(None, raw=b"{bad")[0], 400)
        sid = self.session()
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 9, "method": "ping"}, sid, headers={"Origin": "http://localhost:3000"})[0], 200)

    def test_tool_call_streams_progress_then_the_result(self):
        sid = self.session()
        code, events, h = self.post({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "debug_sleep", "arguments": {"seconds": 0.4}, "_meta": {"progressToken": "p"}}}, sid)
        self.assertEqual(code, 200)
        self.assertIn("text/event-stream", h["Content-Type"])
        self.assertGreater(len(events), 2)
        self.assertTrue(all(e.get("method") == "notifications/progress" for e in events[:-1]))
        self.assertEqual(events[-1]["id"], 5)
        self.assertGreater(events[-1]["result"]["structuredContent"]["slept"], 0.35)
        code, events, _ = self.post({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
            "name": "codebase_search", "arguments": {"repo": REPO, "query": "scrypt"}}}, sid)
        self.assertEqual(events[-1]["result"]["structuredContent"]["results"][0]["file"], "ledger/auth/passwords.py")

    def test_batch_and_cancel_over_http(self):
        sid = self.session()
        code, body, _ = self.post([{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}], sid)
        self.assertEqual(sorted(m["id"] for m in body), [1, 2])
        out = {}
        t = threading.Thread(target=lambda: out.update(r=self.post({"jsonrpc": "2.0", "id": 77, "method": "tools/call", "params": {
            "name": "debug_sleep", "arguments": {"seconds": 20}}}, sid)))
        t0 = time.time()
        t.start()
        time.sleep(0.5)
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 77}}, sid)[0], 202)
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(out["r"][1], [])  # the stream closed without a response

    def test_many_clients_at_once(self):
        sids = [self.session() for _ in range(16)]
        errors, t0 = [], time.time()

        def client(sid, k):
            for j in range(15):
                q = ["scrypt", "settle_up", "MAX_SYNC_RETRIES"][(k + j) % 3]
                code, events, _ = self.post({"jsonrpc": "2.0", "id": j, "method": "tools/call", "params": {
                    "name": "codebase_search", "arguments": {"repo": REPO, "query": q, "limit": 1}}}, sid)
                r = events[-1]
                if code != 200 or r.get("id") != j or r["result"]["structuredContent"]["query"] != q:
                    errors.append((sid, j, code, r))
        threads = [threading.Thread(target=client, args=(sid, k)) for k, sid in enumerate(sids)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(120)
        self.assertEqual(errors, [])
        self.assertLess(time.time() - t0, 30)


class FakeLLM:
    """A stand-in llama-server that misbehaves on purpose: `mode` is slow (never answers, and records when the
    client hangs up), drop (closes the connection), or error (HTTP 500)."""

    def __init__(self, mode="slow"):
        self.mode, self.disconnects, self.requests = mode, [], 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = json.dumps({"data": [{"id": "coder", "status": {"value": "loaded"}},
                                            {"id": "fast", "status": {"value": "unloaded"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                fake.requests += 1
                if fake.mode == "slow":  # like a stuck model: no answer; notice when the client goes away
                    t0 = time.time()
                    while time.time() - t0 < 60:
                        r, _, _ = select.select([self.connection], [], [], 0.1)
                        if r and not self.connection.recv(1, socket.MSG_PEEK):
                            fake.disconnects.append(time.time())
                            return
                elif fake.mode == "drop":
                    self.connection.shutdown(socket.SHUT_RDWR)
                else:
                    self.send_response(500)
                    self.send_header("Content-Length", "5")
                    self.end_headers()
                    self.wfile.write(b"boom!")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.env = {"LLM_PORT": str(self.srv.server_address[1])}

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def stdio_with(env, *args):
    """A server with extra environment (e.g. pointed at a FakeLLM)."""
    old = dict(ENV)
    ENV.update(env)
    try:
        return Stdio(*args)
    finally:
        ENV.clear()
        ENV.update(old)


class Robustness(unittest.TestCase):
    """Failures around the server: a stuck or failing LLM server, hostile input, broken tools, resource limits."""

    def test_a_stuck_model_request_is_cut_off_when_cancelled(self):
        fake = FakeLLM("slow")
        s = stdio_with(fake.env)
        try:
            rid = s.start_call("codebase_ask", {"repo": REPO, "question": "Where is the port set?"})
            time.sleep(1)
            t0 = time.time()
            s.notify("notifications/cancelled", {"requestId": rid})
            self.assertFalse(result(s.call("debug_sleep", {"seconds": 0.01}, timeout=10))["isError"])
            self.assertLess(time.time() - t0, 3)  # the queue is free at once (before: blocked up to 20 minutes)
            self.assertTrue(fake.disconnects and fake.disconnects[0] - t0 < 2)  # the LLM server saw the hang-up
            time.sleep(0.3)
            self.assertNotIn(rid, s.responses)  # cancelled: no response (spec)
        finally:
            s.close()
            fake.stop()

    def test_a_stalled_model_call_fails_cleanly(self):
        fake = FakeLLM("slow")
        s = stdio_with(fake.env, "--stall-timeout", "1.5")
        try:
            t0 = time.time()
            r = result(s.call("codebase_ask", {"repo": REPO, "question": "Where is the port set?"}, timeout=20))
            self.assertTrue(r["isError"])
            self.assertIn("no progress for 1.5 s", r["content"][0]["text"])
            self.assertLess(time.time() - t0, 5)
            self.assertFalse(result(s.call("debug_sleep", {"seconds": 2}))["isError"])  # progress keeps a long call alive
        finally:
            s.close()
            fake.stop()

    def test_llm_server_failures_become_errors(self):
        for mode, want in [("drop", "cannot reach"), ("error", "server error 500")]:
            fake = FakeLLM(mode)
            s = stdio_with(fake.env)
            try:
                r = result(s.call("codebase_ask", {"repo": REPO, "question": "Where is the port set?"}, timeout=30))
                self.assertTrue(r["isError"], mode)
                self.assertIn(want, r["content"][0]["text"])
                self.assertFalse(result(s.call("codebase_search", {"repo": REPO, "query": "port"}))["isError"])
            finally:
                s.close()
                fake.stop()

    def test_unknown_model_and_dash_hint(self):
        fake = FakeLLM("error")
        s = stdio_with(fake.env)
        try:
            r = result(s.call("codebase_ask", {"repo": REPO, "question": "x?", "model": "gpt-9"}))
            self.assertIn("unknown model 'gpt-9': this server has coder, fast", r["content"][0]["text"])
            self.assertEqual(fake.requests, 0)  # refused before any model work
            repo = tempfile.mkdtemp(dir=TMP)
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
            subprocess.run(["git", "init", "-q", repo], check=True, env=env)
            with open(os.path.join(repo, "a.py"), "w") as f:
                f.write("x = 1\n")
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True, env=env)
            r = result(s.call("commit_message", {"repo": repo, "hint": "--force everything"}))
            self.assertNotIn("expected one argument", r["content"][0]["text"])  # the hint is passed as data
            self.assertIn("server error 500", r["content"][0]["text"])  # it reached the model step
        finally:
            s.close()
            fake.stop()

    def test_hostile_input_never_takes_the_server_down(self):
        s = Stdio()
        try:
            s.send(b"[" * 200_000)  # nesting deep enough to overflow a recursive parser
            s.send(b"\xff\xfe not utf-8")
            s.send(b"[]")
            s.send(b'{"jsonrpc":"2.0","id":5,"method":"ping","params":{"x":"' + b"a" * (17 * 2 ** 20) + b'"}}')
            for bad_id in ({"a": 1}, True, None, 1.5):
                s.send({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
            time.sleep(1.5)
            errs = s.null_errors
            codes = sorted(e["code"] for e in errs)
            self.assertEqual(codes.count(-32700), 2)  # deep nesting, bad bytes
            self.assertGreaterEqual(codes.count(-32600), 6)  # empty batch, too large, 4 bad ids
            self.assertTrue(any("too large" in e["message"] for e in errs))
            self.assertEqual(s.request("tools/call", {"name": ["x"]})["error"]["code"], -32602)
            self.assertTrue(result(s.request("tools/call", {"name": "llm_status", "arguments": [1]}))["isError"])
            r = s.request("tools/call", {"name": "debug_sleep", "arguments": {"seconds": 0.05}, "_meta": {"progressToken": {"x": 1}}})
            self.assertFalse(result(r)["isError"])  # a malformed progress token: no progress, no crash
            self.assertIn("NUL", text(s.call("codebase_overview", {"repo": "/tmp/a\u0000b"})))
            self.assertEqual(result(s.request("ping")), {})
            self.assertIsNone(s.p.poll())
            self.assertEqual(s.bad_lines, [])
        finally:
            s.close()

    def test_a_broken_tool_disables_only_its_own_tools(self):
        projects = tempfile.mkdtemp(dir=TMP)
        for rel in ("codebase-guide/codeguide", "query-builder/qbuild", "commit-writer/git-ai-commit", "mcp-server/llm-mcp"):
            os.makedirs(os.path.join(projects, os.path.dirname(rel)), exist_ok=True)
            shutil.copy(os.path.join(PROJECTS, rel), os.path.join(projects, rel))
        os.makedirs(os.path.join(projects, "doc-chat"))
        with open(os.path.join(projects, "doc-chat", "docchat"), "w") as f:
            f.write("def broken(:\n")  # a syntax error, e.g. a half-saved edit
        s = stdio_with({"LLM_MCP_PROJECTS": projects})
        try:
            self.assertFalse(result(s.call("codebase_overview", {"repo": REPO}))["isError"])
            r = result(s.call("documents_read", {"paths": [REPO + "/README.md"]}))
            self.assertTrue(r["isError"])
            self.assertIn("docchat could not be loaded (SyntaxError", r["content"][0]["text"])
            self.assertIn("docchat", structured(s.call("llm_status"))["unavailable"])
        finally:
            s.close()

    def test_resource_limits(self):
        s = Stdio("--max-files", "10", "--max-documents", "2")
        try:
            r = result(s.call("codebase_overview", {"repo": REPO}))
            self.assertIn("more than this server reads (--max-files 10)", r["content"][0]["text"])
            plain = os.path.join(TMP, "plain-tree")
            for i in range(15):
                os.makedirs(os.path.join(plain, f"d{i}"), exist_ok=True)
                with open(os.path.join(plain, f"d{i}", "m.py"), "w") as f:
                    f.write("x = 1\n")
            self.assertIn("more than 10 files", text(s.call("codebase_overview", {"repo": plain})))  # not a git repo: bounded walk
            docs = tempfile.mkdtemp(dir=TMP)
            for i in range(3):
                with open(os.path.join(docs, f"n{i}.md"), "w") as f:
                    f.write(f"# Note {i}\n")
            self.assertIn("--max-documents 2", text(s.call("documents_read", {"paths": [docs]})))
        finally:
            s.close()
        s = Stdio("--cache-mb", "0.1")  # each fixture repository is ~0.07 MB estimated: only the newest stays
        try:
            repos = [code_fixtures.build_repo(tempfile.mkdtemp(dir=TMP), git=False) for _ in range(3)]
            for _ in range(3):
                for r in repos:
                    self.assertFalse(result(s.call("codebase_search", {"repo": r, "query": "settle_up"}))["isError"])
            st = structured(s.call("llm_status"))
            self.assertEqual(len(st["cached"]["repositories"]), 1)
            self.assertGreater(st["server_stats"]["cache"].get("repo_evicted_memory", 0), 0)
        finally:
            s.close()

    def test_tool_state_is_reset_after_every_model_call(self):
        s = Stdio()
        try:
            self.assertFalse(result(s.call("debug_sleep", {"seconds": 0.01, "dirty": True}))["isError"])
            st = structured(s.call("debug_state"))
            self.assertEqual((st["cg_timings"], st["dc_timings"]), (0, 0))
            self.assertEqual([st["doc_budget"], st["search_budget"]], st["defaults"])
        finally:
            s.close()

    def test_http_bad_requests_and_idle_connections(self):
        port = free_port()
        env = {**ENV, "LLM_MCP_HTTP_TIMEOUT": "1.5"}
        p = subprocess.Popen([sys.executable, SERVER, "--http", str(port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.5)
            for length in (b"-1", b"abc"):
                c = socket.create_connection(("127.0.0.1", port), timeout=5)
                c.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: " + length + b"\r\n\r\n")
                self.assertIn(b" 400 ", c.recv(200))
                c.close()
            c = socket.create_connection(("127.0.0.1", port), timeout=5)
            c.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{")  # then nothing more
            base = len(os.listdir(f"/proc/{p.pid}/task"))
            idle = [socket.create_connection(("127.0.0.1", port)) for _ in range(50)]
            time.sleep(0.5)
            self.assertGreater(len(os.listdir(f"/proc/{p.pid}/task")), base + 40)
            time.sleep(2.5)
            self.assertLessEqual(len(os.listdir(f"/proc/{p.pid}/task")), base + 2)  # all released after the timeout
            for x in idle + [c]:
                x.close()
            req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).encode(),
                                         {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)  # still serving
        finally:
            p.terminate()
            p.wait(10)


def http_call(url, body, sid=None, token=None, timeout=60, headers=None):
    """(status, parsed body or SSE events, headers) for one POST to a Streamable HTTP server."""
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
         **({"Mcp-Session-Id": sid} if sid else {}), **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
    req = urllib.request.Request(url, json.dumps(body).encode(), h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = r.read()
            if "event-stream" in r.headers.get("Content-Type", ""):
                return r.status, [json.loads(l[6:]) for l in out.decode().splitlines() if l.startswith("data: ")], r.headers
            return r.status, json.loads(out) if out else None, r.headers
    except urllib.error.HTTPError as e:
        with e:
            raw = e.read()
            return e.code, json.loads(raw) if raw else None, e.headers


def http_session(url, token=None):
    code, body, h = http_call(url, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}, token=token)
    assert code == 200, (code, body)
    return h["Mcp-Session-Id"]


def get_json(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, json.loads(e.read() or b"{}")


class Deploy(unittest.TestCase):
    """What running it as a service needs: health, configuration from the environment, failing fast on bad
    configuration, and a graceful shutdown that lets running calls finish."""

    def start(self, *args, env=None, wait=True):
        port = free_port()
        p = subprocess.Popen([sys.executable, SERVER, "--http", str(port), *args], env={**ENV, **(env or {})},
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stderr.close()))
        if wait:
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.2).close()
                    break
                except OSError:
                    time.sleep(0.05)
        return p, port

    def test_health_needs_no_token_but_the_api_does(self):
        p, port = self.start("--token", "tok")
        code, h = get_json(f"http://127.0.0.1:{port}/health")
        self.assertEqual(code, 200)
        self.assertEqual((h["status"], h["version"], h["worker_alive"], h["active_calls"]), ("ok", "1.3.0", True, 0))
        self.assertIn("llm_server", h)
        self.assertEqual(http_call(f"http://127.0.0.1:{port}/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0], 401)

    def test_configuration_from_the_environment(self):
        tokfile = os.path.join(TMP, "token")
        with open(tokfile, "w") as f:
            f.write("from-a-file\n")
        port = free_port()
        p = subprocess.Popen([sys.executable, SERVER], env={**ENV, "LLM_MCP_HTTP": str(port), "LLM_MCP_TOKEN_FILE": tokfile,
                             "LLM_MCP_ALLOW": os.path.dirname(REPO), "LLM_MCP_STALL_TIMEOUT": "7", "LLM_MCP_MAX_QUEUE": "5"},
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.5)
            url = f"http://127.0.0.1:{port}/mcp"
            self.assertEqual(http_call(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="wrong")[0], 401)
            sid = http_session(url, token="from-a-file")  # trailing newline stripped
            _, ev, _ = http_call(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "llm_status", "arguments": {}}}, sid, "from-a-file")
            limits = ev[-1]["result"]["structuredContent"]["limits"]
            self.assertEqual((limits["stall_timeout_s"], limits["max_queue"]), (7, 5))
            _, ev, _ = http_call(url, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "documents_read", "arguments": {"paths": ["/etc/hostname"]}}}, sid, "from-a-file")
            self.assertIn("outside the folders", ev[-1]["result"]["content"][0]["text"])  # LLM_MCP_ALLOW applied
        finally:
            p.terminate()
            p.wait(10)

    def test_bad_configuration_fails_fast_with_a_reason(self):
        empty = os.path.join(TMP, "empty-token")
        open(empty, "w").close()
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        cases = [([], {"LLM_MCP_HTTP": "8x"}, "LLM_MCP_HTTP='8x' is not a valid int"),
                 (["--http", "9999", "--host", "0.0.0.0"], {}, "refusing to listen on 0.0.0.0 without authentication"),
                 (["--http", "9999", "--token-file", empty], {}, "is empty"),
                 (["--http", "9999", "--token-file", "/no/such/file"], {}, "cannot read the token file"),
                 (["--http", str(busy.getsockname()[1])], {}, "cannot listen on 127.0.0.1")]
        try:
            for args, env, want in cases:
                r = subprocess.run([sys.executable, SERVER, *args], env={**ENV, **env}, capture_output=True, text=True, timeout=20)
                self.assertEqual(r.returncode, 1, (args, env, r.stderr))
                self.assertIn(want, r.stderr, (args, env))
        finally:
            busy.close()

    def test_graceful_shutdown_lets_running_calls_finish(self):
        p, port = self.start("--grace", "5")
        url = f"http://127.0.0.1:{port}/mcp"
        sid = http_session(url)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=http_call(url, {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                             "params": {"name": "debug_sleep", "arguments": {"seconds": 1.5}}}, sid)))
        t.start()
        time.sleep(0.4)
        t0 = time.time()
        p.send_signal(signal.SIGTERM)
        time.sleep(0.2)
        code, body, h = http_call(url, {"jsonrpc": "2.0", "id": 10, "method": "ping"}, sid)
        self.assertEqual((code, h.get("Retry-After")), (503, "5"))  # no new work while draining
        code, h = get_json(f"http://127.0.0.1:{port}/health")
        self.assertEqual((code, h["status"]), (503, "draining"))  # so a load balancer / healthcheck stops sending
        t.join(10)
        self.assertFalse(out["r"][1][-1]["result"]["isError"])  # the running call finished normally
        p.wait(10)
        self.assertEqual(p.returncode, 0)
        self.assertLess(time.time() - t0, 4)  # and the server left as soon as it was done

    def test_shutdown_stops_calls_that_outlast_the_grace_period(self):
        p, port = self.start("--grace", "0.5")
        url = f"http://127.0.0.1:{port}/mcp"
        sid = http_session(url)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=http_call(url, {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                             "params": {"name": "debug_sleep", "arguments": {"seconds": 30}}}, sid)))
        t.start()
        time.sleep(0.4)
        t0 = time.time()
        p.send_signal(signal.SIGTERM)
        t.join(10)
        r = out["r"][1][-1]["result"]
        self.assertTrue(r["isError"])
        self.assertIn("shutting down", r["content"][0]["text"])  # the client is told, not left hanging
        p.wait(10)
        self.assertLess(time.time() - t0, 5)

    def test_check_command(self):
        r = subprocess.run([sys.executable, SERVER, "--check"], env=ENV, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout)
        for name in ("codeguide", "docchat", "qbuild", "git-ai-commit"):
            self.assertIn(f"✓ {name}", r.stdout)
        projects = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(projects, "mcp-server"))
        shutil.copy(SERVER, os.path.join(projects, "mcp-server", "llm-mcp"))
        r = subprocess.run([sys.executable, SERVER, "--check"], env={**ENV, "LLM_MCP_PROJECTS": projects},
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("✗ codeguide", r.stdout)


def build_git_change_repo(parent):
    """A small git repository with a feature branch: one function changed, one added, one removed, a file renamed."""
    root = os.path.join(parent, "changes")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    git = lambda *a: subprocess.run(["git", "-C", root, *a], check=True, capture_output=True, env=env)  # noqa: E731
    os.makedirs(os.path.join(root, "sub"))

    def write(rel, text):
        with open(os.path.join(root, rel), "w") as f:
            f.write(text)
    git("init", "-q", "-b", "main")
    write("calc.py", "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n")
    write("sub/notes.md", "# notes\n")
    git("add", "-A")
    git("commit", "-qm", "initial")
    git("checkout", "-qb", "feature")
    write("calc.py", "def add(a, b):\n    if a is None:\n        raise ValueError('a is None')\n    return a + b\n\n\n"
                     "def mul(a, b):\n    return a * b\n")
    git("add", "-A")
    git("commit", "-qm", "feat: validate add, replace sub with mul")
    return root


class Stage1(unittest.TestCase):
    """Several users on one server: keys, per-user folders, sessions bound to their user, rate limits, fair
    queueing, audit log, metrics, request ids, JSON logs, HTTPS, durable background jobs."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP, prefix="stage1-")
        self.env = {**ENV, "LLM_MCP_USERS": os.path.join(self.dir, "users.json"), "LLM_MCP_DATA": os.path.join(self.dir, "data")}

    def users(self, *args, check=True):
        r = subprocess.run([sys.executable, SERVER, "users", *args], env=self.env, capture_output=True, text=True, timeout=30)
        if check:
            self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def add(self, name, *opts):
        out = self.users("add", name, *opts).stdout
        return re.search(r"(lmcp_\S+)", out).group(1)

    def server(self, *args, env=None, scheme="http"):
        port = free_port()
        p = subprocess.Popen([sys.executable, SERVER, "--http", str(port), *args], env={**self.env, **(env or {})},
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stderr.close()))
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        return p, f"{scheme}://127.0.0.1:{port}"

    def call(self, base, key, sid, name, args, rid=1):
        code, ev, _ = http_call(base + "/mcp", {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                                                "params": {"name": name, "arguments": args}}, sid, key, timeout=60)
        self.assertEqual(code, 200, ev)
        return ev[-1]["result"]

    def audit(self):
        path = os.path.join(self.dir, "data", "audit.log")
        with open(path) as f:
            return [json.loads(l) for l in f]

    # keys
    def test_user_management(self):
        key = self.add("alice", "--allow", os.path.dirname(REPO), "--model-per-hour", "5")
        self.assertTrue(key.startswith("lmcp_") and len(key) > 40)
        path = self.env["LLM_MCP_USERS"]
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        with open(path) as f:
            raw = f.read()
        self.assertNotIn(key, raw)  # only the hash is stored
        self.assertIn(hashlib.sha256(key.encode()).hexdigest(), raw)
        listing = self.users("list").stdout
        self.assertIn("alice", listing)
        self.assertNotIn("lmcp_", listing)
        self.assertIn("model/h 5", listing)
        for args, want in [(["add", "alice"], "already exists"), (["add", "bad name!"], "a name is"),
                           (["rotate", "nobody"], "no user named"), (["add", "bob", "--allow", "/no/such/dir"], "not a folder"),
                           (["set", "alice", "--model-per-hour", "-1"], "can't be negative")]:
            r = self.users(*args, check=False)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn(want, r.stderr, args)
        new = re.search(r"(lmcp_\S+)", self.users("rotate", "alice").stdout).group(1)
        self.assertNotEqual(new, key)
        self.users("set", "alice", "--enabled", "no", "--admin", "yes")
        self.assertIn("DISABLED", self.users("list").stdout)
        self.users("remove", "alice")
        self.assertIn("no users", self.users("list").stdout)

    def test_keys_sessions_and_reload(self):
        alice = self.add("alice")
        bob = self.add("bob")
        p, base = self.server()
        url = base + "/mcp"
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(http_call(url, ping)[0], 401)  # keys exist: no key, no entry
        self.assertEqual(http_call(url, ping, token="lmcp_wrong")[0], 401)
        sid = http_session(url, alice)
        self.assertEqual(http_call(url, ping, sid, alice)[0], 200)
        self.assertEqual(http_call(url, ping, sid, bob)[0], 403)  # a session id is not a credential
        self.assertEqual(http_call(url, ping, sid)[0], 401)
        req = urllib.request.Request(url, method="DELETE", headers={"Mcp-Session-Id": sid, "Authorization": f"Bearer {bob}"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 403)  # bob can't end alice's session either
        cm.exception.close()
        carol = self.add("carol")  # added while the server runs: works within ~2 s, no restart
        time.sleep(2.2)
        self.assertEqual(http_call(url, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}, token=carol)[0], 200)
        self.users("set", "bob", "--enabled", "no")
        time.sleep(2.2)
        self.assertEqual(http_call(url, ping, token=bob)[0], 401)  # disabled: refused at once
        with open(self.env["LLM_MCP_USERS"], "w") as f:
            f.write("{ broken")  # a bad edit: the last good users keep working, /health says so
        time.sleep(2.2)
        self.assertEqual(http_call(url, ping, sid, alice)[0], 200)
        code, h = get_json(base + "/health")
        self.assertIn("JSONDecodeError", h["users_file_error"])
        failed = [a for a in self.audit() if a.get("outcome") == "auth-failed"]
        self.assertGreaterEqual(len(failed), 3)
        self.assertTrue(all(a["remote"] == "127.0.0.1" for a in failed))

    def test_per_user_folders(self):
        other = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(other, "secret.md"), "w") as f:
            f.write("# secret\n")
        alice = self.add("alice", "--allow", os.path.dirname(REPO))
        admin = self.add("root", "--admin")
        p, base = self.server()
        sid = http_session(base + "/mcp", alice)
        self.assertFalse(self.call(base, alice, sid, "codebase_overview", {"repo": REPO})["isError"])
        r = self.call(base, alice, sid, "documents_read", {"paths": [os.path.join(other, "secret.md")]})
        self.assertTrue(r["isError"])
        self.assertIn("outside the folders alice may read", r["content"][0]["text"])
        st = self.call(base, alice, sid, "llm_status", {})["structuredContent"]
        self.assertIsInstance(st["cached"]["repositories"], int)  # no other users' paths for a non-admin
        self.assertEqual(st["you"]["user"], "alice")
        sid2 = http_session(base + "/mcp", admin)
        self.assertFalse(self.call(base, admin, sid2, "documents_read", {"paths": [os.path.join(other, "secret.md")]})["isError"])
        self.assertIsInstance(self.call(base, admin, sid2, "llm_status", {})["structuredContent"]["cached"]["repositories"], list)

    def test_concurrent_key_edits_all_survive(self):
        procs = [subprocess.Popen([sys.executable, SERVER, "users", "add", f"u{i}"], env=self.env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) for i in range(10)]
        self.assertEqual([p.wait(30) for p in procs], [0] * 10)
        listing = self.users("list").stdout
        self.assertEqual(sum(f"u{i} " in listing for i in range(10)), 10)  # the lock serialises read-modify-write

    def test_explain_changes_checks_before_the_model(self):
        repo = build_git_change_repo(self.dir)
        alice = self.add("alice", "--allow", os.path.join(repo, "sub"))
        p, base = self.server()
        sid = http_session(base + "/mcp", alice)
        r = self.call(base, alice, sid, "explain_changes", {"repo": os.path.join(repo, "sub")})
        self.assertIn("outside the folders alice may read", r["content"][0]["text"])  # git would read the whole repo
        s2 = Stdio()
        try:
            for args, want in [({"repo": repo, "base": "--output=/tmp/x"}, "not a valid git ref"),
                               ({"repo": repo, "base": "nope"}, "no commit named 'nope'"),
                               ({"repo": tempfile.mkdtemp(dir=TMP)}, "not a git repository")]:
                self.assertIn(want, text(s2.call("explain_changes", args)), args)
            o = structured(s2.call("explain_changes", {"repo": repo, "base": "HEAD", "head": "HEAD"}))
            self.assertEqual((o["files_changed"], o["verified"], o["model"]), (0, True, None))  # no model needed
        finally:
            s2.close()

    # limits and fairness
    def test_rate_limits(self):
        alice = self.add("alice", "--model-per-hour", "2", "--calls-per-minute", "6")
        p, base = self.server()
        sid = http_session(base + "/mcp", alice)
        for i in range(2):
            self.assertFalse(self.call(base, alice, sid, "debug_sleep", {"seconds": 0.01}, rid=i)["isError"])
        r = self.call(base, alice, sid, "debug_sleep", {"seconds": 0.01}, rid=3)
        self.assertIn("rate limit for alice: 2 model calls per hour", r["content"][0]["text"])
        for i in range(4):  # 2 model calls + 4 = the 6 per minute (the refused call above doesn't count)
            self.assertFalse(self.call(base, alice, sid, "codebase_search", {"repo": REPO, "query": "x"}, rid=10 + i)["isError"])
        r = self.call(base, alice, sid, "codebase_search", {"repo": REPO, "query": "x"}, rid=20)
        self.assertIn("6 calls per minute", r["content"][0]["text"])
        self.assertTrue(any(a.get("outcome") == "rate-limited" for a in self.audit()))

    def test_fair_queueing_between_users(self):
        alice, bob = self.add("alice", "--max-queued", "3"), self.add("bob")
        p, base = self.server()
        sa, sb = http_session(base + "/mcp", alice), http_session(base + "/mcp", bob)
        out = {}

        def run(key, sid, name, i):
            out[name] = self.call(base, key, sid, "debug_sleep", {"seconds": 0.5}, rid=i)
        threads = []
        for i in range(4):  # alice: one running + three waiting (her limit)
            threads.append(threading.Thread(target=run, args=(alice, sa, f"a{i}", i)))
            threads[-1].start()
            time.sleep(0.05)
        time.sleep(0.1)
        r = self.call(base, alice, sa, "debug_sleep", {"seconds": 0.1}, rid=50)
        self.assertIn("you already have 3 model requests waiting", r["content"][0]["text"])
        threads.append(threading.Thread(target=run, args=(bob, sb, "b0", 99)))  # bob arrives last…
        threads[-1].start()
        for t in threads:
            t.join(30)
        start = {k: v["structuredContent"]["started"] for k, v in out.items()}
        order = sorted(start, key=start.get)
        self.assertLess(order.index("b0"), order.index("a3"))  # …but doesn't wait for all of alice's requests
        self.assertEqual(order[:2], ["a0", "a1"])

    # observability
    def test_audit_request_ids_metrics_and_json_logs(self):
        admin, alice = self.add("root", "--admin"), self.add("alice")
        p, base = self.server("--log-format", "json")
        sid = http_session(base + "/mcp", alice)
        long_q = "where is it? " * 40
        r = self.call(base, alice, sid, "codebase_search", {"repo": REPO, "query": long_q[:480]})
        rid = r["_meta"]["llm-mcp/request-id"]
        self.assertRegex(rid, r"^[0-9a-f]{12}$")
        entry = next(a for a in self.audit() if a.get("request") == rid)
        self.assertEqual((entry["user"], entry["tool"], entry["outcome"]), ("alice", "codebase_search", "ok"))
        self.assertIn("chars)", entry["args"]["query"])  # long text is cut
        self.assertEqual(oct(os.stat(os.path.join(self.dir, "data", "audit.log")).st_mode & 0o777), "0o600")
        url = base + "/metrics"
        for key, want in [(None, 401), (alice, 403)]:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(cm.exception.code, want)
            cm.exception.close()
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {admin}"}), timeout=5) as resp:
            body = resp.read().decode()
        for line in body.splitlines():
            if line and not line.startswith("#"):
                self.assertRegex(line, r'^[a-z_]+(\{[a-z_]+="[^"]*"(,[a-z_]+="[^"]*")*\})? -?[0-9.e+]+$', line)
        self.assertIn('llm_mcp_calls_total{outcome="ok",tool="codebase_search",user="alice"} 1', body)
        self.assertIn('llm_mcp_auth_failures_total 1', body)  # the keyless request (alice's was a 403: known, not admin)
        buckets = [l for l in body.splitlines() if l.startswith('llm_mcp_call_duration_seconds_bucket') and 'tool="codebase_search"' in l]
        values = [float(l.rsplit(" ", 1)[1]) for l in buckets]
        self.assertEqual(values, sorted(values))  # cumulative
        self.assertIn('llm_mcp_build_info{version="1.3.0"} 1', body)
        p.terminate()
        p.wait(10)
        logs = [json.loads(l) for l in p.stderr.read().decode().splitlines() if l.strip()]
        self.assertTrue(any(l.get("request") == rid and l.get("user") == "alice" for l in logs))

    def test_audit_log_rotates(self):
        p, base = self.server(env={"LLM_MCP_AUDIT_MAX_BYTES": "2000"})
        sid = http_session(base + "/mcp")
        for i in range(40):
            self.call(base, None, sid, "codebase_search", {"repo": REPO, "query": f"settle up {i}"}, rid=i)
        files = sorted(f for f in os.listdir(os.path.join(self.dir, "data")) if f.startswith("audit.log"))
        self.assertIn("audit.log.1", files)
        self.assertLessEqual(len(files), 5 + 1)
        self.assertLessEqual(os.path.getsize(os.path.join(self.dir, "data", "audit.log")), 2000)

    # HTTPS and exposure rules
    def test_tls(self):
        cert, key = os.path.join(self.dir, "cert.pem"), os.path.join(self.dir, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
                       check=True, capture_output=True)
        p, base = self.server("--tls-cert", cert, "--tls-key", key, scheme="https")
        port = int(base.rsplit(":", 1)[1])
        stalled = socket.create_connection(("127.0.0.1", port))  # connects, never handshakes
        ctx = ssl.create_default_context(cafile=cert)
        t0 = time.time()
        with urllib.request.urlopen(base + "/health", context=ctx, timeout=10) as r:
            self.assertEqual(json.load(r)["status"], "ok")
        self.assertLess(time.time() - t0, 3)  # the stalled client doesn't block anyone
        plain = socket.create_connection(("127.0.0.1", port), timeout=5)
        plain.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")  # plain HTTP to the TLS port
        try:
            plain.recv(100)
        except OSError:
            pass
        plain.close()
        stalled.close()
        with urllib.request.urlopen(base + "/health", context=ctx, timeout=10) as r:
            self.assertEqual(r.status, 200)  # still serving
        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(base + "/health", context=ssl.create_default_context(), timeout=5)  # untrusted cert
        for args, want in [(["--host", "0.0.0.0", "--token", "t"], "refusing plain HTTP on 0.0.0.0"),
                           (["--tls-cert", cert], "give both --tls-cert and --tls-key"),
                           (["--tls-cert", cert, "--tls-key", cert], "cannot use the TLS certificate")]:
            r = subprocess.run([sys.executable, SERVER, "--http", "9998", *args], env=self.env, capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn(want, r.stderr, args)

    # durable background jobs
    def test_background_jobs(self):
        alice, bob = self.add("alice"), self.add("bob")
        p, base = self.server()
        sa, sb = http_session(base + "/mcp", alice), http_session(base + "/mcp", bob)
        t0 = time.time()
        r = self.call(base, alice, sa, "debug_sleep", {"seconds": 1.0, "background": True})
        self.assertLess(time.time() - t0, 1)  # answered at once
        job = r["structuredContent"]["job_id"]
        st = self.call(base, alice, sa, "job_status", {"job_id": job})["structuredContent"]
        self.assertIn(st["status"], ("queued", "running"))
        self.assertTrue(self.call(base, bob, sb, "job_status", {"job_id": job})["isError"])  # not bob's
        for _ in range(40):
            st = self.call(base, alice, sa, "job_status", {"job_id": job})["structuredContent"]
            if st["status"] == "done":
                break
            time.sleep(0.1)
        self.assertEqual(st["status"], "done")
        self.assertGreater(st["result"]["slept"], 0.9)
        jobs = self.call(base, alice, sa, "job_list", {})["structuredContent"]["jobs"]
        self.assertEqual([j["job_id"] for j in jobs], [job])
        self.assertEqual(self.call(base, bob, sb, "job_list", {})["structuredContent"]["jobs"], [])
        for f in os.listdir(os.path.join(self.dir, "data")):
            if f.startswith("jobs.sqlite3"):  # the database and its -wal / -shm hold arguments and results
                self.assertEqual(oct(os.stat(os.path.join(self.dir, "data", f)).st_mode & 0o777), "0o600", f)
        r1 = self.call(base, alice, sa, "debug_sleep", {"seconds": 5, "background": True})["structuredContent"]["job_id"]
        r2 = self.call(base, alice, sa, "debug_sleep", {"seconds": 5, "background": True})["structuredContent"]["job_id"]
        self.assertEqual(self.call(base, alice, sa, "job_cancel", {"job_id": r2})["structuredContent"]["status"], "cancelled")
        self.assertEqual(self.call(base, alice, sa, "job_cancel", {"job_id": r1})["structuredContent"]["status"], "cancelled")
        time.sleep(0.5)
        self.assertEqual(self.call(base, alice, sa, "job_status", {"job_id": r1})["structuredContent"]["status"], "cancelled")
        self.assertFalse(self.call(base, alice, sa, "debug_sleep", {"seconds": 0.01})["isError"])  # the queue moved on

    def test_jobs_survive_a_crash(self):
        p, base = self.server()
        sid = http_session(base + "/mcp")
        ids = [self.call(base, None, sid, "debug_sleep", {"seconds": 1.5, "background": True}, rid=i)["structuredContent"]["job_id"]
               for i in range(2)]
        time.sleep(0.5)
        p.kill()  # kill -9 in the middle of the first job: nothing gets to clean up
        p.wait()
        p2, base2 = self.server()
        sid2 = http_session(base2 + "/mcp")
        for _ in range(80):
            sts = [self.call(base2, None, sid2, "job_status", {"job_id": j})["structuredContent"]["status"] for j in ids]
            if sts == ["done", "done"]:
                break
            time.sleep(0.1)
        self.assertEqual(sts, ["done", "done"])  # both resumed and finished after the restart

    def test_two_servers_never_run_the_same_job(self):
        p, base = self.server()
        sid = http_session(base + "/mcp")
        job = self.call(base, None, sid, "debug_sleep", {"seconds": 1.5, "background": True})["structuredContent"]["job_id"]
        p2, base2 = self.server()  # a second server on the same data (e.g. a second stdio client) starts meanwhile
        time.sleep(2.5)
        self.assertEqual(self.call(base, None, sid, "job_status", {"job_id": job})["structuredContent"]["status"], "done")
        runs = [a for a in self.audit() if a.get("job") == job and a.get("outcome") == "ok"]
        self.assertEqual(len(runs), 1)  # run once, by its owner

    def test_a_corrupt_jobs_database_is_set_aside(self):
        os.makedirs(os.path.join(self.dir, "data"))
        with open(os.path.join(self.dir, "data", "jobs.sqlite3"), "wb") as f:
            f.write(b"this is not a database" * 100)
        p, base = self.server()
        sid = http_session(base + "/mcp")
        r = self.call(base, None, sid, "debug_sleep", {"seconds": 0.01, "background": True})
        self.assertFalse(r["isError"], r)
        self.assertTrue(any(f.startswith("jobs.sqlite3.corrupt-") for f in os.listdir(os.path.join(self.dir, "data"))))

    def test_no_writable_data_folder_disables_only_jobs(self):
        ro = os.path.join(self.dir, "ro")
        os.makedirs(ro)
        os.chmod(ro, 0o500)
        self.addCleanup(os.chmod, ro, 0o700)
        p, base = self.server(env={"LLM_MCP_DATA": os.path.join(ro, "data")})
        sid = http_session(base + "/mcp")
        r = self.call(base, None, sid, "debug_sleep", {"seconds": 0.01, "background": True})
        self.assertIn("background jobs are unavailable", r["content"][0]["text"])
        self.assertFalse(self.call(base, None, sid, "codebase_search", {"repo": REPO, "query": "x"})["isError"])


@unittest.skipUnless(SDK_PYTHON and os.path.exists(SDK_PYTHON), "no Python with the `mcp` SDK (set MCP_SDK_PYTHON)")
class Interop(unittest.TestCase):
    """The official MCP Python SDK as the client: its handshake, validation of structuredContent against outputSchema."""

    def run_sdk(self, *target, model=False):
        args = [SDK_PYTHON, os.path.join(HERE, "sdk_client.py"), *target, "--", REPO] + (["--model"] if model else [])
        r = subprocess.run(args, capture_output=True, text=True, env=ENV, timeout=600)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        listed = subprocess.run([sys.executable, SERVER, "--list-tools"], env=ENV, capture_output=True, text=True).stdout
        self.assertEqual(sorted(out["tools"]), sorted(l.split()[0] for l in listed.splitlines()))  # every tool, as the SDK sees them
        self.assertEqual((out["overview_error"], out["overview_files"]), (False, len(code_fixtures.FILES)))
        self.assertEqual(out["search_top"], "ledger/sync/worker.py")
        self.assertTrue(out["bad_args_error"])
        if model:
            self.assertEqual((out["ask"]["error"], out["ask"]["found"], out["ask"]["verified"]), (False, True, True), out["ask"])
            self.assertIn("7", out["ask"]["answer"])
        return out

    def test_stdio(self):
        self.run_sdk("stdio", sys.executable, SERVER, model=llm_up())

    def test_streamable_http(self):
        port = free_port()
        p = subprocess.Popen([sys.executable, SERVER, "--http", str(port)], env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.5)
            self.run_sdk("http", f"http://127.0.0.1:{port}/mcp", model=llm_up())
        finally:
            p.terminate()
            p.wait(10)


@unittest.skipUnless(llm_up(), "llama-server not running (llm start)")
class WithModel(unittest.TestCase):
    """Every model tool through the protocol, against the real model."""

    @classmethod
    def setUpClass(cls):
        cls.s = Stdio()
        cls.docs = tempfile.mkdtemp(dir=TMP)
        cls.pdf = doc_fixtures.build_handbook(cls.docs)

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_codebase_ask_verified_and_not_found(self):
        o = structured(self.s.call("codebase_ask", {"repo": REPO, "question": "Which port does the API server listen on by default?"}))
        self.assertTrue(o["found"] and o["verified"], o)
        self.assertIn("8423", o["answer"])
        self.assertTrue(all(c["status"] == "ok" for c in o["citations"]))
        o = structured(self.s.call("codebase_ask", {"repo": REPO, "question": "Where is the GraphQL schema defined?"}))
        self.assertFalse(o["found"], o)

    def test_codebase_explain(self):
        o = structured(self.s.call("codebase_explain", {"repo": REPO, "file": "ledger/billing/splits.py", "symbol": "split_evenly"}))
        self.assertTrue(o["all_steps_verified"], o["steps"])
        self.assertEqual(o["symbol"], "split_evenly")
        self.assertIn("tests/test_splits.py", o["used_by"])

    def test_documents_ask_then_a_fast_follow_up(self):
        t0 = time.time()
        o = structured(self.s.call("documents_ask", {"paths": [self.pdf], "question": "What is the per diem for business travel?"}))
        first = time.time() - t0
        self.assertTrue(o["found"] and o["verified"], o)
        self.assertIn("820", o["answer"])
        self.assertEqual(o["citations"][0]["page"], 5)
        t0 = time.time()
        o = structured(self.s.call("documents_ask", {"paths": [self.pdf], "question": "Within how many days must expense claims be submitted?"}))
        second = time.time() - t0
        self.assertIn("45", o["answer"])
        self.assertLess(second, first + 5)  # the document is already read: the server and llama-server both cached it
        o = structured(self.s.call("documents_ask", {"paths": [self.pdf], "question": "What is the company's stock ticker symbol?"}))
        self.assertFalse(o["found"], o)

    def test_documents_summarize(self):
        o = structured(self.s.call("documents_summarize", {"paths": [self.pdf]}))
        self.assertTrue(o["verified"] and o["citations"], o)

    def test_regex_build_and_clean_stdout(self):
        o = structured(self.s.call("regex_build", {"description": "a CSS hex colour: # followed by 3 or 6 hex digits",
                                                   "match": ["#fff", "#A1B2C3"], "no_match": ["fff", "#ggg"]}, token="rx"))
        # `verified` must be exactly qbuild's verdict: true only if every independent test passes. (It is not always
        # true: about 1 run in 4 the test writer itself is wrong, e.g. it once said "#fffff0" must not match, and
        # qbuild then rightly refuses to call the pattern verified.)
        self.assertEqual(o["verified"], all(t["matches"] == t["should_match"] for t in o["tests"] if t["source"] != "model"), o)
        self.assertTrue(o["passes_your_examples"], o)
        for t, want in [("#fff", True), ("#A1B2C3", True), ("fff", False), ("#ggg", False)]:
            self.assertEqual(bool(re.fullmatch(o["pattern"], t)), want, t)
        self.assertTrue(any(n["params"]["progressToken"] == "rx" for n in self.s.notes))  # qbuild's lines became progress
        self.assertEqual(self.s.bad_lines, [])  # qbuild's printed JSON never reached the protocol stream

    def test_sql_build_runs_on_the_database(self):
        import sqlite3
        db = os.path.join(self.docs, "shop.db")
        con = sqlite3.connect(db)
        con.executescript("CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT);"
                          "CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), total REAL);"
                          "INSERT INTO customers VALUES (1,'Ada'),(2,'Bo'),(3,'Cy');"
                          "INSERT INTO orders VALUES (1,1,10),(2,1,15),(3,2,40),(4,3,5);")
        con.commit()
        con.close()
        o = structured(self.s.call("sql_build", {"question": "the customer with the highest total spend", "db": db, "run": True}))
        self.assertTrue(o["verified"], o)
        self.assertEqual(o["rows"][0][0] if isinstance(o["rows"][0][0], str) else o["rows"][0][1], "Bo")
        o = structured(self.s.call("sql_build", {"question": "number of customers",
                                                 "schema": "CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT);"}))
        self.assertIn("count", o["sql"].lower())

    def test_commit_message(self):
        repo = tempfile.mkdtemp(dir=TMP)
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        run = lambda *a: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, env=env)  # noqa: E731
        run("init", "-q")
        with open(os.path.join(repo, "calc.py"), "w") as f:
            f.write("def add(a, b):\n    return a + b\n")
        run("add", "-A")
        run("commit", "-qm", "initial")
        with open(os.path.join(repo, "calc.py"), "a") as f:
            f.write("\n\ndef divide(a, b):\n    if b == 0:\n        raise ValueError('division by zero')\n    return a / b\n")
        run("add", "-A")
        o = structured(self.s.call("commit_message", {"repo": repo}))
        self.assertTrue(o["conventional"], o)
        self.assertRegex(o["subject"], r"^feat")
        self.assertEqual(subprocess.run(["git", "-C", repo, "rev-list", "--count", "HEAD"], capture_output=True, text=True).stdout.strip(), "1")

    def test_codebase_docs_with_progress(self):
        repo = os.path.join(TMP, "tiny")
        os.makedirs(os.path.join(repo, "app"), exist_ok=True)
        with open(os.path.join(repo, "app", "main.py"), "w") as f:
            f.write("from app import store\n\n\ndef main():\n    print(store.load())\n\n\nif __name__ == '__main__':\n    main()\n")
        with open(os.path.join(repo, "app", "store.py"), "w") as f:
            f.write("import json\n\n\ndef load(path='data.json'):\n    with open(path) as f:\n        return json.load(f)\n")
        out = os.path.join(TMP, "tiny-docs")
        self.s.notes.clear()
        o = structured(self.s.call("codebase_docs", {"repo": repo, "out": out}, token="d"))
        self.assertTrue(os.path.exists(os.path.join(out, "ARCHITECTURE.md")))
        self.assertEqual(sorted(os.listdir(out)), ["ARCHITECTURE.md", "FILES.md", "MODULES.md", "ONBOARDING.md", "README.md", "codeguide.json"])
        msgs = [n["params"]["message"] for n in self.s.notes if n["params"]["progressToken"] == "d"]
        self.assertTrue(any("summarising" in m for m in msgs) and any("overview" in m for m in msgs), msgs)
        hits = structured(self.s.call("codebase_search", {"repo": repo, "query": "reads the JSON data file"}))["results"]
        self.assertTrue(hits and hits[0]["file_summary"])  # the new summaries are used by search right away

    def test_explain_changes(self):
        repo = build_git_change_repo(tempfile.mkdtemp(dir=TMP))
        o = structured(self.s.call("explain_changes", {"repo": repo}))
        self.assertEqual(o["base"], "merge-base with main")
        f = o["files"][0]
        self.assertEqual((f["path"], f["symbols_added"], f["symbols_removed"], f["symbols_changed"]), ("calc.py", ["mul"], ["sub"], ["add"]))
        self.assertTrue(o["verified"], o)
        self.assertEqual(o["unverified_names"], [])
        self.assertTrue(o["risks"])  # e.g. sub() removed, add() raises now

    def test_local_calls_answer_while_the_model_works(self):
        rid = self.s.start_call("codebase_ask", {"repo": REPO, "question": "How long does a session stay valid?"})
        time.sleep(1)
        t0 = time.time()
        self.assertFalse(result(self.s.call("codebase_search", {"repo": REPO, "query": "SESSION_TTL"}))["isError"])
        self.assertLess(time.time() - t0, 1)
        o = structured(self.s.wait(rid))
        self.assertIn("12", o["answer"])


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
