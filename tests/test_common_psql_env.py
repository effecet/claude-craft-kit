"""Tests for hooks/common.py psql_env: a URL becomes PG* env vars, never argv."""

from __future__ import annotations

import pytest

from common import LIBPQ_PARAM_ENV, psql_env


@pytest.fixture(autouse=True)
def clean_pg_env(monkeypatch):
    for var in [v for v in __import__("os").environ if v.startswith("PG")]:
        monkeypatch.delenv(var)


def pg(env):
    return {k: v for k, v in env.items() if k.startswith("PG")}


def test_full_url_maps_every_part():
    env = psql_env(
        "postgresql://us%40er:p%40ss@db.example.test:5433/mem%20db?sslmode=require"
    )
    assert pg(env) == {
        "PGHOST": "db.example.test",
        "PGPORT": "5433",
        "PGUSER": "us@er",
        "PGPASSWORD": "p@ss",
        "PGDATABASE": "mem db",
        "PGSSLMODE": "require",
    }


def test_minimal_postgres_scheme_url_sets_only_the_host():
    assert pg(psql_env("postgres://h")) == {"PGHOST": "h"}


def test_hostless_url_uses_the_default_socket():
    assert pg(psql_env("postgresql:///memdb")) == {"PGDATABASE": "memdb"}


def test_socket_directory_via_host_parameter():
    env = psql_env("postgresql:///memdb?host=/var/run/postgresql")
    assert env["PGHOST"] == "/var/run/postgresql"


def test_percent_encoded_socket_path_in_netloc_is_unquoted():
    assert psql_env("postgresql://u@%2Fvar%2Frun%2FPG/db")["PGHOST"] == "/var/run/PG"


def test_ipv6_literal_host():
    env = psql_env("postgresql://u@[::1]:5432/db")
    assert (env["PGHOST"], env["PGPORT"]) == ("::1", "5432")


def test_security_query_parameters_are_carried():
    env = psql_env(
        "postgresql://h/db?channel_binding=require&sslrootcert=/etc/ca.pem"
        "&options=-c%20search_path%3Dmem&password=q%2Bp"
    )
    assert env["PGCHANNELBINDING"] == "require"
    assert env["PGSSLROOTCERT"] == "/etc/ca.pem"
    assert env["PGOPTIONS"] == "-c search_path=mem"
    assert env["PGPASSWORD"] == "q+p"  # %2B decodes to +, and + is not a space


def test_plus_is_not_a_space():
    assert psql_env("postgresql://h/db?application_name=a+b")["PGAPPNAME"] == "a+b"


def test_query_parameter_overrides_the_url_part():
    assert psql_env("postgresql://h1/db?host=h2")["PGHOST"] == "h2"


def test_unknown_parameter_refuses_and_names_only_known_foreign_ones(capsys):
    url = "postgresql://h/db?ssl=true&nosuch=s3cret&%24weird=x&Secret1=y&nosuch=z"
    assert psql_env(url) is None
    err = capsys.readouterr().err
    assert "not connecting: ssl, 3 other" in err  # repeated nosuch counted once
    for leak in ("s3cret", "$weird", "Secret1", "nosuch"):
        assert leak not in err


def test_a_lowercase_password_fragment_is_never_named(capsys):
    # an unencoded `?` in the password turns its tail into a query key
    assert psql_env("postgresql://u:ab?secret=x@h/db") is None
    assert "secret" not in capsys.readouterr().err


def test_driver_qualified_scheme_is_accepted():
    assert psql_env("postgresql+psycopg://u@h/db")["PGHOST"] == "h"
    assert psql_env("POSTGRES+asyncpg://h")["PGHOST"] == "h"


def test_stray_ampersands_are_skipped_quietly(capsys):
    assert psql_env("postgresql://h/db?&sslmode=require&&")["PGSSLMODE"] == "require"
    assert capsys.readouterr().err == ""


def test_ipv6_zone_id_is_unquoted():
    assert psql_env("postgresql://[fe80::1%25eth0]/db")["PGHOST"] == "fe80::1%eth0"


def test_inherited_pg_vars_are_dropped(monkeypatch):
    for var, val in [
        ("PGPASSWORD", "old"),
        ("PGHOSTADDR", "203.0.113.9"),
        ("PGSERVICE", "x"),
    ]:
        monkeypatch.setenv(var, val)
    monkeypatch.setenv("KEEP_ME", "1")
    env = psql_env("postgresql://u@h/db")
    assert pg(env) == {"PGHOST": "h", "PGUSER": "u", "PGDATABASE": "db"}
    assert env["KEEP_ME"] == "1"


