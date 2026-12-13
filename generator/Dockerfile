FROM python:3.12-alpine AS base

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── Test stage ──────────────────────────────────────────────
# Runs the full test suite. The production stage depends on
# this via COPY --from, so a test failure breaks the build.
FROM base AS test

COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY generate.py shortlinks_server.py access.py branding.py ./
COPY templates/ templates/
COPY tests/ tests/
ENV PYTHONPATH=/app
RUN python -m pytest tests/ -v && touch /tmp/.tests-passed

# ── Production stage ────────────────────────────────────────
FROM base AS production

# Shown in the index footer and on the sign-in page; CI passes
# `git describe --tags` (e.g. 1.1-52-g7ebf279), local builds say "dev"
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION

# su-exec: lightweight tool to drop from root to appuser after fixing volume ownership
RUN apk add --no-cache su-exec

# Create a non-root user. Fixed uid/gid 1000 matches the usual first user on a
# Linux host, so files the generator writes stay editable there.
RUN addgroup -S -g 1000 appgroup && adduser -S -u 1000 -G appgroup appuser

# Force the test stage to run before this image can be built
COPY --from=test /tmp/.tests-passed /tmp/.test-sentinel

COPY generate.py .
COPY shortlinks_server.py .
COPY access.py .
COPY branding.py .
COPY templates/ templates/
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

# Clean up test sentinel
RUN rm -rf /tmp/.test-sentinel

# Entrypoint runs as root to fix /content ownership, then drops to appuser
ENTRYPOINT ["./entrypoint.sh"]
