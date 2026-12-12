# One image for every process: the API, the relay, the workers, migrations and demo traffic.
# Base images are pinned by digest; the digests are of multi-architecture indexes, so
# the same file builds on x86-64 and on ARM.

FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
COPY --from=uv /uv /usr/local/bin/uv
# The base image's Python, which its digest pins, instead of the uv-managed interpreter
# that pyproject.toml asks for on development machines.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system
WORKDIR /app
# Dependencies first, so that a code change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md alembic.ini ./
COPY src ./src
COPY migrations ./migrations
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin veriledger
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY --from=build /app/alembic.ini ./
COPY --from=build /app/migrations ./migrations
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER veriledger
EXPOSE 8000
CMD ["uvicorn", "veriledger.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
