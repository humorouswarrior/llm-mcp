# syntax=docker/dockerfile:1
# llm-mcp in a container. Build from the projects/ folder (the tools it wraps live next to it):
#   docker compose -f mcp-server/deploy/compose.yaml up -d --build      (see DEPLOY.md)
# llama-server stays on the host (it owns the GPU); the container reaches it over the host network.
FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/humorouswarrior/llm-mcp" \
      org.opencontainers.image.description="llm-mcp: MCP server for local LLM tools, with mTLS, an authorization policy and a hash-chained audit log" \
      org.opencontainers.image.licenses="MIT"

# git: codebase tools and commit messages · poppler-utils: PDFs · tesseract: scanned PDFs
# APT_OPTS: extra apt options for awkward networks, e.g. --build-arg APT_OPTS="-o Acquire::ForceIPv4=true"
ARG APT_OPTS=""
# upgrade first: the base image can lag behind Debian's security fixes (CI scans the result with Trivy)
RUN apt-get -o Acquire::Retries=5 $APT_OPTS update \
 && apt-get -o Acquire::Retries=5 $APT_OPTS upgrade -y --no-install-recommends \
 && apt-get -o Acquire::Retries=5 $APT_OPTS install -y --no-install-recommends git poppler-utils tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system safe.directory '*'

# the server finds its tools next to itself: /opt/llm-tools/<project>/<tool>
COPY codebase-guide/codeguide     /opt/llm-tools/codebase-guide/codeguide
COPY doc-chat/docchat             /opt/llm-tools/doc-chat/docchat
COPY query-builder/qbuild         /opt/llm-tools/query-builder/qbuild
COPY commit-writer/git-ai-commit  /opt/llm-tools/commit-writer/git-ai-commit
COPY mcp-server/llm-mcp           /opt/llm-tools/mcp-server/llm-mcp
COPY mcp-server/playground        /opt/llm-tools/mcp-server/playground

# Run as your own user, with HOME at the same path as on the host, so "~/code/x" means the same thing inside and
# outside. The cache and data folders are created here, owned by that user, so named volumes start with the right owner.
ARG UID=1000
ARG GID=1000
ARG HOME_DIR=/home/app
RUN mkdir -p "$HOME_DIR/.cache" "$HOME_DIR/.local/share/llm-mcp" \
 && chown -R "$UID:$GID" "$HOME_DIR" \
 && python3 /opt/llm-tools/mcp-server/llm-mcp --list-tools > /dev/null
ENV HOME=$HOME_DIR LLM_MCP_HTTP=8767 LLM_MCP_HOST=127.0.0.1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER $UID:$GID

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import os, sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ['LLM_MCP_HTTP'], timeout=4).status != 200)"
STOPSIGNAL SIGTERM
ENTRYPOINT ["python3", "/opt/llm-tools/mcp-server/llm-mcp"]
