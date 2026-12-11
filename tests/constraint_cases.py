"""Rows that one constraint each must refuse. The enforcement tests insert them, and
test_m2_protections_removed.py drops the constraint and inserts them again."""

from uuid import UUID

# (what differs from a valid payment, the constraint that refuses it)
MALFORMED_PAYMENTS: list[tuple[dict[str, object], str]] = [
    ({"amount_minor": 0}, "ck_payment_transaction_amount_positive"),
    ({"amount_minor": 10**12 + 1}, "ck_payment_transaction_amount_within_limit"),
    ({"kind": "PAYOUT"}, "ck_payment_transaction_payout_counterparty"),
    ({"client_id": " "}, "ck_payment_transaction_client_id_valid"),
    ({"external_ref": ""}, "ck_payment_transaction_external_ref_valid"),
    ({"external_ref": "x" * 256}, "ck_payment_transaction_external_ref_valid"),
    ({"counterparty_ref": " "}, "ck_payment_transaction_counterparty_ref_valid"),
    ({"description": "d" * 1001}, "ck_payment_transaction_description_valid"),
    ({"actor": " "}, "ck_payment_transaction_actor_not_blank"),
    (
        {"debit_account_id": UUID(int=404)},
        "fk_payment_transaction_debit_account_id_account",
    ),
    (
        {"credit_account_id": UUID(int=404)},
        "fk_payment_transaction_credit_account_id_account",
    ),
]

# (what differs from a valid API key row, the constraint that refuses it)
MALFORMED_KEYS: list[tuple[dict[str, object], str]] = [
    ({"id": "not-sixteen-hex"}, "ck_api_key_id_format"),
    ({"client_id": " "}, "ck_api_key_client_id_valid"),
    ({"client_id": "c" * 256}, "ck_api_key_client_id_valid"),
    ({"client_id": "system:posting"}, "ck_api_key_client_id_valid"),
    ({"secret_hash": "the-secret-itself"}, "ck_api_key_secret_hash_format"),
    ({"scopes": []}, "ck_api_key_scopes_valid"),
    ({"scopes": ["read", "admin"]}, "ck_api_key_scopes_valid"),
]
