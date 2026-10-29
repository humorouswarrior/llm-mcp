#!/usr/bin/env python3
"""Scale and speed benchmark for llm-mcp, through its real transports (stdio and Streamable HTTP).

  python3 tests/bench_mcp.py               everything (model part needs `llm start`)
  python3 tests/bench_mcp.py --no-model    only what needs no model

Measures: start-up, protocol latency, cold/warm repository overview and search on repositories from 29 to 3,215
files, change detection, throughput (pipelined stdio, concurrent HTTP clients), server memory, the protocol's
overhead over calling the engine directly, large documents, and model tools (first vs repeated questions, and
against the command-line tools that start cold every time). Writes tests/results/bench-results.json.
"""
import argparse, json, os, statistics, subprocess, sys, tempfile, threading, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_mcp as t  # noqa: E402  (the Stdio client, fixtures, environment)

REPOS = [("lumen-ledger (fixture)", t.REPO), ("gguf-py", os.path.expanduser("~/llama.cpp/gguf-py")),
         ("this setup", os.path.dirname(t.PROJECTS)), ("llama.cpp", os.path.expanduser("~/llama.cpp"))]
QUERIES = ["memory allocation buffer", "parse command line arguments", "read file header", "error handling retry",
           "tokenizer vocabulary", "http server request handler", "quantization block size", "unit test fixture",
           "configuration environment variable", "thread pool worker", "cache eviction", "logging verbose output"]
GS_PDF, SPEEX_PDF = "/usr/share/doc/ghostscript/Ghostscript.pdf", "/usr/share/doc/speex/manual.pdf"


def rss_mb(pid):
    with open(f"/proc/{pid}/status") as f:
        return int(next(l for l in f if l.startswith("VmRSS")).split()[1]) // 1024


