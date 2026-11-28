"""Nothing secret reaches logs: not the key, the secret, the stored hash or the Authorization
header, across key creation and across successful and failed authentication."""

from __future__ import annotations

import json

from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT

URL = "/v1/generate"
BODY = {"model": "mock-small", "input": "PROMPT-TEXT-MARKER-91c2"}


def test_no_credential_material_reaches_logs_or_admin_stderr(
    gateway, make_gateway, log_stream, run_admin, pg, migrator_conn
):
    created = run_admin("create-key", "--app-id", RETAIL_APP, database_url=pg.migration)
    assert created.returncode == 0, created.stderr
    key = created.stdout.strip()
    # lgw_<16-char key_id>_<43-char secret>
    key_id = key[4:20]
    secret = key[21:]
    assert len(secret) == 43
    stored_hash = migrator_conn.execute(
        "SELECT secret_hash FROM llm_gateway.api_keys WHERE key_id = %s", (key_id,)
    ).fetchone()[0]

    good = {"Authorization": f"Bearer {key}"}
    wrong_key = f"lgw_{key_id}_{'A' * 43}"
    wrong = {"Authorization": f"Bearer {wrong_key}"}

    ok = gateway.client.post(URL, json=BODY, headers=good)
    assert ok.status_code == 200
    output = ok.json()["output"]
    output_words = output.split()
    assert output_words and all(w.startswith("tok") for w in output_words)
    # Provider error paths log too: none of them may carry the prompt or any output either.
    for behavior, status in (("fail", 502), ("timeout", 504), ("unknown", 504)):
        other = make_gateway(behavior)
        assert other.client.post(URL, json=BODY, headers=good).status_code == status
    assert gateway.client.post(URL, json=BODY, headers=wrong).status_code == 401
    assert gateway.client.post(URL, json=BODY).status_code == 401

    # A revoked key, then a corrupt stored hash (the operator-visible warning path).
    migrator_conn.execute(
        "UPDATE llm_gateway.api_keys SET revoked_at = now() WHERE key_id = %s", (key_id,)
    )
    migrator_conn.commit()
    assert gateway.client.post(URL, json=BODY, headers=good).status_code == 401
    migrator_conn.execute(
        "UPDATE llm_gateway.api_keys SET revoked_at = NULL, secret_hash = left(secret_hash, 30) "
        "WHERE key_id = %s",
        (key_id,),
    )
    migrator_conn.commit()
    corrupt_hash = stored_hash[:30]
    assert gateway.client.post(URL, json=BODY, headers=good).status_code == 401

    logs = log_stream.getvalue()
    events = [json.loads(line)["event"] for line in logs.splitlines() if line.strip()]
    assert "auth_stored_hash_invalid" in events  # the corrupt hash WAS reported...
    assert "http_request" in events
    assert events.count("provider_call") == 4  # the success and the three error paths

    forbidden = {
        "the output text": output,
        **{f"output word {i}": w for i, w in enumerate(output_words)},
        "the full key": key,
        "the secret": secret,
        "the stored hash": stored_hash,
        "the corrupt stored hash": corrupt_hash,
        "the Authorization header value": f"Bearer {key}",
        "the wrong key": wrong_key,
        "the prompt text": "PROMPT-TEXT-MARKER-91c2",
    }
    for label, value in forbidden.items():
        assert value not in logs, f"logs contain {label}"
        assert value not in created.stderr, f"admin stderr contains {label}"
