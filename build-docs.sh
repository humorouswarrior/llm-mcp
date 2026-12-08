#!/usr/bin/env bash
# Assemble the docs site source from the repository's Markdown (used by CI and for local previews):
#   ./build-docs.sh && mkdocs serve
set -euo pipefail
REPO_URL="https://github.com/humorouswarrior/llm-mcp/blob/main"
rm -rf site_src && mkdir -p site_src
cp README.md site_src/index.md
cp HOW-TO-USE.md HOW-IT-WORKS.md DEPLOY.md SECURITY.md site_src/
cp -r assets site_src/
# links to other pages stay relative; links to source files (tests/, deploy/, …) point at GitHub
python3 - "$REPO_URL" site_src/*.md <<'PY'
import re, sys
url, files = sys.argv[1], sys.argv[2:]
pages = {"README.md": "index.md", "HOW-TO-USE.md": "HOW-TO-USE.md", "HOW-IT-WORKS.md": "HOW-IT-WORKS.md",
         "DEPLOY.md": "DEPLOY.md", "SECURITY.md": "SECURITY.md"}
def fix(m):
    text, target = m.group(1), m.group(2)
    if re.match(r"^(https?:|mailto:|#|assets/)", target):
        return m.group(0)
    path, _, anchor = target.partition("#")
    if path in pages:
        return f"[{text}]({pages[path]}{'#' + anchor if anchor else ''})"
    return f"[{text}]({url}/{target})"
for f in files:
    s = open(f).read()
    open(f, "w").write(re.sub(r"\[([^\]]*)\]\(([^)\s]+)\)", fix, s))
PY
