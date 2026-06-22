# Read-only MCP wrapper over the euenergy.live day-ahead price API → streamable HTTP at :3000/mcp.
FROM python:3.14-slim
# All prices/timestamps are UTC on the wire, so no TZ is required for correctness.
# tzdata ships so an operator-set TZ (for readable logs) resolves if desired.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
EXPOSE 3000
CMD ["python", "server.py"]
