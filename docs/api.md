# API

All amounts are integer minor units (50000 is 500.00 INR). Interactive documentation is served at `/docs`, and the schema at `/openapi.json`.

## Endpoints

| Endpoint | Scope |
|---|---|
| `POST /v1/transactions` (needs `Idempotency-Key`) | `transactions:write` |
| `GET /v1/transactions/{id}`: state, entry id and history | `read` |
| `GET /v1/accounts/{id}/balance` | `read` |
| `GET /v1/accounts/{id}/ledger?after=&limit=` | `read` |
| `GET /v1/risk/signals?rule=&payment_id=&after=&limit=`: risk flags | `read` |
| `GET /health`, `/ready`, `/metrics` | none |

Keys are sent as `Authorization: Bearer <token>`. The operator CLI creates and revokes them ([operations](operations.md)).

## Submitting a payment

```
POST /v1/transactions
Idempotency-Key: deposit-1

{"external_ref": "deposit-1", "kind": "PAYMENT", "debit_account_id": "...",
 "credit_account_id": "...", "amount_minor": 50000, "currency": "INR"}
```

The answer is `202` with the payment id and state `ACCEPTED`. A worker posts it shortly afterwards, and the state moves to `AWAITING_SETTLEMENT`, or to `REJECTED` with an error code if the debit account lacks the funds. A payment that touches no account held at a bank moves straight to `SETTLED`. The others move to `SETTLED` when the bank's settlement file confirms them, or to `MISMATCHED` when the file has a different amount ([ADR-0008](adr/0008-settlement-and-reconciliation.md)). Sending the same request again returns the same payment with its current state. The same key with a different body is a `409`.

A `PAYOUT` also needs `counterparty_ref`, the payee the risk rules group by. An amount is at most 10^12 minor units.

Payments are not ordered: one that spends money sent by another may be rejected if it is posted first. Wait until the funding payment has posted.

## Errors

Errors are RFC 9457 problem documents with a stable `code` and a `trace_id` that also appears in the server log. They never carry driver or stack-trace text.

## Paging

The ledger is paged by line id and risk flags by flag id: pass the last id you saw as `after`. Ids are assigned when a row is written, not when it commits, so a reader that follows the newest rows can miss one that committed late.

## Authorisation

Authorisation is coarse. Any write key can move money between any two accounts, and any read key can read any account and every risk flag, with the payment id, account, counterparty and amount in its evidence. Only `GET /v1/transactions/{id}` is limited to the client that created the payment. This suits synthetic, single-tenant data and nothing else, so the public deployment does not expose `/v1` ([ADR-0005](adr/0005-authentication-and-audit.md)).

## Metrics

`/metrics` reports unpublished and unprocessed events, the oldest unpublished event's age, dead-lettered events, each stream's lag and pending count, and the length of the dead-letter stream. It is not exposed publicly.

## Using the ledger as a library

```python
from veriledger.config import load_settings
from veriledger.db import make_engine
from veriledger.ledger import service
from veriledger.ledger.models import AccountType
from veriledger.ledger.money import Money
from veriledger.ledger.service import credit, debit

engine = make_engine(load_settings().database_url)
cash = service.open_account(
    engine, code="cash", name="Cash", account_type=AccountType.ASSET, currency="INR"
)
wallet = service.open_account(
    engine, code="wallet-1", name="Wallet", account_type=AccountType.LIABILITY, currency="INR"
)
amount = Money(50_000, "INR")  # minor units: 500.00
service.post_entry(
    engine,
    client_id="demo",
    idempotency_key="deposit-1",
    actor="demo",
    description="deposit",
    lines=[debit(cash, amount), credit(wallet, amount)],
)
print(service.balance(engine, wallet))
```

Corrections use `service.reverse_entry`, which posts the mirror image of an entry under the same payment. History is never edited.
