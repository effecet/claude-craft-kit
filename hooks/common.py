"""Shared helpers for Claude Code hook scripts.

Keep this module dependency-free (stdlib only) — hook scripts run on a
range of Python builds and any third-party import here would have to be
mirrored in every hook entry point.
"""

import os
import sys
import urllib.parse
from pathlib import Path


def _read_database_url(path: Path) -> str | None:
    """Pull a DATABASE_URL assignment out of a dotenv-style file.

    Catches UnicodeDecodeError alongside OSError: a dotenv file that isn't
    valid UTF-8 would otherwise raise straight through and break the caller's
    "never raises" contract.
    """
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip("\"'") or None
    except (OSError, UnicodeDecodeError):
        return None
    return None


def resolve_connection_string(repo_dir: Path | None = None) -> str | None:
    """Resolve a Postgres URL for the optional memory backend.

    Order: DATABASE_URL env var -> the file named by DOTENV_CONFIG_PATH (the
    same file the MCP server loads) -> `.env` in `repo_dir`, if given ->
    None.

    Returns None rather than raising when nothing resolves: every caller is
    expected to degrade to a non-database code path, never to fail the hook.
    """
    env_url = os.environ.get("DATABASE_URL", "").strip()
    if env_url:
        return env_url

    dotenv_path = os.environ.get("DOTENV_CONFIG_PATH")
    if dotenv_path:
        url = _read_database_url(Path(dotenv_path).expanduser())
        if url:
            return url

    if repo_dir:
        url = _read_database_url(repo_dir / ".env")
        if url:
            return url

    return None


def encode_project_path(source: str | Path) -> str:
    """Encode a filesystem path to Claude Code's project directory name.

    Claude Code replaces BOTH path separators and dots with dashes, so
    `/home/user.name` maps to `-home-user-name`, not `-home-user.name`.
    Missing the dot->dash step previously caused a path-derived hook to
    scan a stale project dir for weeks.

    Mirrors `src/file-sync.ts :: encodeProjectPath`. Update both in
    lockstep — `tests/test_common.py` enforces the canonical example.

    Examples:
        >>> encode_project_path("/home/foo.bar/baz")
        '-home-foo-bar-baz'
        >>> encode_project_path(Path("/home/user"))
        '-home-user'
    """
    return str(source).replace("/", "-").replace(".", "-")


# Query parameters that other clients' URLs carry (JDBC, Prisma,
# node-postgres) and libpq does not accept, in three groups, matched
# case-insensitively (JDBC writes `currentSchema`). Only names from these sets
# are ever printed: any other unknown key may be part of a mis-encoded
# password (`u:ab?secret=x@h`), so it is counted, never named.
#
# Refused: they express TLS intent. Dropping one would connect with libpq's
# default `sslmode=prefer`, weaker than what the URL asked for.
REFUSED_FOREIGN_PARAMS = frozenset({"ssl", "sslaccept", "sslfactory", "uselibpqcompat"})
# Ignored (named on stderr): client-side pool settings with no meaning to
# psql. A Prisma pooler URL ends in `?pgbouncer=true`, for example.
IGNORED_CLIENT_PARAMS = frozenset({
    "pgbouncer",
    "connection_limit",
    "pool_timeout",
    "socket_timeout",
    "statement_cache_size",
})
# Schema selection. The hooks' queries name their tables unqualified, so
# dropping `?schema=custom` would read a same-named table in `public` without
# a word. Ignored only when the value is `public` (the default search_path
# already starts there); any other value is refused.
SCHEMA_PARAMS = frozenset({"schema", "currentschema"})
_NAMEABLE_PARAMS = REFUSED_FOREIGN_PARAMS | SCHEMA_PARAMS

# libpq URI query parameters and the environment variable each one maps to,
# from the PostgreSQL docs ("libpq Environment Variables"). A URL with a
# parameter missing here is refused, as libpq refuses it.
LIBPQ_PARAM_ENV = {
    "host": "PGHOST",
    "hostaddr": "PGHOSTADDR",
    "port": "PGPORT",
    "dbname": "PGDATABASE",
    "user": "PGUSER",
    "password": "PGPASSWORD",
    "passfile": "PGPASSFILE",
    "require_auth": "PGREQUIREAUTH",
    "channel_binding": "PGCHANNELBINDING",
    "service": "PGSERVICE",
    "options": "PGOPTIONS",
    "application_name": "PGAPPNAME",
    "sslmode": "PGSSLMODE",
    "sslnegotiation": "PGSSLNEGOTIATION",
    "sslcompression": "PGSSLCOMPRESSION",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "sslcertmode": "PGSSLCERTMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcrl": "PGSSLCRL",
    "sslcrldir": "PGSSLCRLDIR",
    "sslsni": "PGSSLSNI",
    "requirepeer": "PGREQUIREPEER",
    "ssl_min_protocol_version": "PGSSLMINPROTOCOLVERSION",
    "ssl_max_protocol_version": "PGSSLMAXPROTOCOLVERSION",
    "gssencmode": "PGGSSENCMODE",
    "krbsrvname": "PGKRBSRVNAME",
    "gsslib": "PGGSSLIB",
    "gssdelegation": "PGGSSDELEGATION",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "client_encoding": "PGCLIENTENCODING",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
    "load_balance_hosts": "PGLOADBALANCEHOSTS",
    "min_protocol_version": "PGMINPROTOCOLVERSION",
    "max_protocol_version": "PGMAXPROTOCOLVERSION",
    "oauth_ca_file": "PGOAUTHCAFILE",
}


