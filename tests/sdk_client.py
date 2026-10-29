"""Interoperability check with the official MCP Python SDK (run under a Python that has `mcp` installed).

  sdk_client.py stdio SERVER_CMD... -- REPO        connect over stdio
  sdk_client.py http URL -- REPO                    connect over Streamable HTTP
Prints one JSON line with what was observed; test_mcp.py runs it and checks the line.
"""
import asyncio, json, sys, time

from mcp import Client, StdioServerParameters


async def run(target, repo, with_model):
    out = {}
    progress = []
    async with Client(target, read_timeout_seconds=600) as c:
        t0 = time.time()
        tools = await c.list_tools()
        out["tools"] = sorted(t.name for t in tools.tools)
        out["list_ms"] = round((time.time() - t0) * 1000, 1)
        r = await c.call_tool("codebase_overview", {"repo": repo})
        out["overview_error"] = r.is_error
        out["overview_files"] = (r.structured_content or {}).get("files")
        r = await c.call_tool("codebase_search", {"repo": repo, "query": "MAX_SYNC_RETRIES", "limit": 3})
        out["search_top"] = (r.structured_content or {}).get("results", [{}])[0].get("file")
        r = await c.call_tool("codebase_search", {"repo": repo, "nonsense": 1})
        out["bad_args_error"] = r.is_error
        out["bad_args_text"] = r.content[0].text
        if with_model:
            async def on_progress(p, total, msg):
                progress.append(msg)
            r = await c.call_tool("codebase_ask", {"repo": repo, "question": "How many times does the sync worker retry before giving up?"},
                                  progress_callback=on_progress)
            sc = r.structured_content or {}
            out["ask"] = {"error": r.is_error, "found": sc.get("found"), "verified": sc.get("verified"), "answer": sc.get("answer", "")[:300]}
            out["progress_messages"] = len(progress)
    return out


def main():
    mode = sys.argv[1]
    sep = sys.argv.index("--")
    rest, repo = sys.argv[2:sep], sys.argv[sep + 1]
    with_model = "--model" in sys.argv[sep + 2:]
    import os
    env = {k: v for k, v in os.environ.items() if k.startswith(("LLM_MCP_", "CODEGUIDE_", "DOCCHAT_", "LLM_"))}
    if mode == "stdio":
        target = StdioServerParameters(command=rest[0], args=rest[1:], env=env)
    elif os.environ.get("LLM_MCP_CLIENT_TOKEN"):  # a deployed server: send its bearer token
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {os.environ['LLM_MCP_CLIENT_TOKEN']}"})
        target = streamable_http_client(rest[0], http_client=http)
    else:
        target = rest[0]
    print(json.dumps(asyncio.run(run(target, repo, with_model))))


if __name__ == "__main__":
    main()
