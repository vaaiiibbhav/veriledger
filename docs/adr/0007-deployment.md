# ADR-0007: A public, read-only demo on one small VM

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

VeriLedger has only run on a developer's machine. A live link lets someone see it work without installing anything. The API cannot be that link: any write key can move money between any two accounts, any read key sees every flag ([ADR-0005](0005-authentication-and-audit.md)), and there is no rate limiting. The budget is zero.

## Decision

- **One VM, one compose file.** `compose.prod.yaml` runs PostgreSQL, Redis, a one-off migration job, the API, the relay, the posting and risk workers, a demo traffic generator, Caddy and a backup job. Every VeriLedger process runs from one image built from the repository. Base images are pinned by the digest of their multi-architecture index, so the same files build on x86-64 and ARM.
- **Only a read-only page is public.** Caddy terminates HTTPS, with certificates from Let's Encrypt. It forwards only `/demo/*`, `/docs`, `/openapi.json` and `/health`, and answers everything else with 404. `/v1`, `/metrics` and `/ready` are reachable only on the compose network, and PostgreSQL and Redis publish no ports. Caddy's ports 80 and 443 are the only exception to the rule that compose ports bind to 127.0.0.1, which still holds for `compose.yaml`.
- **The demo page shows real postings of synthetic traffic.**
  - A generator submits a small payment to the real API every two minutes, as the client `demo`. About one round in fourteen repeats a payout and one in twenty overdraws a wallet, so flags and rejections appear.
  - `GET /demo/activity` reads that client's latest 25 payments, with their journal lines and flags, as the app role. It reads the database at most once every 5 seconds, however many visitors there are.
  - The page inserts every value as text, under a content security policy that allows only its own script and stylesheet.
  - The router exists only when `VERILEDGER_DEMO_CLIENT_ID` is set, and it is not in the API schema.
- **Least privilege holds in production.**
  - Only the migration and backup jobs get the admin login. The migration job's service also runs the operator CLI, by hand, to create the demo client's key.
  - Every other VeriLedger container runs as uid 10001, with a read-only root filesystem, no Linux capabilities and `no-new-privileges`.
  - Secrets are generated on the server and stay in its `.env.prod`.
- **The test database is a development artefact.** Its init script (`docker/postgres/initdb/20-test-database.sh`) is mounted by `compose.yaml` only.
- **Backups:** a custom-format `pg_dump` when the stack starts and every 24 hours after, kept for seven days in a volume. `pg_restore --create` brings back the database's grants and the app role's per-database timeouts as well as the data.

## Options considered

| Option | For | Against |
|---|---|---|
| Oracle Cloud Always Free ARM VM (chosen) | Enough memory for the whole stack, no cost, a real Linux host to run | ARM capacity is often unavailable; Oracle may reclaim an idle VM |
| A free PaaS tier | No server to run | Sleeps when idle, has no long-running workers, or needs a second provider for Redis |
| Expose the API with a public demo key | Visitors could try the API | Anyone could drain or flood the demo; needs per-account authorisation and rate limits first |

## Consequences

- The demo shows the system running end to end. It is not a load test, and nothing on it is measured.
- One VM is a single point of failure. Rebuilding it is one command plus a restore.
- For about two days after the first start, the velocity rule flags most payouts, because the wallets are new and have no history to compare with (README, Limits).
- The data only grows. At one payment every two minutes this is small, but nothing prunes it.
- Oracle may reclaim a VM whose CPU, network and memory use all stay under 20% for seven days. This demo will be that quiet, and no load is faked to prevent it.
- CI builds the image on x86-64 and ARM, and runs the first-install steps of the runbook against the production stack: the public paths answer, the others return 404, the app containers run as non-root, and the first demo payment posts.
- Two checks were run by hand before release, not in CI. Redis and then PostgreSQL were restarted during a burst of payments, after which no payment was missing, stored twice or left unposted, and no event was left open or dead-lettered. A backup was restored over a dropped database, after which the row counts, the balances, the grants, the role settings and the schema objects matched the original.
