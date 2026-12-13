"""Alembic environment. Migrations run as the admin role, never as the runtime app role."""

from logging.config import fileConfig

from alembic import context

# The model modules register their tables on Base.metadata.
import veriledger.api.models
import veriledger.audit
import veriledger.cases.models
import veriledger.events.models
import veriledger.intake.models
import veriledger.ledger.models
import veriledger.reconciliation.models
import veriledger.risk.models  # noqa: F401
from veriledger.config import require_database_url
from veriledger.db import Base, make_engine

config = context.config
if config.config_file_name is not None:
    # Keep loggers configured by the caller (for example pytest) working.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

if context.is_offline_mode():
    raise SystemExit("Offline (--sql) migrations are not supported; run against a database.")

engine = make_engine(require_database_url("VERILEDGER_MIGRATIONS_DATABASE_URL"))
try:
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
finally:
    engine.dispose()
