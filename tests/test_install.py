#!/usr/bin/env python3
"""Tests for deploy/install.sh, in a sandbox: a temporary HOME and config folder, and stand-ins for `systemctl`,
`journalctl` and `claude` that record what they're asked. The stand-in systemctl starts the service the way systemd
does (the unit's ExecStart, with its EnvironmentFile), so the real server runs and is health-checked; nothing is
installed on this machine. The generated unit is also checked with the real `systemd-analyze verify`.

  python3 tests/test_install.py
"""
import json, os, shutil, socket, stat, subprocess, sys, tempfile, time, unittest, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INSTALL = os.path.join(ROOT, "deploy", "install.sh")

FAKE_SYSTEMCTL = r'''#!/usr/bin/env python3
"""Stand-in for `systemctl --user`: runs the unit's ExecStart with its EnvironmentFile, like systemd would."""
import json, os, re, shlex, signal, subprocess, sys, time
state = os.environ["FAKE_STATE"]
args = [a for a in sys.argv[1:] if a not in ("--user", "--quiet", "--no-pager")]
with open(os.path.join(state, "calls.log"), "a") as f:
    f.write(" ".join(args) + "\n")
unit = os.path.join(os.environ["XDG_CONFIG_HOME"], "systemd", "user", "llm-mcp.service")
pidf = os.path.join(state, "pid")

def alive():
    try:
        pid = int(open(pidf).read())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None

def start():
    text = open(unit).read()
    exec_start = re.search(r"^ExecStart=(.+)$", text, re.M).group(1)
    envfile = re.search(r"^EnvironmentFile=(.+)$", text, re.M).group(1)
    env = dict(os.environ)
    for line in open(envfile):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    log = open(os.path.join(state, "journal.log"), "a")
    p = subprocess.Popen(shlex.split(exec_start), env=env, stdout=log, stderr=log, start_new_session=True)
    open(pidf, "w").write(str(p.pid))

def stop():
    pid = alive()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            if not alive():
                break
            time.sleep(0.05)
    if os.path.exists(pidf):
        os.remove(pidf)

cmd = args[0] if args else ""
if cmd == "show-environment":
    sys.exit(0)
if cmd == "is-active":
    sys.exit(0 if alive() else 3)
if cmd in ("daemon-reload",):
    sys.exit(0)
if cmd == "enable" and "--now" in args:
    stop(); start(); sys.exit(0)
if cmd == "disable" and "--now" in args:
    stop(); sys.exit(0)
if cmd == "stop":
    stop(); sys.exit(0)
if cmd == "restart":
    stop(); start(); sys.exit(0)
if cmd == "status":
    print("active (running)" if alive() else "inactive"); sys.exit(0 if alive() else 3)
sys.exit(0)
'''


