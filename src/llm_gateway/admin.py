"""Admin tool: create an API key for an application defined in config.

    python -m llm_gateway.admin create-key --app-id <app_id>

Connects as the migration role (the only role that may INSERT into llm_gateway.api_keys),
stores only the Argon2id hash, and prints the full key ONCE, to stdout only, after the row is
committed. Everything else goes to stderr.

Failures print a fixed message and the exception type, never an exception message: those can
contain the connection string, host, user or database details. No logging is configured, so
nothing here can reach a log. The key, secret and hash are never written anywhere but the
database (hash) and stdout (key).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import psycopg
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from llm_gateway.auth import generate_key
from llm_gateway.config import ConfigError, load_config

MIGRATION_ROLE = "llm_gateway_migrator"


class _AdminSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LLMGW_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )
    migration_database_url: SecretStr
    config_dir: Path = Path("config")


def _err(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _create_key(app_id: str) -> int:
    try:
        settings = _AdminSettings()
    except ValidationError as exc:
        fields = ", ".join(f"LLMGW_{str(e['loc'][0]).upper()}" for e in exc.errors())
        _err(f"missing or invalid settings: {fields}")
        return 1

    try:
        config = load_config(settings.config_dir)
    except ConfigError as exc:
        # ConfigError messages name files and field locations only (see config.py).
        _err("invalid configuration")
        for message in exc.errors:
            print(f"  - {message}", file=sys.stderr)
        return 1

    tenant_id = config.app_to_tenant.get(app_id)
    if tenant_id is None:
        _err("app_id is not defined in the tenant configuration")
        return 1

    generated = generate_key()
    try:
        with psycopg.connect(
            settings.migration_database_url.get_secret_value(), connect_timeout=5
        ) as conn:
            (current_user,) = conn.execute("SELECT current_user").fetchone()
            if current_user != MIGRATION_ROLE:
                _err("the connection is not authenticated as the migration role")
                return 1
            conn.execute(
                "INSERT INTO llm_gateway.api_keys (key_id, app_id, tenant_id, secret_hash) "
                "VALUES (%s, %s, %s, %s)",
                (generated.key_id, app_id, tenant_id, generated.secret_hash),
            )
        # Leaving the `with` block committed the INSERT. Only now is the key shown.
    except Exception as exc:  # noqa: BLE001 - deliberate: report the type only
        _err(f"could not store the key ({type(exc).__name__})")
        return 1

    print(f"created key for app {app_id} (tenant {tenant_id}). Shown once; store it now.",
          file=sys.stderr)
    sys.stdout.write(generated.key + "\n")
    sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m llm_gateway.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-key", help="create an API key for an application")
    create.add_argument("--app-id", required=True)
    args = parser.parse_args(argv)
    return _create_key(args.app_id)


if __name__ == "__main__":
    sys.exit(main())
