# Local development and Linux verification image.
FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.lock ./
RUN --mount=type=secret,id=pip_ca,required=false \
    if [ -f /run/secrets/pip_ca ]; then \
      cat /etc/ssl/certs/ca-certificates.crt /run/secrets/pip_ca > /tmp/pip-ca-bundle.crt && \
      export PIP_CERT=/tmp/pip-ca-bundle.crt; \
    fi && \
    pip install --no-cache-dir -r requirements.lock && \
    rm -f /tmp/pip-ca-bundle.crt
COPY pyproject.toml alembic.ini ./
COPY apps/ ./apps/
COPY packages/ ./packages/
COPY fixtures/ ./fixtures/
COPY migrations/ ./migrations/
COPY scripts/ ./scripts/
COPY tests/ ./tests/
CMD ["python", "-m", "uvicorn", "apps.gateway.main:app", "--host", "127.0.0.1", "--port", "8000", "--no-access-log"]