@pytest.mark.parametrize(
    "bad",
    [
        "host=h dbname=d password=x",  # keyword/value conninfo
        "mysql://u:p@h/db",
        "postgresql://u:p@[::1/db",  # malformed IPv6
        "postgresql://h:port/db",  # non-numeric port
        "postgresql://u@h1:5432,h2:5433/db",  # multi-host
        "postgresql://u@h1,h2/db",  # multi-host, no ports
        "postgresql:///db?host=a,b",  # multi-host via a parameter
        "postgresql://h/db?port=1,2",
        "postgresql://h/db?sslmode",  # no `=`
        "postgresqlx://h/db",
        "",
    ],
)
def test_unusable_input_returns_none(bad):
    assert psql_env(bad) is None


def test_param_table_uses_documented_libpq_names():
    assert LIBPQ_PARAM_ENV["sslmode"] == "PGSSLMODE"
    assert LIBPQ_PARAM_ENV["connect_timeout"] == "PGCONNECT_TIMEOUT"
    assert all(v.startswith("PG") and v.isupper() for v in LIBPQ_PARAM_ENV.values())


def test_client_side_flags_are_ignored_and_named(capsys):
    env = psql_env(
        "postgresql://h/db?pgbouncer=true&schema=public&sslmode=require&pgbouncer=1"
    )
    assert pg(env) == {"PGHOST": "h", "PGDATABASE": "db", "PGSSLMODE": "require"}
    assert capsys.readouterr().err.strip() == (
        "[psql_env] ignoring client-side parameter(s) psql does not use: pgbouncer, schema"
    )


@pytest.mark.parametrize("tls", ["ssl", "sslaccept", "sslfactory", "uselibpqcompat"])
def test_tls_intent_parameters_are_refused_by_name(tls, capsys):
    assert psql_env(f"postgresql://h/db?{tls}=true&pgbouncer=true") is None
    err = capsys.readouterr().err
    assert f"not connecting: {tls}" in err
    assert "ignoring" not in err  # a refused URL gets no "ignoring" note


def test_foreign_param_sets_are_disjoint_from_libpq_params():
    from common import IGNORED_CLIENT_PARAMS, REFUSED_FOREIGN_PARAMS, SCHEMA_PARAMS

    sets = [IGNORED_CLIENT_PARAMS, REFUSED_FOREIGN_PARAMS, SCHEMA_PARAMS]
    for i, a in enumerate(sets):
        assert not {k.lower() for k in LIBPQ_PARAM_ENV} & a
        assert all(k == k.lower() for k in a)
        for b in sets[i + 1 :]:
            assert not a & b


# Explicit, not read from the set: dropping a flag from the set must fail here.
POOL_FLAGS = [
    "connection_limit",
    "pgbouncer",
    "pool_timeout",
    "socket_timeout",
    "statement_cache_size",
]


@pytest.mark.parametrize("flag", POOL_FLAGS)
def test_every_ignored_pool_flag_still_connects(flag):
    assert psql_env(f"postgresql://h/db?{flag}=1") is not None


@pytest.mark.parametrize("key", ["schema", "currentSchema", "SCHEMA"])
@pytest.mark.parametrize("value", ["public", "PUBLIC", " public"])
def test_schema_public_is_ignored(key, value, capsys):
    assert psql_env(f"postgresql://h/db?{key}={value}") is not None
    assert "ignoring" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["schema", "currentSchema"])
def test_other_schema_is_refused_and_named(key, capsys):
    assert psql_env(f"postgresql://h/db?{key}=custom") is None
    err = capsys.readouterr().err
    assert f"not connecting: {key.lower()}" in err and "custom" not in err


def test_foreign_names_match_case_insensitively(capsys):
    assert psql_env("postgresql://h/db?PgBouncer=true") is not None
    assert psql_env("postgresql://h/db?SSL=true") is None
    assert "not connecting: ssl" in capsys.readouterr().err


def test_libpq_keys_stay_case_sensitive():
    assert psql_env("postgresql://h/db?SSLMODE=require") is None  # libpq rejects it too
