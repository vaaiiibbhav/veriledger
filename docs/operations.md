# Running VeriLedger

## Prerequisites

- [uv](https://docs.astral.sh/uv/). It installs the pinned Python (3.13) itself.
- Docker with Compose v2.

## Local setup

Copy `.env.example` to `.env` and replace every `change-me-*` password, using the same values inside the two database URLs. Then, one command per line (these also work in Windows PowerShell 5.1):

```
docker compose up -d --wait
uv sync --locked
uv run --env-file .env alembic upgrade head
uv run --env-file .env pytest
```

Run each of these in its own terminal:

```
uv run --env-file .env uvicorn veriledger.app:create_app --factory --host 127.0.0.1 --port 8000
uv run --env-file .env python -m veriledger.events relay
uv run --env-file .env python -m veriledger.events posting
uv run --env-file .env python -m veriledger.risk
uv run --env-file .env python -m veriledger.reconciliation worker
```

Create two accounts and an API key. Each command prints the new id or token. The token is shown only once.

```
uv run --env-file .env python -m veriledger.ops create-account --code CASH --name Cash --type ASSET --currency INR
uv run --env-file .env python -m veriledger.ops create-account --code WALLET-1 --name "Wallet 1" --type LIABILITY --currency INR
uv run --env-file .env python -m veriledger.ops create-key --client-id demo --scope read --scope transactions:write
```

Deposit 500.00 in PowerShell, with your own ids and token:

```
$headers = @{ Authorization = "Bearer <token>"; "Idempotency-Key" = "deposit-1" }
$body = @{ external_ref = "deposit-1"; kind = "PAYMENT"; debit_account_id = "<cash id>"; credit_account_id = "<wallet id>"; amount_minor = 50000; currency = "INR" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/transactions -Headers $headers -ContentType application/json -Body $body
```

To see a flag, pay the same payee the same amount twice. Once the deposit has posted, send two payouts, then read the flags:

```
foreach ($n in 1, 2) {
  $headers = @{ Authorization = "Bearer <token>"; "Idempotency-Key" = "payout-$n" }
  $body = @{ external_ref = "payout-$n"; kind = "PAYOUT"; debit_account_id = "<wallet id>"; credit_account_id = "<cash id>"; amount_minor = 1500; currency = "INR"; counterparty_ref = "vendor-7" } | ConvertTo-Json
  Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/transactions -Headers $headers -ContentType application/json -Body $body
}
(Invoke-RestMethod -Uri http://127.0.0.1:8000/v1/risk/signals -Headers @{ Authorization = "Bearer <token>" }).signals
```

## Settlement

A payment that touches an account held at a bank waits in `AWAITING_SETTLEMENT` until the bank's file confirms it ([ADR-0008](adr/0008-settlement-and-reconciliation.md)). Open the bank account with `--settles-externally`, open `EXPENSE` accounts for its fees and for differences that people approve, and set the bank's terms: how far a received amount may fall short as a fee, how many days the bank may take, and where differences go.

```
uv run --env-file .env python -m veriledger.ops create-account --code BANK --name Bank --type ASSET --currency INR --allow-negative --settles-externally
uv run --env-file .env python -m veriledger.ops create-account --code BANK-FEES --name "Bank fees" --type EXPENSE --currency INR --allow-negative
uv run --env-file .env python -m veriledger.ops create-account --code BANK-DIFFERENCES --name "Bank differences" --type EXPENSE --currency INR --allow-negative
uv run --env-file .env python -m veriledger.ops set-settlement-terms --account BANK --fee-account BANK-FEES --fee-tolerance-minor 500 --settle-within-days 2 --difference-account BANK-DIFFERENCES
```

`--difference-account` is optional. Without it, no approval that would post a difference goes through. Setting terms replaces them whole, so leaving it out of a later command removes it.

A file is CSV with the header `bank_ref,our_reference,type,amount,currency`. `type` is `CR` for money in and `DR` for money out, `amount` has at most two decimal places, and `our_reference` is the payment id when the bank has it. Import it with the bank's batch reference and value date; the reconciliation worker then matches it. Files of one account must arrive in value-date order, and importing the same file again does nothing.

```
uv run --env-file .env python -m veriledger.reconciliation import --account BANK --batch-ref 2026-12-10-001 --value-date 2026-12-10 settlement.csv
uv run --env-file .env python -m veriledger.reconciliation exceptions --batch <batch id>
```

`exceptions` prints one JSON object per line: the kind, the bank line and the payment it concerns.

## Cases

Every risk flag and settlement exception opens a case ([ADR-0009](adr/0009-cases-and-decisions.md)), decided over the API ([api](api.md#deciding-a-case)). An outcome that moves money needs a second client to approve it, so create a key for each person, with the case scopes:

```
uv run --env-file .env python -m veriledger.ops create-key --client-id ops-asha --scope cases:read --scope cases:write
uv run --env-file .env python -m veriledger.ops create-key --client-id ops-ravi --scope cases:read --scope cases:write
```

Two keys of the same client count as one person. A decided case is final: nothing reopens it.

## Operator CLI

`python -m veriledger.ops` is run by hand and never imported by the API or the workers.

| Command | Login |
|---|---|
| `create-account` | app |
| `create-key --client-id <id> --scope <scope>...` | admin |
| `revoke-key --key-id <id>` (the middle part of the token) | admin |
| `set-threshold --rule <code> --set <name>=<value>` | admin |
| `set-settlement-terms --account <code> --fee-account <code> --fee-tolerance-minor <n> --settle-within-days <n> [--difference-account <code>]` | admin |

A threshold change is audited, and every flag keeps the thresholds that raised it:

```
uv run --env-file .env python -m veriledger.ops set-threshold --rule VELOCITY_SPIKE --set min_count=8
```

## Database roles

| Role | Used by | Can |
|---|---|---|
| `veriledger_admin` | Alembic, the init scripts, the operator CLI's key, threshold and settlement-terms commands (and tests, on the test database only) | everything (superuser) |
| `veriledger_app` | API and workers, the operator CLI's account command, settlement imports | only what each migration grants. Not a superuser, owns nothing, cannot run DDL or disable triggers. Its sessions have lock, statement and idle timeouts |

The init scripts in `docker/postgres/initdb/` run only when the data volume is empty: `10-app-role.sh` everywhere, `20-test-database.sh` in development and CI only. `docker compose down -v` resets it, deleting all local data.

## Checks (all run in CI)

```
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run --env-file .env alembic check
uv run --env-file .env pytest
```

CI also sets `VERILEDGER_PROPERTY_PROFILE=ci`, which gives the property suite its full budget.

Tests rebuild the `veriledger_test` database from nothing on every run, and use and flush Redis database 15. Some start real API and worker processes, and kill some of them on purpose. Downgrading any other database refuses to drop tables that hold rows unless you pass `-x allow_data_loss=true`.

## Measurements

All three scripts use the test database, which the test suite leaves at the newest revision, and write to `eval/runs/` only from a clean working tree, so that each run names the commit it measured.

```
uv run --env-file .env python eval/risk_eval.py --seed 2026
uv run --env-file .env python eval/benchmark.py
uv run --env-file .env python eval/recon_eval.py --seed 2026
```

## Deployment

The public demo runs everything from `compose.prod.yaml` on one Linux VM with Docker ([ADR-0007](adr/0007-deployment.md)). Only Caddy publishes ports (80 and 443), and it forwards only `/demo/*`, `/docs`, `/openapi.json` and `/health`. Run the commands below from the repository on the VM. `prod` is short for the compose command:

```
alias prod='docker compose -f compose.prod.yaml --env-file .env.prod'
```

### First install

With Docker and the Compose plugin installed, ports 80 and 443 open, and a DNS name pointing at the VM:

```
git clone https://github.com/vaaiiibbhav/veriledger.git
cd veriledger
umask 077
printf 'VERILEDGER_DOMAIN=%s\nPOSTGRES_PASSWORD=%s\nVERILEDGER_APP_DB_PASSWORD=%s\n' \
  '<the DNS name>' "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env.prod
prod up -d --build --wait
```

The demo traffic generator is in the `demo` profile, because it needs an API key and only the operator CLI can create one. The `migrate` service holds the admin login, so the CLI runs there. The generator also plays the bank behind `DEMO-BANK`, so that account needs settlement terms first ([ADR-0008](adr/0008-settlement-and-reconciliation.md)). Open the demo's accounts as the app role, set the terms, and create the key, which is printed once:

```
prod run --rm --no-deps api python -m veriledger.demo accounts
prod run --rm --no-deps migrate python -m veriledger.ops set-settlement-terms --account DEMO-BANK --fee-account DEMO-BANK-FEES --fee-tolerance-minor 500 --settle-within-days 2 --difference-account DEMO-BANK-DIFFERENCES
prod run --rm --no-deps migrate python -m veriledger.ops create-key --client-id demo --scope transactions:write
echo 'VERILEDGER_DEMO_API_KEY=<the token>' >> .env.prod
prod --profile demo up -d --wait
```

### Update and roll back

```
git pull
prod --profile demo up -d --build --wait
```

The migration job runs, and must succeed, before the API and workers start. To roll back code, check out the previous commit and run the same command. To roll back a migration, first run `prod run --rm --no-deps migrate alembic downgrade <revision>` while the newer code is still checked out. Downgrades refuse to drop tables that hold rows.

### Backups and restore

The `backup` service writes a custom-format `pg_dump` named `veriledger-<UTC time>.dump` to the `backups` volume. It writes one when it starts and one every 24 hours after, and deletes dumps once they are seven days old. To take one now:

```
prod exec backup sh -c 'pg_dump --format=custom --file=/backups/veriledger-manual.dump && ls -l /backups'
```

To restore, stop everything that writes, including the backup loop, replace the database in a one-off container, and start again. `--create` recreates the database with its grants and the app role's timeouts:

```
prod stop demo-traffic reconciliation risk posting relay api backup
prod run --rm --no-deps --entrypoint sh backup -c 'dropdb --force veriledger && pg_restore --create --exit-on-error --dbname=postgres /backups/<file>.dump'
prod --profile demo up -d --wait
```

To keep a copy off the VM, copy a dump out of the volume with `docker cp "$(prod ps -q backup):/backups/<file>.dump" .` and move it elsewhere.
