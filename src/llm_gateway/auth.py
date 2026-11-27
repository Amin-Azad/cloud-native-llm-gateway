"""API key authentication: `Authorization: Bearer lgw_<key_id>_<secret>` -> Principal.

The tenant comes only from the stored key row (checked against config), never from the request.
Knows nothing about models or budgets (ADR 0001).

Failure modes are deliberately collapsed: a missing, malformed, unknown, wrong-secret, revoked
or no-longer-valid key all raise `Unauthenticated`, so callers cannot tell which check failed.
If the key table cannot be read we raise `AuthUnavailable` instead (fail closed, ADR 0003).

Nothing here logs the header, the key, the secret or the hash.
"""

from __future__ import annotations

import asyncio
import base64
import re
import secrets
from dataclasses import dataclass, field

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from psycopg_pool import AsyncConnectionPool

import structlog

from llm_gateway.config import GatewayConfig

log = structlog.get_logger("llm_gateway.auth")

KEY_PREFIX = "lgw"
_MAX_HEADER_CHARS = 200  # a valid header is 7 + 4 + 16 + 1 + 43 = 71 characters
_AUTH_HEADER = re.compile(r"Bearer (lgw_([a-z2-7]{16})_([A-Za-z0-9_-]{43}))", re.ASCII)


class Unauthenticated(Exception):
    """Any credential problem. Carries no detail on purpose."""


class AuthUnavailable(Exception):
    """The key table could not be read. The request must fail closed (503)."""


@dataclass(frozen=True)
class Principal:
    key_id: str
    app_id: str
    tenant_id: str


@dataclass(frozen=True)
class GeneratedKey:
    key_id: str
    key: str = field(repr=False)  # the only copy of the secret; shown once by the admin tool
    secret_hash: str = field(repr=False)


def parse_authorization(header: str | None) -> tuple[str, str] | None:
    """Return (key_id, secret) for a well-formed Bearer key header, else None."""
    if header is None or len(header) > _MAX_HEADER_CHARS:
        return None
    match = _AUTH_HEADER.fullmatch(header)
    return (match.group(2), match.group(3)) if match else None


def generate_key(hasher: PasswordHasher | None = None) -> GeneratedKey:
    """New key: 80-bit random key_id (lowercase base32, no '_') and a 32-byte secret."""
    hasher = hasher or PasswordHasher()
    key_id = base64.b32encode(secrets.token_bytes(10)).decode("ascii").lower()  # 16 chars
    secret = secrets.token_urlsafe(32)  # 43 chars
    return GeneratedKey(
        key_id=key_id,
        key=f"{KEY_PREFIX}_{key_id}_{secret}",
        secret_hash=hasher.hash(secret),
    )


class Authenticator:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        config: GatewayConfig,
        concurrency: int,
        hasher: PasswordHasher | None = None,
    ) -> None:
        self._pool = pool
        self._app_to_tenant = config.app_to_tenant
        # Per-process limit: with N gateway processes, up to N x concurrency run at once.
        self._semaphore = asyncio.Semaphore(concurrency)
        self._hasher = hasher or PasswordHasher()
        # Verified against when the key_id is unknown, so that path also pays one Argon2
        # verification with the same parameters as a real key. This reduces, but does not
        # remove, timing differences between known and unknown key ids.
        self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(32))

    async def authenticate(self, header: str | None) -> Principal:
        parsed = parse_authorization(header)
        if parsed is None:
            raise Unauthenticated  # cheap rejection: nothing to hash
        key_id, secret = parsed

        row = await self._fetch(key_id)
        stored_hash = row[2] if row is not None else self._dummy_hash
        verified = await self._verify(stored_hash, secret)
        # Revocation and tenant checks come AFTER the verify, so a revoked key costs the
        # same as a wrong secret.
        if row is None or not verified:
            raise Unauthenticated
        app_id, tenant_id, _hash, revoked_at = row
        if revoked_at is not None:
            raise Unauthenticated
        # ADR 0001: if the application moved to another tenant in config, old keys stop
        # working instead of silently changing tenant.
        if self._app_to_tenant.get(app_id) != tenant_id:
            raise Unauthenticated
        return Principal(key_id=key_id, app_id=app_id, tenant_id=tenant_id)

    async def _fetch(self, key_id: str) -> tuple[str, str, str, object] | None:
        try:
            async with self._pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT app_id, tenant_id, secret_hash, revoked_at "
                    "FROM llm_gateway.api_keys WHERE key_id = %s",
                    (key_id,),
                )
                return await cur.fetchone()
        except Exception as exc:  # noqa: BLE001 - any failure means "cannot authenticate"
            log.warning("auth_lookup_failed", error_type=type(exc).__name__)
            raise AuthUnavailable from None

    async def _verify(self, stored_hash: str, secret: str) -> bool:
        """Argon2 verification in a worker thread, at most `concurrency` at a time."""
        async with self._semaphore:
            return await asyncio.to_thread(self._verify_blocking, stored_hash, secret)

    def _verify_blocking(self, stored_hash: str, secret: str) -> bool:
        try:
            return self._hasher.verify(stored_hash, secret)
        except VerifyMismatchError:  # the secret is wrong: the normal failure, not logged
            return False
        except (VerificationError, InvalidHashError) as exc:
            # The stored hash cannot be verified at all, so this key can never authenticate.
            # argon2-cffi raises InvalidHashError for an unknown prefix but VerificationError
            # for a mangled or truncated hash with a valid prefix. Make both visible to
            # operators: exception type only, no key_id and no hash.
            log.warning("auth_stored_hash_invalid", error_type=type(exc).__name__)
            return False
