FROM node:22-bookworm-slim AS dashboard
WORKDIR /build/frontend
COPY frontend/package*.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# –––––––––––––––– BASE ––––––––––––––––
FROM python:3.12-slim-trixie AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN groupadd --system --gid 10001 app \
    && useradd --system \
         --uid 10001 \
         --gid app \
        --no-create-home \
        --shell /usr/sbin/nologin \
        app

EXPOSE 8000

# –––––––––––––––– DEPENDENCIES ––––––––––––––––
FROM base AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11.19 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# –––––––––––––––– DEV + DEV DEPENDENCIES ––––––––––––––––
FROM builder AS dev

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project

COPY --chown=app:app . .

COPY --from=dashboard --chown=app:app /build/app/static/dashboard/dist ./app/static/dashboard/dist

USER app:app

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]


# –––––––––––––––– PROD ––––––––––––––––
FROM base AS prod

COPY --from=builder /app/.venv /app/.venv
# The build context can contain owner-only files from a restrictive host umask.
COPY --chown=app:app app ./app
COPY --chown=app:app alembic.ini ./
COPY --chown=app:app migrations ./migrations

COPY --from=dashboard --chown=app:app /build/app/static/dashboard/dist ./app/static/dashboard/dist

USER app:app

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