def read(path):
    with open(path) as f:
        return f.read()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Install(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="llm-mcp-install-")
        self.home = os.path.join(self.tmp, "home")
        self.conf = os.path.join(self.tmp, "config")
        self.state = os.path.join(self.tmp, "state")
        self.bin = os.path.join(self.tmp, "fakebin")
        for d in (self.home, self.conf, self.state, self.bin):
            os.makedirs(d)
        for name, body in [("systemctl", FAKE_SYSTEMCTL),
                           ("journalctl", "#!/bin/sh\ncat \"$FAKE_STATE/journal.log\" 2>/dev/null\n"),
                           ("claude", "#!/bin/sh\necho \"$@\" >> \"$FAKE_STATE/claude.log\"\n")]:
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        self.env = {**os.environ, "HOME": self.home, "XDG_CONFIG_HOME": self.conf, "FAKE_STATE": self.state,
                    "PATH": self.bin + os.pathsep + os.environ["PATH"], "LLM_MCP_TEST": ""}
        self.port = free_port()

    def tearDown(self):
        self.sh("uninstall", check=False)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sh(self, *args, check=True):
        r = subprocess.run(["bash", INSTALL, *args], env=self.env, capture_output=True, text=True, timeout=120)
        if check:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def health(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=3) as r:
            return json.load(r)

    def mcp(self, token, body):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp", json.dumps(body).encode(), {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_install_runs_a_healthy_authenticated_service(self):
        out = self.sh("install", "--port", str(self.port)).stdout
        cfg = os.path.join(self.conf, "llm-mcp")
        token = read(os.path.join(cfg, "token")).strip()
        self.assertGreater(len(token), 30)
        for f in ("token", "env"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(cfg, f)).st_mode), 0o600, f)  # secrets: owner only
        self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o700)
        unit = read(os.path.join(self.conf, "systemd", "user", "llm-mcp.service"))
        self.assertNotIn("@", unit.split("[Service]")[1].split("SyslogIdentifier")[0])  # every placeholder filled
        self.assertIn(f'ExecStart={shutil.which("python3", path=self.env["PATH"])} "{ROOT}/llm-mcp"', unit)  # quoted (spaces)
        self.assertIn(f"EnvironmentFile={cfg}/env", unit)
        self.assertEqual(os.readlink(os.path.join(self.home, ".local", "bin", "llm-mcp")), os.path.join(ROOT, "llm-mcp"))
        self.assertEqual(self.health()["status"], "ok")
        self.assertEqual(self.mcp("wrong", {"jsonrpc": "2.0", "id": 1, "method": "ping"}), 401)
        self.assertEqual(self.mcp(token, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}), 200)
        self.assertIn(f"http://127.0.0.1:{self.port}/mcp", out)
        self.assertNotIn(token, out)  # the token is not printed; the command reads it from the file
        self.assertIn("loginctl enable-linger", out)

    def test_reinstall_keeps_the_token_and_your_settings(self):
        self.sh("install", "--port", str(self.port))
        cfg = os.path.join(self.conf, "llm-mcp")
        token = read(os.path.join(cfg, "token"))
        with open(os.path.join(cfg, "env"), "a") as f:
            f.write("LLM_MCP_CACHE_MB=500\n")
        code = os.path.join(self.tmp, "code")
        os.makedirs(code)
        self.sh("install", "--allow", code)  # the port is remembered
        env = read(os.path.join(cfg, "env"))
        self.assertEqual(read(os.path.join(cfg, "token")), token)
        self.assertIn("LLM_MCP_CACHE_MB=500", env)  # your own line survived
        self.assertIn(f"LLM_MCP_ALLOW={code}", env)
        self.assertIn(f"LLM_MCP_HTTP={self.port}", env)
        self.assertEqual(env.count("LLM_MCP_HTTP="), 1)  # managed lines replaced, not duplicated
        self.assertEqual(self.health()["status"], "ok")
        self.sh("install", "--new-token")
        self.assertNotEqual(read(os.path.join(cfg, "token")), token)

    def test_register_with_claude_code(self):
        self.sh("install", "--port", str(self.port), "--register-claude")
        token = read(os.path.join(self.conf, "llm-mcp", "token")).strip()
        log = read(os.path.join(self.state, "claude.log"))
        self.assertIn(f"mcp add --scope user --transport http llm-tools http://127.0.0.1:{self.port}/mcp", log)
        self.assertIn(f"Authorization: Bearer {token}", log)

    def test_refuses_a_port_taken_by_another_program(self):
        busy = socket.socket()
        busy.bind(("127.0.0.1", self.port))
        busy.listen()
        try:
            r = self.sh("install", "--port", str(self.port), check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(f"port {self.port} is already in use", r.stderr)
        finally:
            busy.close()
        for bad in ("80", "abc", "70000"):
            self.assertIn("--port must be", self.sh("install", "--port", bad, check=False).stderr)

    def test_restart_status_logs_and_uninstall(self):
        self.sh("install", "--port", str(self.port))
        self.assertIn("restarted", self.sh("restart").stdout)
        time.sleep(1.5)
        self.assertEqual(self.health()["status"], "ok")
        self.assertIn("health:", self.sh("status").stdout)
        self.assertIn("ready on http://127.0.0.1", self.sh("logs").stdout)
        self.assertIn("kept", self.sh("uninstall").stdout)
        self.assertFalse(os.path.exists(os.path.join(self.conf, "systemd", "user", "llm-mcp.service")))
        self.assertTrue(os.path.exists(os.path.join(self.conf, "llm-mcp", "token")))
        with self.assertRaises(OSError):
            self.health()  # stopped
        self.sh("uninstall", "--purge")
        self.assertFalse(os.path.exists(os.path.join(self.conf, "llm-mcp")))

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze not available")
    def test_the_unit_passes_systemd_analyze(self):
        self.sh("install", "--port", str(self.port))
        unit = os.path.join(self.conf, "systemd", "user", "llm-mcp.service")
        r = subprocess.run(["systemd-analyze", "--user", "verify", unit], capture_output=True, text=True, timeout=60)
        problems = [l for l in (r.stdout + r.stderr).splitlines() if "llm-mcp.service" in l]
        self.assertEqual(problems, [], r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
