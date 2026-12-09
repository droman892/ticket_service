# The API as a container image. Configuration comes from environment
# variables at run time (see .env.example). Nothing secret is baked in.
#
#   docker build -t ticket-service .
#   docker run --env-file .env.docker -p 8000:8000 ticket-service
#
# Migrations and the first admin are one-off commands in the same image:
#
#   docker run --env-file .env.docker ticket-service python -m alembic upgrade head
#   docker run -it --env-file .env.docker ticket-service python -m src.cli create-admin --username admin --email you@example.com

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, in their own layer, so a code change doesn't reinstall
# them. pyproject.toml declares no packages, so this installs only the
# runtime dependencies (not the dev ones). README and LICENSE are copied
# because the project metadata names them.
COPY pyproject.toml README.md LICENSE ./
RUN pip install .

COPY alembic.ini ./
COPY alembic ./alembic
COPY src ./src

# A fixed, unprivileged user. If the app were compromised, it could not
# modify its own code or anything else root owns in the image.
RUN useradd --system --uid 10001 --no-create-home app
USER app

EXPOSE 8000

# Uses the app's own /health (database included), on the same port as the
# server. The standard library keeps curl out of the image.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=4).status == 200 else 1)"]

# Plain HTTP inside the container. TLS ends at the reverse proxy in front of
# it (see docs/security.md). A hosting platform such as Render picks the port
# and passes it in PORT, so the server listens there and falls back to 8000.
# The shell expands the variable, and exec replaces the shell with Uvicorn,
# so a stop signal reaches the server directly.
CMD ["sh", "-c", "exec uvicorn src.main:app --host 0.0.0.0 --port \"${PORT:-8000}\""]
