FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Create non-root user (UID 1000 matches default ubuntu user on Linux VPS)
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser

# Install Python dependencies first for better Docker layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source and helper scripts
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser scripts ./scripts

# Directory for persistent multi-tenant SQLite volume (master.db & tenants/)
RUN mkdir -p /app/data/tenants && chown -R appuser:appuser /app/data

USER appuser

EXPOSE 8000

CMD ["python", "-m", "app.main"]
