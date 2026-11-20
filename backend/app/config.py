from dataclasses import dataclass
import os
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str
    state_dir: Path
    admin_token: str | None
    recovery_key: str | None
    local_schema: bool = False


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
    )
