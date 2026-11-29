"""Configuration validation (no database)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from llm_gateway.config import ConfigError, Settings, load_config, load_settings

MARKER = "VALUE-MARKER-c41d"


@pytest.fixture
def cfg(tmp_path: Path, repo_config_dir: Path) -> Path:
    target = tmp_path / "config"
    shutil.copytree(repo_config_dir, target)
    return target


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert text.count(old) == 1, f"fixture drift: {old!r} not found exactly once in {path.name}"
    path.write_text(text.replace(old, new))


def expect_error(cfg: Path, *fragments: str) -> str:
    with pytest.raises(ConfigError) as info:
        load_config(cfg)
    message = str(info.value)
    for fragment in fragments:
        assert fragment in message, message
    return message


# --------------------------------------------------------------------------- valid config


def test_repo_config_loads(repo_config_dir):
    config = load_config(repo_config_dir)
    assert config.pricing_version == "mock-2026-11"
    assert set(config.tenants) == {"demo-retail", "demo-docs"}
    assert config.app_to_tenant == {
        "product-description-example": "demo-retail",
        "document-summary-example": "demo-docs",
    }
    assert config.tenants["demo-retail"].monthly_budget_micro_usd == 5_000_000
    assert config.tenants["demo-docs"].monthly_budget_micro_usd == 500_000
    assert config.models["mock-small"].input_micro_usd_per_1k_tokens == 500


def test_output_limits_below_api_default_are_accepted(cfg):
    """The effective cap is min(request, tenant, model) (ADR 0002, API v1), so small
    tenant and model limits are valid configuration."""
    edit(cfg / "models.yaml", "max_output_tokens: 500", "max_output_tokens: 100")
    edit(cfg / "tenants" / "demo-docs.yaml", "max_output_tokens: 200", "max_output_tokens: 50")
    config = load_config(cfg)
    assert config.models["mock-small"].max_output_tokens == 100
    assert config.tenants["demo-docs"].max_output_tokens == 50


@pytest.mark.parametrize(
    ("budget", "micro"),
    [("0", 0), ("0.000001", 1), ("1234.567891", 1_234_567_891), ("1000000", 1_000_000_000_000)],
)
def test_budget_converts_exactly(cfg, budget, micro):
    edit(cfg / "tenants" / "demo-docs.yaml", '"0.50"', f'"{budget}"')
    assert load_config(cfg).tenants["demo-docs"].monthly_budget_micro_usd == micro


# --------------------------------------------------------------------------- invalid config


@pytest.mark.parametrize(
    "bad",
    ['"0.1234567"', '"-1.00"', '"1000000.000001"', '"1e3"', '"NaN"', '"5,00"', '" 5.00"', '"05"'],
)
def test_invalid_budget_strings_rejected_without_value(cfg, bad):
    edit(cfg / "tenants" / "demo-docs.yaml", '"0.50"', bad)
    message = expect_error(cfg, "tenants/demo-docs.yaml: monthly_budget_usd")
    assert bad.strip('"') not in message


@pytest.mark.parametrize("bad", ["0.50", "1", "true"])
def test_budget_must_be_a_string(cfg, bad):
    edit(cfg / "tenants" / "demo-docs.yaml", '"0.50"', bad)
    expect_error(cfg, "tenants/demo-docs.yaml: monthly_budget_usd")


@pytest.mark.parametrize("bad", ["500.0", '"500"', "true", "-1", "1000000001"])
def test_prices_must_be_strict_bounded_integers(cfg, bad):
    edit(cfg / "models.yaml", "input_micro_usd_per_1k_tokens: 500\n", f"input_micro_usd_per_1k_tokens: {bad}\n")
    expect_error(cfg, "models.yaml: models.mock-small.input_micro_usd_per_1k_tokens")


def test_app_id_must_be_globally_unique(cfg):
    edit(
        cfg / "tenants" / "demo-retail.yaml",
        "app_id: product-description-example",
        "app_id: document-summary-example",
    )
    expect_error(cfg, "applications.0.app_id is already used in tenants/")


def test_app_id_unique_within_tenant(cfg):
    edit(
        cfg / "tenants" / "demo-docs.yaml",
        "    description: Example consumer in examples/document-summary/\n",
        "    description: x\n  - app_id: document-summary-example\n    description: y\n",
    )
    expect_error(cfg, "tenants/demo-docs.yaml: applications", "app_id values must be unique")


def test_unknown_model_reference_rejected(cfg):
    edit(cfg / "tenants" / "demo-docs.yaml", "[mock-small]", f"[mock-small, {MARKER.lower()}]")
    message = expect_error(cfg, "tenants/demo-docs.yaml: allowed_models.1 is not defined in models.yaml")
    assert MARKER.lower() not in message


def test_the_input_limit_is_in_bytes_and_the_old_character_key_is_refused(cfg):
    assert load_config(cfg).tenants["demo-docs"].max_input_bytes == 8000
    # A config still using the old name must not start (it would silently lose its limit).
    edit(cfg / "tenants" / "demo-docs.yaml", "max_input_bytes:", "max_input_chars:")
    expect_error(
        cfg,
        "tenants/demo-docs.yaml: max_input_chars: Extra inputs are not permitted",
        "tenants/demo-docs.yaml: max_input_bytes: Field required",
    )


@pytest.mark.parametrize("bad", ["0", "-1", "1000001", "4000.5", '"4000"'])
def test_the_input_byte_limit_must_be_a_bounded_integer(cfg, bad):
    edit(cfg / "tenants" / "demo-docs.yaml", "max_input_bytes: 8000", f"max_input_bytes: {bad}")
    expect_error(cfg, "tenants/demo-docs.yaml: max_input_bytes")


def test_unknown_field_rejected(cfg):
    edit(cfg / "tenants" / "demo-docs.yaml", "cache: none", f"cache: none\nsurprise: {MARKER}")
    message = expect_error(cfg, "tenants/demo-docs.yaml: surprise: Extra inputs are not permitted")
    assert MARKER not in message


def test_filename_must_match_tenant_id(cfg):
    (cfg / "tenants" / "demo-docs.yaml").rename(cfg / "tenants" / "other-name.yaml")
    expect_error(cfg, "tenants/other-name.yaml: tenant_id must equal the file name")


def test_duplicate_yaml_key_rejected(cfg):
    edit(cfg / "tenants" / "demo-docs.yaml", "cache: none", f'cache: none\nmonthly_budget_usd: "{MARKER}"')
    message = expect_error(cfg, "tenants/demo-docs.yaml: duplicate key at line")
    assert MARKER not in message


def test_invalid_yaml_reports_position_only(cfg):
    edit(cfg / "tenants" / "demo-docs.yaml", "cache: none", f"cache: [{MARKER}")
    message = expect_error(cfg, "tenants/demo-docs.yaml: invalid YAML at line")
    assert MARKER not in message


def test_only_mock_provider_in_r1(cfg):
    edit(cfg / "models.yaml", "provider: mock\n    input_micro_usd_per_1k_tokens: 5000", "provider: azure\n    input_micro_usd_per_1k_tokens: 5000")
    expect_error(cfg, "models.yaml: models.mock-large.provider")


def test_no_tenant_files(cfg):
    for f in (cfg / "tenants").glob("*.yaml"):
        f.unlink()
    expect_error(cfg, "tenants/: no tenant files")


def test_all_errors_are_reported_together(cfg):
    edit(cfg / "tenants" / "demo-docs.yaml", '"0.50"', "0.50")
    edit(cfg / "tenants" / "demo-retail.yaml", "cache: none", "cache: redis")
    expect_error(cfg, "tenants/demo-docs.yaml: monthly_budget_usd", "tenants/demo-retail.yaml: cache")


# --------------------------------------------------------------------------- settings


def test_env_var_wins_over_dotenv(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("LLMGW_DATABASE_URL=postgresql://from-dotenv/db\nLLMGW_LOG_LEVEL=DEBUG\n")
    monkeypatch.setenv("LLMGW_DATABASE_URL", "postgresql://from-env/db")
    settings = Settings(_env_file=env_file)
    assert settings.database_url.get_secret_value() == "postgresql://from-env/db"
    assert settings.log_level == "DEBUG"  # only in .env: fallback applies


def test_settings_never_expose_password(monkeypatch):
    monkeypatch.setenv("LLMGW_DATABASE_URL", f"postgresql://u:{MARKER}@h/db")
    settings = load_settings(_env_file=None)
    assert MARKER not in repr(settings)
    assert MARKER not in str(settings.model_dump())


def test_settings_errors_hide_values(monkeypatch):
    monkeypatch.setenv("LLMGW_DATABASE_URL", f"mysql://u:{MARKER}@h/db")
    monkeypatch.setenv("LLMGW_PORT", MARKER)
    with pytest.raises(ConfigError) as info:
        load_settings(_env_file=None)
    message = str(info.value)
    assert "settings: database_url" in message and "settings: port" in message
    assert MARKER not in message


# --------------------------------------------------------------------------- DB timeouts (F2)

_URL = "postgresql://u:pw@h/db"


def _timeouts(**overrides):
    return Settings(_env_file=None, database_url=_URL, **overrides)


def test_db_timeout_defaults_are_the_approved_values():
    s = _timeouts()
    assert (s.db_lock_timeout_ms, s.db_statement_timeout_ms) == (2000, 10_000)


@pytest.mark.parametrize(
    ("lock", "statement"),
    [
        (100, 200),  # both minimums, statement just above lock
        (100, 201),
        (59_999, 60_000),
        (60_000, 120_000),  # both maximums
        (1000, 5000),  # the lock-contention test settings
        (100, 300),  # the statement-timeout test settings
        (15_000, 30_000),  # the stress-test overrides
    ],
)
def test_db_timeout_supported_values_are_accepted(lock, statement):
    s = _timeouts(db_lock_timeout_ms=lock, db_statement_timeout_ms=statement)
    assert (s.db_lock_timeout_ms, s.db_statement_timeout_ms) == (lock, statement)


@pytest.mark.parametrize(
    "overrides",
    [
        {"db_lock_timeout_ms": 0},
        {"db_lock_timeout_ms": 99},
        {"db_lock_timeout_ms": -1},
        {"db_lock_timeout_ms": 60_001, "db_statement_timeout_ms": 120_000},
        {"db_statement_timeout_ms": 0},
        {"db_statement_timeout_ms": 199, "db_lock_timeout_ms": 100},
        {"db_statement_timeout_ms": 120_001},
        {"db_statement_timeout_ms": -5},
    ],
)
def test_db_timeouts_out_of_range_are_rejected(overrides):
    with pytest.raises(ValueError):
        _timeouts(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"db_lock_timeout_ms": 2000, "db_statement_timeout_ms": 2000},  # equal
        {"db_lock_timeout_ms": 3000, "db_statement_timeout_ms": 2000},  # smaller
        {"db_lock_timeout_ms": 10_000},  # raising only the lock timeout past the default statement
        {"db_lock_timeout_ms": 11_000},
    ],
)
def test_statement_timeout_must_exceed_lock_timeout(overrides):
    with pytest.raises(ValueError, match="greater than"):
        _timeouts(**overrides)


@pytest.mark.parametrize("bad", ["2s", "1.5", "2000.0", " 2000", "+2000", "-2000", "1_000", "", "0x10", True, 2000.0, 1.5])
def test_db_timeouts_must_be_whole_integers(bad):
    with pytest.raises(ValueError):
        _timeouts(db_lock_timeout_ms=bad)


def test_db_timeouts_are_read_from_the_environment_as_digit_strings(monkeypatch):
    monkeypatch.setenv("LLMGW_DATABASE_URL", _URL)
    monkeypatch.setenv("LLMGW_DB_LOCK_TIMEOUT_MS", "1500")
    monkeypatch.setenv("LLMGW_DB_STATEMENT_TIMEOUT_MS", "7000")
    s = load_settings(_env_file=None)
    assert (s.db_lock_timeout_ms, s.db_statement_timeout_ms) == (1500, 7000)


def test_db_timeout_errors_do_not_expose_values_or_credentials(monkeypatch):
    monkeypatch.setenv("LLMGW_DATABASE_URL", f"postgresql://u:{MARKER}@h/db")
    monkeypatch.setenv("LLMGW_DB_LOCK_TIMEOUT_MS", f"{MARKER}")
    monkeypatch.setenv("LLMGW_DB_STATEMENT_TIMEOUT_MS", "100")
    with pytest.raises(ConfigError) as info:
        load_settings(_env_file=None)
    message = str(info.value)
    assert "settings: db_lock_timeout_ms" in message
    assert MARKER not in message
    monkeypatch.setenv("LLMGW_DB_LOCK_TIMEOUT_MS", "5000")  # now only the relation fails
    monkeypatch.setenv("LLMGW_DB_STATEMENT_TIMEOUT_MS", "4000")
    with pytest.raises(ConfigError) as info:
        load_settings(_env_file=None)
    assert "greater than" in str(info.value)
    assert MARKER not in str(info.value)
