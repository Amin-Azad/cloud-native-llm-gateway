"""The runtime pool's connection startup options (F2). No database is contacted: the pool is
built with `open=False`, so nothing here can reach any database."""

from __future__ import annotations

import pytest

from llm_gateway.config import Settings
from llm_gateway.db import Database, connection_options

PASSWORD = "PW-MARKER-77aa"
URL = f"postgresql://app:{PASSWORD}@db.example/gw"


def test_options_contain_both_timeouts_as_integers():
    assert connection_options(URL, 2000, 10_000) == "-c lock_timeout=2000 -c statement_timeout=10000"


def test_an_unrelated_existing_option_is_kept_and_ours_come_last():
    url = f"{URL}?options=-c%20search_path%3Dllm_gateway"
    assert connection_options(url, 1000, 5000) == (
        "-c search_path=llm_gateway -c lock_timeout=1000 -c statement_timeout=5000"
    )


def test_conflicting_timeouts_in_the_url_are_overridden_by_being_last():
    url = f"{URL}?options=-c%20lock_timeout%3D0%20-c%20statement_timeout%3D0"
    options = connection_options(url, 2000, 10_000)
    # PostgreSQL applies -c settings in order, so the last occurrence of each name wins.
    assert options.endswith("-c lock_timeout=2000 -c statement_timeout=10000")
    assert options.rindex("lock_timeout=2000") > options.rindex("lock_timeout=0")
    assert options.rindex("statement_timeout=10000") > options.rindex("statement_timeout=0")


def test_a_keyword_value_conninfo_is_understood_too():
    options = connection_options("host=h dbname=d options='-c work_mem=64MB'", 100, 300)
    assert options == "-c work_mem=64MB -c lock_timeout=100 -c statement_timeout=300"


@pytest.mark.parametrize("url", ["", "not a url at all", "postgresql://[bad", f"host=h password={PASSWORD} ="])
def test_an_unparsable_url_gives_only_our_options_and_no_error(url):
    assert connection_options(url, 2000, 10_000) == "-c lock_timeout=2000 -c statement_timeout=10000"


def test_the_pool_is_built_with_the_options_and_keeps_its_other_arguments():
    settings = Settings(
        _env_file=None, database_url=URL, db_lock_timeout_ms=1500, db_statement_timeout_ms=6000
    )
    pool = Database(settings).pool
    assert pool.kwargs["options"] == "-c lock_timeout=1500 -c statement_timeout=6000"
    assert pool.kwargs["application_name"] == "llm-gateway"
    assert pool.kwargs["connect_timeout"] == settings.db_connect_timeout_seconds


def test_nothing_about_the_url_is_exposed_by_the_options_or_the_pool_kwargs():
    settings = Settings(_env_file=None, database_url=URL)
    pool = Database(settings).pool
    assert PASSWORD not in repr(pool.kwargs)
    assert PASSWORD not in connection_options(URL, 2000, 10_000)
    assert PASSWORD not in connection_options(f"host=h password={PASSWORD} =", 2000, 10_000)
