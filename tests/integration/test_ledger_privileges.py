"""The app role's privileges, compared exactly: anything extra or missing fails."""

from sqlalchemy import Engine, text

# relation -> the columns the app may insert. SELECT is allowed on every column. Ids,
# timestamps and transaction ids are left out: the server sets them.
INSERTABLE: dict[str, frozenset[str]] = {
    "account": frozenset({"code", "name", "type", "currency", "allow_negative"}),
    "api_key": frozenset(),
    "audit_log": frozenset(),
    "idempotency_key": frozenset({"client_id", "key", "request_fingerprint", "entry_id"}),
    "journal_entry": frozenset({"id", "description", "actor", "reverses_entry_id"}),
    "journal_line": frozenset({"entry_id", "account_id", "currency", "direction", "amount_minor"}),
    "v_account_balance": frozenset(),
}
# Table-wide privileges the app role must hold on no relation (MAINTAIN is new in PostgreSQL 17).
NEVER = ("DELETE", "TRUNCATE", "TRIGGER", "MAINTAIN")

RELATIONS = text(
    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'v', 'm', 'p', 'f')"
)
COLUMN_PRIVILEGES = text(
    "SELECT c.relname, a.attname, p.privilege, "
    "       has_column_privilege('veriledger_app', c.oid, a.attnum, p.privilege) AS held "
    "FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS p(privilege) "
    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'v', 'm', 'p', 'f')"
)
HAS_TABLE_PRIVILEGE = text("SELECT has_table_privilege('veriledger_app', :relation, :privilege)")
SEQUENCE_PRIVILEGES = text(
    "SELECT c.relname, p.privilege, "
    "       has_sequence_privilege('veriledger_app', c.oid, p.privilege) AS held "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "CROSS JOIN unnest(ARRAY['USAGE', 'SELECT', 'UPDATE']) AS p(privilege) "
    "WHERE n.nspname = 'public' AND c.relkind = 'S'"
)


def test_app_role_column_privileges_are_exactly_as_specified(app_engine: Engine) -> None:
    with app_engine.connect() as conn:
        rows = conn.execute(COLUMN_PRIVILEGES).all()
    held = {(r.relname, r.attname, r.privilege) for r in rows if r.held}
    columns = {(r.relname, r.attname) for r in rows}

    expected = {(rel, col, "SELECT") for rel, col in columns if rel in INSERTABLE}
    for relation, insertable in INSERTABLE.items():
        names = {col for rel, col in columns if rel == relation}
        assert names, f"{relation} does not exist"
        assert insertable <= names, f"{relation} has no column {insertable - names}"
        expected |= {(relation, col, "INSERT") for col in insertable}

    assert held == expected


def test_app_role_has_no_destructive_table_privileges(app_engine: Engine) -> None:
    with app_engine.connect() as conn:
        relations = list(conn.execute(RELATIONS).scalars())
        held = [
            (relation, privilege)
            for relation in relations
            for privilege in NEVER
            if conn.execute(
                HAS_TABLE_PRIVILEGE, {"relation": f"public.{relation}", "privilege": privilege}
            ).scalar_one()
        ]
    assert relations
    assert held == []


def test_app_role_has_no_privileges_on_any_sequence(app_engine: Engine) -> None:
    """Identity columns are filled by the server; the app may not read or move them."""
    with app_engine.connect() as conn:
        rows = conn.execute(SEQUENCE_PRIVILEGES).all()
    assert rows
    assert [(r.relname, r.privilege) for r in rows if r.held] == []
