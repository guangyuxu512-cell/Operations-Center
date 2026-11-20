from dataclasses import dataclass, field
import os
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str
    state_dir: Path
    admin_token: str | None = field(repr=False)
    recovery_key: str | None = field(repr=False)
    local_schema: bool = False
    center_origin: str | None = None
    center_token: str | None = field(default=None, repr=False)
    center_team_id: str | None = None
    public_origin: str | None = None
    selection_enabled: bool = False
    central_schedule_enabled: bool = False
    shop_interval_seconds: int = 10
    collector_origin: str | None = None
    collector_submit_token: str | None = field(default=None, repr=False)
    collector_enabled: bool = False


def settings_from_environment() -> Settings:
    root = Path(__file__).resolve().parents[2]
    state = Path(os.environ.get("OPS_STATE_DIR", str(root / ".runtime"))).resolve()
    default_database = f"sqlite+pysqlite:///{(state / 'operations.sqlite3').as_posix()}"
    return Settings(
        database_url=os.environ.get("OPS_DATABASE_URL", default_database),
        state_dir=state,
        admin_token=os.environ.get("OPS_ADMIN_TOKEN"),
        recovery_key=os.environ.get("OPS_TOKEN_RECOVERY_KEY"),
        local_schema=os.environ.get("OPS_LOCAL_INIT_SCHEMA") == "1",
        center_origin=os.environ.get("OPS_CENTER_ORIGIN"),
        center_token=os.environ.get("OPS_CENTER_TOKEN"),
        center_team_id=os.environ.get("OPS_CENTER_TEAM_ID"),
        public_origin=os.environ.get("OPS_PUBLIC_ORIGIN"),
        selection_enabled=os.environ.get("OPS_SELECTION_ENABLED") == "1",
        central_schedule_enabled=os.environ.get("OPS_CENTRAL_SCHEDULE_ENABLED") == "1",
        shop_interval_seconds=int(os.environ.get("OPS_SHOP_INTERVAL_SECONDS", "10")),
        collector_origin=os.environ.get("OPS_COLLECTOR_ORIGIN"),
        collector_submit_token=os.environ.get("OPS_COLLECTOR_SUBMIT_TOKEN"),
        collector_enabled=os.environ.get("OPS_COLLECTOR_ENABLED") == "1",
    )