def psql_env(conn: str) -> dict[str, str] | None:
    """Translate a `postgresql://` URL into PG* environment variables for psql.

    The URL is deliberately NOT passed as an argv element: argv is
    world-readable via `ps`, and it is embedded in `subprocess.TimeoutExpired`'s
    string form, so a routine timeout would print the password into a hook's
    stderr. Run psql with no connection argument and `env=` this dict instead.

    Accepted: `postgresql://` or `postgres://` URLs, also with a driver suffix
    such as `postgresql+psycopg://`, with one host (or none, for libpq's
    default socket), percent-encoded components, and any libpq query parameter
    in LIBPQ_PARAM_ENV (e.g. `?host=/var/run/postgresql` for a socket
    directory, `sslmode`, `sslrootcert`, `channel_binding`, `options`). Query
    parameters override the URL's own parts, as in libpq.

    Returns None — the caller must skip the query, never fall back to argv —
    for a keyword/value conninfo string, more than one host (in the URL or in a
    `host`/`hostaddr`/`port` parameter), a query parameter libpq does not know
    (e.g. `?ssl=true`; ignoring it could silently connect without the TLS it
    asked for), a schema other than `public` (`?schema=` / `?currentSchema=`),
    a parameter with no `=`, or anything that does not parse. Two exceptions,
    dropped with a stderr note: client-side pool flags in IGNORED_CLIENT_PARAMS,
    such as Prisma's `?pgbouncer=true`, and `?schema=public`.

    `sslmode` keeps libpq's meaning: `require` encrypts but does not verify
    the server certificate (some drivers read it as verify-full); use
    `verify-full` with `sslrootcert` to verify.

    The result is a COMPLETE replacement environment for `subprocess.run(env=)`:
    the process environment minus every inherited PG* variable, plus the URL's.
    Do not merge it into another env, which would bring the PG* variables back.

    Every inherited PG* variable is dropped first: an ambient PGHOSTADDR
    outranks PGHOST, a stale PGDATABASE/PGUSER/PGPASSWORD would fill in
    whatever this URL omits, and PGSERVICE or PGPASSFILE could redirect the
    whole connection. `~/.pgpass` at its default path still applies.
    """
    scheme, sep, _ = conn.partition("://")
    if not sep or scheme.lower().split("+", 1)[0] not in ("postgresql", "postgres"):
        return None
    try:
        parsed = urllib.parse.urlsplit(conn)
        port = parsed.port  # raises ValueError on a non-numeric or multi-host port
        hostport = parsed.netloc.rpartition("@")[2]
        if hostport.startswith("["):
            # IPv6 literal; unquoted so a zone ID like %25eth0 becomes %eth0
            host = urllib.parse.unquote(hostport[1 : hostport.index("]")])
        else:
            host = urllib.parse.unquote(hostport.split(":", 1)[0])
    except ValueError:
        return None
    if "," in host:
        return None  # multi-host: one PGHOST/PGPORT pair can't express it

    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    if host:
        env["PGHOST"] = host
    if port is not None:
        env["PGPORT"] = str(port)
    if parsed.username:
        env["PGUSER"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        env["PGPASSWORD"] = urllib.parse.unquote(parsed.password)
    database = urllib.parse.unquote(parsed.path.lstrip("/"))
    if database:
        env["PGDATABASE"] = database

    # Split by hand: parse_qsl decodes `+` as a space, libpq does not.
    unknown, ignored = [], []
    for pair in parsed.query.split("&"):
        if not pair:
            continue  # a stray `&`
        key, sep, value = pair.partition("=")
        if not sep:
            return None  # libpq rejects a parameter with no `=`
        key = urllib.parse.unquote(key)
        value = urllib.parse.unquote(value)
        var = LIBPQ_PARAM_ENV.get(key)  # libpq's own keys are case-sensitive
        foreign = key.lower()
        if var is None and foreign in IGNORED_CLIENT_PARAMS:
            ignored.append(foreign)
        elif var is None and foreign in SCHEMA_PARAMS and value.strip().lower() == "public":
            ignored.append(foreign)
        elif var is None:
            unknown.append(foreign)
        elif key in ("host", "hostaddr", "port") and "," in value:
            return None  # one host only, as in the URL itself
        else:
            env[var] = value
    if unknown:
        # Never a value, and a name only from _NAMEABLE_PARAMS.
        keys = set(unknown)
        shown = sorted(keys & _NAMEABLE_PARAMS)
        rest = len(keys - _NAMEABLE_PARAMS)
        named = ", ".join(shown + ([f"{rest} other"] if rest else []))
        print(
            f"[psql_env] unknown connection parameter(s), not connecting: {named}",
            file=sys.stderr,
        )
        return None
    if ignored:
        print(
            "[psql_env] ignoring client-side parameter(s) psql does not use: "
            + ", ".join(sorted(set(ignored))),
            file=sys.stderr,
        )
    return env
