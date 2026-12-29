from dataclasses import dataclass, field
import os
import re
from pathlib import Path
from uuid import UUID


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
    selection_auto_writeback_enabled: bool = False
    reporting_enabled: bool = False
    reporting_base_url: str | None = None
    reporting_token_file: Path | None = field(default=None, repr=False)
    central_schedule_enabled: bool = False
    direct_rpa_enabled: bool = False
    native_workstation_operations_enabled: bool = False
    jiancent_shadow_target: str = ''
    jiancent_pilot: str = field(default='', repr=False)
    native_workstation_only_devices: tuple[str, ...] = ()
    local_schedule_enabled: bool = False
    shop_interval_seconds: int = 30
    shop_interval_max_seconds: int = 60
    compass_device_id: str | None = None
    compass_basic_shop_interval_seconds: int = 30
    compass_basic_device_limit: int = 5
    compass_basic_permission_codes: tuple[str, ...] = ()
    compass_basic_cache_seconds: int = 900
    collector_origin: str | None = None
    collector_submit_token: str | None = field(default=None, repr=False)
    collector_dispatch_token: str | None = field(default=None, repr=False)
    collector_enabled: bool = False
    native_collector_enabled: bool = False
    capture_image_dir: Path | None = None
    capture_image_base: str | None = None
    capture_image_processing_enabled: bool = False
    capture_image_min_free_bytes: int = 0
    product_library_origin: str | None = None
    product_library_token_file: Path | None = field(default=None, repr=False)
    product_library_write_token_file: Path | None = field(default=None, repr=False)
    guest_progress_file: Path | None = None
    sourcing_ledger_groups: tuple[str, ...] = ()
    shared_ledger: bool = False
    ledger_batches: bool = False
    ledger_custom_types: bool = False
    ledger_candidate_actions: bool = False
    marketing_shop_scope: bool = False
    ledger_daily: bool = False
    ledger_policy_file: Path | None = None
    ledger_shop_since: int | None = None
    # Pre-cutover compatibility for staged rollback tests. The normal app uses per-shop pricing.
    legacy_candidate_pricing: bool = False


