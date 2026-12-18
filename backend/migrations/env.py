from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from app.config import settings_from_environment
from app.selection.models import Base
from app import task_ledger  # Register the shared shadow ledger.
from app.sourcing import models as sourcing_models  # Register sourcing tables in Alembic metadata.
from app.store_products import models as store_product_models  # Register store product tables.
from app.rpa_queue import models as rpa_queue_models  # Register direct execution tables.
from app.marketing import models as marketing_models  # Register marketing receipts.
from app.reporting import models as reporting_models  # Register reporting tables.


config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)
settings = settings_from_environment()
settings.state_dir.mkdir(parents=True, exist_ok=True)
target_metadata = Base.metadata


def run_migrations_offline():
    context.configure(url=settings.database_url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    engine = create_engine(settings.database_url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
