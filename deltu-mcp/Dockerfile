FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY requirements.runtime.txt ./
RUN --mount=type=secret,id=pip_ca,target=/etc/ssl/certs/ca-certificates.crt node --version && pip install --no-cache-dir -r requirements.runtime.txt
COPY pyproject.toml ./
COPY src ./src
RUN --mount=type=secret,id=pip_ca,target=/etc/ssl/certs/ca-certificates.crt pip install --no-cache-dir --no-deps . \
 && useradd --system --uid 10001 --no-create-home mcp \
 && install -d -m 700 -o mcp -g mcp /var/lib/mcp/deltu
USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DELTU_MCP_HOST=0.0.0.0 DELTU_MCP_PORT=8000 DELTU_MCP_DATA_DIR=/var/lib/mcp/deltu
EXPOSE 8000
CMD ["deltu-mcp", "http"]
