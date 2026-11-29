"""Process settings (environment) and tenant/model configuration (YAML).

Error messages produced here name files and field locations only. They never contain
configuration values, connection strings or passwords.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

MICRO_USD_PER_USD = 1_000_000
MAX_BUDGET_USD = Decimal("1000000")
MAX_PRICE_MICRO_USD_PER_1K = 1_000_000_000  # USD 1,000 per 1k tokens: far above any real price
MAX_OUTPUT_TOKENS = 32_768
MAX_INPUT_BYTES = 1_000_000  # UTF-8 bytes, not characters (ADR 0002)

# Allowed mock provider behaviours. config.py must not import providers (layering test), so
# this is its own copy; MockProvider validates its own set, and a unit test keeps them equal.
MockBehavior = Literal["success", "fail", "timeout", "unknown"]

_ID = r"^[a-z0-9][a-z0-9-]{0,62}$"
_BUDGET = re.compile(r"^(0|[1-9][0-9]*)(\.[0-9]{1,6})?$")


class ConfigError(Exception):
    """Invalid settings or configuration. `errors` holds safe, value-free messages."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("Invalid configuration:\n" + "\n".join(f"  - {e}" for e in errors))


def _safe_errors(source: str, exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors(include_input=False, include_url=False, include_context=False):
        loc = ".".join(str(p) for p in err["loc"]) or "(root)"
        out.append(f"{source}: {loc}: {err['msg']}")
    return out


# --------------------------------------------------------------------------- settings


class Settings(BaseSettings):
    """Process settings. Real environment variables win; `.env` is only a fallback."""

    model_config = SettingsConfigDict(
        env_prefix="LLMGW_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: SecretStr
    config_dir: Path = Path("config")
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    db_connect_timeout_seconds: int = Field(default=3, ge=1, le=30)
    db_pool_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    db_pool_min_size: int = Field(default=1, ge=0, le=50)
    db_pool_max_size: int = Field(default=10, ge=1, le=100)
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=10)
    # Per-statement waits on the runtime role's connections (applied as connection startup
    # options, see db.py). `lock_timeout` bounds ONE wait for ONE lock; `statement_timeout`
    # bounds ONE statement (lock waits included). Neither is a request deadline: a request runs
    # several statements, may wait for a pooled connection, and settlement retries.
    # Positive integers only (0 would switch a timeout off in PostgreSQL).
    db_lock_timeout_ms: int = Field(default=2000, ge=100, le=60_000)
    db_statement_timeout_ms: int = Field(default=10_000, ge=200, le=120_000)
    # Max concurrent Argon2 verifications PER PROCESS. A fixed value on purpose: os.cpu_count()
    # ignores container CPU limits on Python 3.12.
    auth_concurrency: int = Field(default=2, ge=1, le=32)
    # Mock provider behaviour (success, fail, timeout, unknown). Only the mock reads it.
    mock_behavior: MockBehavior = "success"
    # Per provider call. Bounded so a typo cannot hold a request open for hours.
    provider_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    # At shutdown, how long to wait for ledger writes that outlive their requests (an
    # `unknown` write after a cancelled provider call). Unfinished ones stay `reserved`.
    shutdown_drain_seconds: float = Field(default=10.0, gt=0, le=60)

    @field_validator("database_url")
    @classmethod
    def _postgres_url(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith(("postgresql://", "postgres://")):
            raise ValueError("must be a postgresql:// URL")
        return value

    @field_validator("db_lock_timeout_ms", "db_statement_timeout_ms", mode="before")
    @classmethod
    def _whole_milliseconds(cls, value: Any) -> Any:
        # Only an int or a string of digits: no bool, no float, no "2s", no signs or spaces.
        # The value is never echoed (the error carries a fixed message).
        if isinstance(value, bool) or not (
            isinstance(value, int) or (isinstance(value, str) and value.isascii() and value.isdigit())
        ):
            raise ValueError("must be a whole number of milliseconds")
        return value

    @model_validator(mode="after")
    def _statement_timeout_exceeds_lock_timeout(self) -> Settings:
        if self.db_statement_timeout_ms <= self.db_lock_timeout_ms:
            raise ValueError("db_statement_timeout_ms must be greater than db_lock_timeout_ms")
        return self

    @model_validator(mode="after")
    def _pool_sizes(self) -> Settings:
        if self.db_pool_min_size > self.db_pool_max_size:
            raise ValueError("db_pool_min_size must not exceed db_pool_max_size")
        return self


def load_settings(**overrides: Any) -> Settings:
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        raise ConfigError(_safe_errors("settings", exc)) from None


# --------------------------------------------------------------------------- YAML models


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


Price = Annotated[StrictInt, Field(ge=0, le=MAX_PRICE_MICRO_USD_PER_1K)]


class ModelSpec(_Strict):
    provider: Literal["mock"]  # R1 supports only the mock provider
    input_micro_usd_per_1k_tokens: Price
    output_micro_usd_per_1k_tokens: Price
    max_output_tokens: Annotated[StrictInt, Field(ge=1, le=MAX_OUTPUT_TOKENS)]


class ModelsFile(_Strict):
    pricing_version: Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")]
    models: Annotated[dict[Annotated[str, Field(pattern=_ID)], ModelSpec], Field(min_length=1)]


class ApplicationSpec(_Strict):
    app_id: Annotated[StrictStr, Field(pattern=_ID)]
    description: Annotated[StrictStr, Field(min_length=1, max_length=500)]


class TenantSpec(_Strict):
    tenant_id: Annotated[StrictStr, Field(pattern=_ID)]
    display_name: Annotated[StrictStr, Field(min_length=1, max_length=200)]
    owner: Annotated[StrictStr, Field(min_length=1, max_length=200)]
    applications: Annotated[list[ApplicationSpec], Field(min_length=1)]
    allowed_models: Annotated[list[Annotated[StrictStr, Field(pattern=_ID)]], Field(min_length=1)]
    monthly_budget_usd: StrictStr  # string on purpose; parsed exactly below
    max_input_bytes: Annotated[StrictInt, Field(ge=1, le=MAX_INPUT_BYTES)]
    max_output_tokens: Annotated[StrictInt, Field(ge=1, le=MAX_OUTPUT_TOKENS)]
    data_classification: Literal["synthetic-only"]
    # Reserved for the backlog: validated, not enforced.
    requests_per_minute: Annotated[StrictInt, Field(ge=1, le=1_000_000)]
    cache: Literal["none"]

    @field_validator("monthly_budget_usd")
    @classmethod
    def _budget(cls, value: str) -> str:
        if not _BUDGET.fullmatch(value):
            raise ValueError(
                "must be a non-negative decimal string with at most 6 decimal places, e.g. '5.00'"
            )
        if Decimal(value) > MAX_BUDGET_USD:
            raise ValueError(f"must not exceed {MAX_BUDGET_USD} USD")
        return value

    @field_validator("applications")
    @classmethod
    def _unique_apps(cls, apps: list[ApplicationSpec]) -> list[ApplicationSpec]:
        if len({a.app_id for a in apps}) != len(apps):
            raise ValueError("app_id values must be unique")
        return apps

    @field_validator("allowed_models")
    @classmethod
    def _unique_models(cls, models: list[str]) -> list[str]:
        if len(set(models)) != len(models):
            raise ValueError("model aliases must be unique")
        return models

    @property
    def monthly_budget_micro_usd(self) -> int:
        micro = Decimal(self.monthly_budget_usd) * MICRO_USD_PER_USD
        if micro != micro.to_integral_value():  # unreachable given the regex; kept as a guard
            raise ValueError("budget is not an exact number of micro-USD")
        return int(micro)


class GatewayConfig(BaseModel):
    """Validated, read-only configuration for the whole gateway."""

    model_config = ConfigDict(frozen=True)

    pricing_version: str
    models: dict[str, ModelSpec]
    tenants: dict[str, TenantSpec]
    app_to_tenant: dict[str, str]


# --------------------------------------------------------------------------- loading


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of silently overwriting."""


def _construct_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    keys: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node)
        if key in keys:
            raise yaml.constructor.ConstructorError(
                None, None, "duplicate key", key_node.start_mark
            )
        keys.add(key)
    return loader.construct_mapping(node, deep=True)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def _read_yaml(path: Path, label: str) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError([f"{label}: file not found"]) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError([f"{label}: cannot read file ({type(exc).__name__})"]) from None
    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        # PyYAML messages can quote file content; report only the position.
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        reason = "duplicate key" if getattr(exc, "problem", None) == "duplicate key" else "invalid YAML"
        raise ConfigError([f"{label}: {reason}{where}"]) from None
    if not isinstance(data, dict):
        raise ConfigError([f"{label}: top level must be a mapping"])
    return data


def _check_tenant(
    label: str,
    tenant: TenantSpec,
    models: dict[str, ModelSpec] | None,
    app_origin: dict[str, str],
) -> list[str]:
    """Cross-file checks for one tenant. Messages name locations only."""
    errors = []
    for i, app in enumerate(tenant.applications):
        if app.app_id in app_origin:
            errors.append(
                f"{label}: applications.{i}.app_id is already used in {app_origin[app.app_id]}"
            )
    if models is not None:
        for i, alias in enumerate(tenant.allowed_models):
            if alias not in models:
                errors.append(f"{label}: allowed_models.{i} is not defined in models.yaml")
    return errors


def load_config(config_dir: Path) -> GatewayConfig:
    """Load and validate all configuration. Raises ConfigError listing every problem found."""
    errors: list[str] = []

    models_file: ModelsFile | None = None
    try:
        models_file = ModelsFile.model_validate(
            _read_yaml(config_dir / "models.yaml", "models.yaml")
        )
    except ConfigError as exc:
        errors.extend(exc.errors)
    except ValidationError as exc:
        errors.extend(_safe_errors("models.yaml", exc))

    tenant_files = sorted((config_dir / "tenants").glob("*.yaml"))
    if not tenant_files:
        errors.append("tenants/: no tenant files (*.yaml) found")

    tenants: dict[str, TenantSpec] = {}
    app_to_tenant: dict[str, str] = {}
    app_origin: dict[str, str] = {}
    for path in tenant_files:
        label = f"tenants/{path.name}"
        try:
            tenant = TenantSpec.model_validate(_read_yaml(path, label))
        except ConfigError as exc:
            errors.extend(exc.errors)
            continue
        except ValidationError as exc:
            errors.extend(_safe_errors(label, exc))
            continue
        if tenant.tenant_id != path.stem:
            errors.append(f"{label}: tenant_id must equal the file name without .yaml")
            continue

        errors.extend(
            _check_tenant(label, tenant, models_file.models if models_file else None, app_origin)
        )
        for app in tenant.applications:
            if app.app_id not in app_origin:
                app_origin[app.app_id] = label
                app_to_tenant[app.app_id] = tenant.tenant_id
        tenants[tenant.tenant_id] = tenant

    if errors or models_file is None:
        raise ConfigError(errors)
    return GatewayConfig(
        pricing_version=models_file.pricing_version,
        models=dict(models_file.models),
        tenants=tenants,
        app_to_tenant=app_to_tenant,
    )
