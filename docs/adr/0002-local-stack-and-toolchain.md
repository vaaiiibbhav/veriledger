# ADR-0002: Local stack and toolchain

**Status:** Accepted
**Date:** 2026-11-28
**Deciders:** Vaibhav Verma

## Context
M0 must give a solo developer on Windows 11 and a Linux CI runner the same reproducible foundation, without infrastructure that later milestones do not yet need. Measured on the development machine on 2026-11-28:
- Python 3.14.5 and 3.11 on PATH, plus an Anaconda 3.13.9 install.
- uv 0.13.10 (installed for M0); Docker 29.6.2 with Compose v5.3.1.
- Git `core.autocrlf=true` system-wide; the shell is Windows PowerShell 5.1.

## Decision

| Area | Choice | Why |
|---|---|---|
| Python | 3.13, uv-managed only (`python-preference = "only-managed"`), `requires-python = ">=3.13,<3.14"` | One interpreter build everywhere; a system or Anaconda install cannot change underneath the venv |
| Dependencies | uv with `uv.lock` committed. CI runs `uv sync --locked` | Lockfile-native and fast; a stale lock fails CI |
| Runtime libraries | fastapi, uvicorn, sqlalchemy 2.x, alembic, psycopg[binary] 3.x. Exact versions live in `uv.lock` | Alembic needs SQLAlchemy. psycopg 3 is the only Postgres driver (LangGraph's checkpointer uses it too) |
| Dev libraries | pytest, httpx2 (Starlette 1.10's TestClient deprecates httpx in its favour), ruff, mypy | ruff replaces black, isort and flake8. FastAPI 0.165 itself pulls in `opentelemetry-api` (verified with `uv tree --invert`) |
| Execution model | Synchronous SQLAlchemy and sync FastAPI endpoints | Simpler code, tests, Alembic and thread-based concurrency tests. Revisit only if a benchmark shows threadpool limits |
| Config | Stdlib `os.environ`, fail fast, no defaults for secrets. The URL is held as a SQLAlchemy `URL`, which masks the password in `repr`/`str` | Two variables do not justify pydantic-settings |
| Postgres | `postgres:17.12-trixie`, initialised with the builtin `C.UTF-8` collation | Index order cannot change when the image's glibc does. pgvector arrives at M5 through the matching pgvector image |
| Redis | `redis:8.10.3-trixie`, healthchecked, with no client code until M2 | Requested for the M0 stack. The newest minor (8.12.0) is skipped |
| Roles | `veriledger_admin` (superuser: migrations, init) and `veriledger_app` (runtime: NOSUPERUSER, owns nothing, CONNECT only for now) | Amendment C6: invariants enforced by triggers must not be bypassable from runtime code |
| Stack definition | `compose.yaml` is the only definition, used in dev and in CI. No testcontainers, no GitHub service containers | One place for image tags; CI tests the compose file itself |
| Network exposure | All published ports bound to `127.0.0.1` | Docker publishes on every interface by default |
| API process | Runs on the host via `uvicorn --factory` in M0; no Dockerfile until workers exist (M2) | Nothing to deploy yet |
| Quality gates | ruff (`E,W,F,I,B,UP,S,SIM,RUF,DTZ,T20,PT,N`), `ruff format`, mypy strict on src, tests and migrations, pytest with warnings as errors, gitleaks over full history | Defects caught before review; `DTZ` forbids naive datetimes |
| Line endings | `.gitattributes`: `* text=auto eol=lf` | `autocrlf=true` would otherwise give the Postgres init script CRLF endings and break it in the container |

## Options Considered

### Option A: async stack (asyncpg or async psycopg, async endpoints)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Higher: event loops in tests, async Alembic env, async session lifetimes |
| Benefit at this scale | Not measured, and probably none |

### Option B: sync stack (chosen)
| Dimension | Assessment |
|-----------|------------|
| Complexity | Low |
| Cost | One threadpool worker per in-flight request |

### Option C: GitHub service containers or testcontainers in CI
Rejected: a second or third definition of the same database that can drift from `compose.yaml`.

## Trade-off Analysis
Every choice here favours one obvious way of doing each thing over flexibility the project has not needed yet. The two real costs are the sync threadpool ceiling and the slower CI job from running Compose, and both are acceptable at demo scale.

## Consequences
- Easier: reproducing CI locally; reasoning about which role a connection uses.
- Harder: the init script runs only on an empty volume, so role changes need `docker compose down -v`. That deletes local data.
- Revisit: the sync stack if a benchmark shows threadpool saturation; image tags at each milestone gate (Dependabot covers `uv` and GitHub Actions only).

## Action Items
1. [ ] At each gate, bump image tags by hand and re-run the full check list.
2. [ ] At M1, grant `veriledger_app` per-table privileges inside the migrations that create the tables.