def timed(fn, *a, **kw):
    t0 = time.perf_counter()
    out = fn(*a, **kw)
    return (time.perf_counter() - t0) * 1000, out


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))], 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-model", action="store_true")
    a = ap.parse_args()
    R = {}

    # start-up and protocol latency
    starts = []
    for _ in range(5):
        t0 = time.perf_counter()
        s = t.Stdio()
        starts.append((time.perf_counter() - t0) * 1000)
        s.close()
    s = t.Stdio()
    pings = [timed(s.request, "ping")[0] for _ in range(200)]
    lists = [timed(s.request, "tools/list")[0] for _ in range(50)]
    R["startup_ms"] = {"median": round(statistics.median(starts), 1)}
    R["ping_ms"] = {"p50": pct(pings, 50), "p95": pct(pings, 95)}
    R["tools_list_ms"] = {"p50": pct(lists, 50)}
    print(f"start-up (spawn → initialized): {R['startup_ms']['median']} ms · ping p50 {R['ping_ms']['p50']} ms · tools/list p50 {R['tools_list_ms']['p50']} ms")

    # repositories: cold and warm
    R["repos"] = {}
    for name, path in REPOS:
        if not os.path.isdir(path):
            continue
        ov_cold, ov = timed(s.call, "codebase_overview", {"repo": path})
        o = ov["result"]["structuredContent"]
        ov_warm = [timed(s.call, "codebase_overview", {"repo": path})[0] for _ in range(10)]
        sc_cold, sr = timed(s.call, "codebase_search", {"repo": path, "query": QUERIES[0]})
        warm = [timed(s.call, "codebase_search", {"repo": path, "query": q})[0] for q in QUERIES * 3]
        time.sleep(1.1)  # past the re-check window: the next call checks every file for changes
        recheck = timed(s.call, "codebase_search", {"repo": path, "query": QUERIES[1]})[0]
        R["repos"][name] = {"files": o["files"], "lines": o["lines"], "code_sections": sr["result"]["structuredContent"]["chunks_searched"],
                            "overview_cold_ms": round(ov_cold), "overview_warm_ms": pct(ov_warm, 50),
                            "search_first_ms": round(sc_cold), "search_warm_p50_ms": pct(warm, 50), "search_warm_p95_ms": pct(warm, 95),
                            "search_with_change_check_ms": round(recheck), "server_rss_mb": rss_mb(s.p.pid)}
        r = R["repos"][name]
        print(f"{name:<24} {r['files']:>5} files {r['code_sections']:>6} sections · overview cold {r['overview_cold_ms']:>5} ms, warm "
              f"{r['overview_warm_ms']} ms · search first {r['search_first_ms']:>5} ms (index), warm p50 {r['search_warm_p50_ms']} / "
              f"p95 {r['search_warm_p95_ms']} ms · after change check {r['search_with_change_check_ms']} ms · RSS {r['server_rss_mb']} MB")

    # protocol overhead: the same warm search in-process vs through stdio
    big = REPOS[-1][1] if os.path.isdir(REPOS[-1][1]) else REPOS[1][1]
    import importlib.machinery, importlib.util
    ld = importlib.machinery.SourceFileLoader("cg2", os.path.join(t.PROJECTS, "codebase-guide", "codeguide"))
    sp = importlib.util.spec_from_loader("cg2", ld)
    cg = importlib.util.module_from_spec(sp)
    ld.exec_module(cg)
    repo = cg.scan(big)
    idx = cg.Index(repo)
    direct = [timed(idx.rank, q)[0] for q in QUERIES * 3]
    via = [timed(s.call, "codebase_search", {"repo": big, "query": q})[0] for q in QUERIES * 3]
    R["overhead"] = {"repo": os.path.basename(big), "direct_rank_p50_ms": pct(direct, 50), "via_mcp_p50_ms": pct(via, 50),
                     "overhead_p50_ms": round(pct(via, 50) - pct(direct, 50), 1)}
    print(f"protocol overhead on {R['overhead']['repo']}: engine {R['overhead']['direct_rank_p50_ms']} ms vs through MCP "
          f"{R['overhead']['via_mcp_p50_ms']} ms (p50) → {R['overhead']['overhead_p50_ms']} ms for JSON-RPC, snippets and rendering")

    # throughput: pipelined stdio
    n = 1000
    t0 = time.perf_counter()
    ids = [s.start_call("codebase_search", {"repo": big, "query": QUERIES[i % len(QUERIES)], "limit": 3}) for i in range(n)]
    for i in ids:
        assert not s.wait(i, 300)["result"]["isError"]
    secs = time.perf_counter() - t0
    R["throughput_stdio"] = {"calls": n, "seconds": round(secs, 2), "calls_per_s": round(n / secs), "repo": os.path.basename(big),
                             "server_rss_mb": rss_mb(s.p.pid)}
    print(f"stdio: {n} pipelined searches on {os.path.basename(big)} in {secs:.1f} s = {n / secs:.0f} calls/s · RSS {rss_mb(s.p.pid)} MB")

    # LRU: more repositories than the cache holds
    extra = [t.code_fixtures.build_repo(tempfile.mkdtemp(dir=t.TMP), git=False) for _ in range(8)]
    for p in extra:
        s.call("codebase_search", {"repo": p, "query": "settle_up"})
    st = s.call("llm_status")["result"]["structuredContent"]
    R["lru"] = {"repos_opened": len(extra) + len(REPOS), "kept": len(st["cached"]["repositories"]),
                "evicted": st["server_stats"]["cache"].get("repo_evicted", 0), "server_rss_mb": rss_mb(s.p.pid)}
    print(f"cache: opened {R['lru']['repos_opened']} repositories, kept {R['lru']['kept']}, evicted {R['lru']['evicted']} · RSS {R['lru']['server_rss_mb']} MB")

    # documents
    R["documents"] = {}
    for name, pdf in [("Speex manual", SPEEX_PDF), ("Ghostscript manual", GS_PDF)]:
        if os.path.exists(pdf):
            cold, r1 = timed(s.call, "documents_read", {"paths": [pdf], "pages": "10-12"})
            warm = [timed(s.call, "documents_read", {"paths": [pdf], "pages": f"{k}"})[0] for k in range(1, 21)]
            pages = r1["result"]["structuredContent"]["documents"][0]["pages"]
            R["documents"][name] = {"pages": pages, "first_read_ms": round(cold), "warm_p50_ms": pct(warm, 50)}
            print(f"documents_read {name} ({pages} pages): first {cold:.0f} ms (text extraction is cached on disk by docchat), warm p50 {pct(warm, 50)} ms")
    s.close()

    # HTTP: many clients at once
    port = t.free_port()
    p = subprocess.Popen([sys.executable, t.SERVER, "--http", str(port)], env=t.ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    url = f"http://127.0.0.1:{port}/mcp"

    def post(body, sid=None):
        req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json",
                                     "Accept": "application/json, text/event-stream", **({"Mcp-Session-Id": sid} if sid else {})})
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.headers.get("Mcp-Session-Id"), r.read()
    sids = [post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                              "clientInfo": {"name": "b", "version": "1"}}})[0] for _ in range(8)]
    post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "codebase_search", "arguments": {"repo": big, "query": "warm"}}}, sids[0])
    lat, errs = [], []

    def client(sid):
        for j in range(60):
            t0 = time.perf_counter()
            _, out = post({"jsonrpc": "2.0", "id": j, "method": "tools/call", "params": {"name": "codebase_search", "arguments": {
                "repo": big, "query": QUERIES[j % len(QUERIES)], "limit": 3}}}, sid)
            lat.append((time.perf_counter() - t0) * 1000)
            if b'"isError": false' not in out and b'"isError":false' not in out:
                errs.append(out[:200])
    t0 = time.perf_counter()
    ths = [threading.Thread(target=client, args=(sid,)) for sid in sids]
    [th.start() for th in ths]
    [th.join() for th in ths]
    secs = time.perf_counter() - t0
    R["throughput_http"] = {"clients": len(sids), "calls": len(lat), "errors": len(errs), "seconds": round(secs, 2),
                            "calls_per_s": round(len(lat) / secs), "latency_p50_ms": pct(lat, 50), "latency_p95_ms": pct(lat, 95),
                            "server_rss_mb": rss_mb(p.pid)}
    h = R["throughput_http"]
    print(f"HTTP: {h['clients']} clients × 60 searches: {h['calls_per_s']} calls/s, p50 {h['latency_p50_ms']} ms, p95 {h['latency_p95_ms']} ms, "
          f"{h['errors']} errors · RSS {h['server_rss_mb']} MB")
    p.terminate()
    p.wait()

    # model tools
    if not a.no_model and t.llm_up():
        R["model"] = {}
        s = t.Stdio()
        gg = os.path.expanduser("~/llama.cpp/gguf-py")
        qs = ["How does GGUFReader read tensor data without loading the whole file?", "Which class writes GGUF files?",
              "Where is the GGUF magic number defined?"]
        times = [timed(s.call, "codebase_ask", {"repo": gg, "question": q})[0] / 1000 for q in qs]
        env = {**os.environ, "CODEGUIDE_CACHE": t.ENV["CODEGUIDE_CACHE"]}
        cli = []
        for q in qs:
            t0 = time.perf_counter()
            subprocess.run([sys.executable, os.path.join(t.PROJECTS, "codebase-guide", "codeguide"), "ask", gg, q], capture_output=True, env=env)
            cli.append(time.perf_counter() - t0)
        R["model"]["codebase_ask_gguf_s"] = {"mcp": [round(x, 1) for x in times], "cli": [round(x, 1) for x in cli]}
        print(f"codebase_ask on gguf-py: through MCP {[round(x, 1) for x in times]} s · codeguide CLI {[round(x, 1) for x in cli]} s")
        if os.path.isdir(os.path.expanduser("~/llama.cpp")):
            lt = [timed(s.call, "codebase_ask", {"repo": os.path.expanduser("~/llama.cpp"), "question": q})[0] / 1000
                  for q in ["Where is the Vulkan backend's buffer allocated?", "Which function loads a model from a file?"]]
            t0 = time.perf_counter()
            subprocess.run([sys.executable, os.path.join(t.PROJECTS, "codebase-guide", "codeguide"), "ask", os.path.expanduser("~/llama.cpp"),
                            "Which function loads a model from a file?"], capture_output=True, env=env)
            R["model"]["codebase_ask_llamacpp_s"] = {"mcp": [round(x, 1) for x in lt], "cli_once": round(time.perf_counter() - t0, 1)}
            print(f"codebase_ask on llama.cpp: through MCP {[round(x, 1) for x in lt]} s (index built once) · CLI {R['model']['codebase_ask_llamacpp_s']['cli_once']} s")
        if os.path.exists(SPEEX_PDF):
            dq = ["What sampling rates does Speex support?", "What is the bit-rate in narrowband mode at quality 8?", "Who wrote Speex?"]
            dt = [timed(s.call, "documents_ask", {"paths": [SPEEX_PDF], "question": q})[0] / 1000 for q in dq]
            R["model"]["documents_ask_speex_s"] = [round(x, 1) for x in dt]
            print(f"documents_ask on the Speex manual (65 pages): {[round(x, 1) for x in dt]} s (first reads the whole manual)")
        s.close()

    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    with open(os.path.join(HERE, "results", "bench-results.json"), "w") as f:
        json.dump(R, f, indent=1)
    print(f"saved {os.path.join(HERE, 'results', 'bench-results.json')}")


if __name__ == "__main__":
    try:
        main()
    finally:
        import shutil
        shutil.rmtree(t.TMP, ignore_errors=True)
