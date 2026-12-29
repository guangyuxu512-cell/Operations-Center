from contextlib import contextmanager
import time

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.selection.models import Base, Group, READY_GROUP_ID, SOURCE_GROUP_ID
from app.reporting import models as reporting_models  # Register reporting tables for local tests.


class Database:
    def __init__(self, settings: Settings):
        backend = make_url(settings.database_url).get_backend_name()
        # Local SQLite tests may publish a large snapshot while another request
        # writes a group assignment. Production uses PostgreSQL.
        options = {"connect_args": {"check_same_thread": False, "timeout": 30}} if backend == "sqlite" else {}
        self.engine = create_engine(settings.database_url, pool_pre_ping=True, **options)
        if backend == "sqlite":
            @event.listens_for(self.engine, "connect")
            def enable_foreign_keys(connection, _record):
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()
        self.sessions = sessionmaker(self.engine, expire_on_commit=False,
                                     info={'legacy_candidate_pricing': settings.legacy_candidate_pricing,
                                           'sourcing_ledger_groups': settings.sourcing_ledger_groups,
                                           'shared_ledger': settings.shared_ledger,
                                           'ledger_candidate_actions': settings.ledger_candidate_actions,
                                           'ledger_policy_file': settings.ledger_policy_file})
        self.backend = backend

    def initialize_local_schema(self) -> None:
        if self.backend != "sqlite":
            raise RuntimeError("Local schema initialization is limited to SQLite")
        fresh = not inspect(self.engine).has_table("ops_groups")
        Base.metadata.create_all(self.engine)
        if fresh:
            now = int(time.time())
            with self.sessions.begin() as session:
                session.add_all([
                    Group(id=SOURCE_GROUP_ID, name="找货源", name_key="找货源", purpose="sourcing", created_at=now),
                    Group(id=READY_GROUP_ID, name="待采集", name_key="待采集", purpose="ready", created_at=now),
                ])

    @contextmanager
    def session(self):
        with self.sessions() as session:
            yield session
