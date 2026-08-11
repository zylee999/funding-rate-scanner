FROM python:3.11-slim

WORKDIR /app

# Install system deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && \
    pip install --no-cache-dir aiohttp

# Copy app
COPY *.py ./
COPY templates/ ./templates/
COPY start.sh scan.sh ./
RUN chmod +x start.sh scan.sh

# Health check
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8080/health || exit 1

EXPOSE 8080

# Start: run initial scan then start server
CMD ["sh", "-c", "./scan.sh && python3 server.py"]