def settings_from_environment() -> Settings:
    root = Path(__file__).resolve().parents[2]
    state = Path(os.environ.get("OPS_STATE_DIR", str(root / ".runtime"))).resolve()
    default_database = f"sqlite+pysqlite:///{(state / 'operations.sqlite3').as_posix()}"
    permission_codes = tuple(code.strip() for code in os.environ.get('OPS_COMPASS_BASIC_PERMISSION_CODES', '').split(',')
                             if code.strip())
    if any(re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', code) is None for code in permission_codes):
        raise ValueError('invalid verified Compass permission code')
    compass_device = os.environ.get('OPS_COMPASS_DEVICE_ID', '').strip()
    try:
        compass_device_id = str(UUID(compass_device)) if compass_device else None
    except ValueError:
        raise ValueError('invalid Compass workstation device') from None
    native_devices_raw = os.environ.get('OPS_NATIVE_WORKSTATION_ONLY_DEVICES', '').strip()
    try:
        native_devices = tuple(str(UUID(value.strip())) for value in native_devices_raw.split(',')) if native_devices_raw else ()
        if len(native_devices) > 500 or len(set(native_devices)) != len(native_devices):
            raise ValueError
    except ValueError:
        raise ValueError('invalid native workstation device list') from None
    return Settings(
        database_url=os.environ.get("OPS_DATABASE_URL", default_database),
        state_dir=state,
        guest_progress_file=Path(os.environ['OPS_GUEST_PROGRESS_FILE']) if os.environ.get('OPS_GUEST_PROGRESS_FILE') else None,
        shared_ledger=os.environ.get('OPS_SHARED_LEDGER') == '1',
        ledger_batches=os.environ.get('OPS_LEDGER_BATCHES') == '1',
        ledger_custom_types=os.environ.get('OPS_LEDGER_CUSTOM_TYPES') == '1',
        ledger_candidate_actions=os.environ.get('OPS_LEDGER_CANDIDATE_ACTIONS') == '1',
        marketing_shop_scope=os.environ.get('OPS_MARKETING_SHOP_SCOPE') == '1',
        ledger_daily=os.environ.get('OPS_LEDGER_DAILY') == '1',
        ledger_shop_since=int(os.environ.get('OPS_LEDGER_SHOP_SINCE') or 0) or None,
        ledger_policy_file=Path(os.environ['OPS_LEDGER_POLICY_FILE']) if os.environ.get('OPS_LEDGER_POLICY_FILE') else None,
        sourcing_ledger_groups=tuple(dict.fromkeys(g.strip() for g in
            os.environ.get('OPS_LEDGER_SOURCING_GROUPS', '').split(',') if g.strip())),
        admin_token=os.environ.get("OPS_ADMIN_TOKEN"),
        recovery_key=os.environ.get("OPS_TOKEN_RECOVERY_KEY"),
        local_schema=os.environ.get("OPS_LOCAL_INIT_SCHEMA") == "1",
        center_origin=os.environ.get("OPS_CENTER_ORIGIN"),
        center_token=os.environ.get("OPS_CENTER_TOKEN"),
        center_team_id=os.environ.get("OPS_CENTER_TEAM_ID"),
        public_origin=os.environ.get("OPS_PUBLIC_ORIGIN"),
        selection_enabled=os.environ.get("OPS_SELECTION_ENABLED") == "1",
        selection_auto_writeback_enabled=os.environ.get('OPS_SELECTION_AUTO_WRITEBACK_ENABLED') == '1',
        reporting_enabled=os.environ.get('OPS_REPORTING_ENABLED') == '1',
        reporting_base_url=os.environ.get('OPS_REPORTING_BASE_URL'),
        reporting_token_file=Path(os.environ['OPS_REPORTING_TOKEN_FILE']) if os.environ.get('OPS_REPORTING_TOKEN_FILE') else None,
        central_schedule_enabled=os.environ.get("OPS_CENTRAL_SCHEDULE_ENABLED") == "1",
        direct_rpa_enabled=os.environ.get("OPS_DIRECT_RPA_ENABLED") == "1",
        native_workstation_operations_enabled=os.environ.get("OPS_NATIVE_WORKSTATION_OPERATIONS_ENABLED") == "1",
        native_workstation_only_devices=native_devices,
        compass_device_id=compass_device_id,
        jiancent_shadow_target=os.environ.get('OPS_JIANCENT_SHADOW_TARGET', '').strip(),
        jiancent_pilot=os.environ.get('OPS_JIANCENT_PILOT', '').strip(),
        local_schedule_enabled=os.environ.get("OPS_LOCAL_SCHEDULE_ENABLED") == "1",
        shop_interval_seconds=max(30, min(60, int(os.environ.get("OPS_SHOP_INTERVAL_SECONDS", "30")))),
        shop_interval_max_seconds=60,
        compass_basic_shop_interval_seconds=max(30, min(60, int(os.environ.get("OPS_COMPASS_BASIC_SHOP_INTERVAL_SECONDS", "30")))),
        compass_basic_device_limit=max(1, min(5, int(os.environ.get("OPS_COMPASS_BASIC_DEVICE_LIMIT", "5")))),
        compass_basic_permission_codes=permission_codes,
        compass_basic_cache_seconds=max(0, min(86400, int(os.environ.get('OPS_COMPASS_BASIC_CACHE_SECONDS', '900')))),
        collector_origin=os.environ.get("OPS_COLLECTOR_ORIGIN"),
        collector_submit_token=os.environ.get("OPS_COLLECTOR_SUBMIT_TOKEN"),
        collector_dispatch_token=os.environ.get("OPS_COLLECTOR_DISPATCH_TOKEN"),
        collector_enabled=os.environ.get("OPS_COLLECTOR_ENABLED") == "1",
        native_collector_enabled=os.environ.get("OPS_NATIVE_COLLECTOR_ENABLED") == "1",
        capture_image_dir=Path(os.environ["OPS_CAPTURE_IMAGE_DIR"]) if os.environ.get("OPS_CAPTURE_IMAGE_DIR") else None,
        capture_image_base=os.environ.get("OPS_CAPTURE_IMAGE_BASE"),
        capture_image_processing_enabled=os.environ.get("OPS_CAPTURE_IMAGE_PROCESSING_ENABLED") == "1",
        capture_image_min_free_bytes=int(os.environ.get("OPS_CAPTURE_IMAGE_MIN_FREE_BYTES", "0")),
        product_library_origin=os.environ.get("OPS_PRODUCT_LIBRARY_ORIGIN", "https://pdc.mysiyuai.top"),
        product_library_token_file=Path(os.environ.get("OPS_PRODUCT_LIBRARY_TOKEN_FILE", str(state / 'product-library-read.token'))),
        product_library_write_token_file=Path(os.environ.get('OPS_PRODUCT_LIBRARY_WRITE_TOKEN_FILE', str(state / 'product-library-write.token'))),
    )
