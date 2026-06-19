"""Read-only PostgreSQL MCP server.

Connection string comes from DATABASE_URL. It must point at a role that only
has SELECT: the server refuses superusers, REPLICATION roles, roles that can
run programs, write server files, signal other backends or use dblink, and
logins whose current role differs from the login role, because a read-only
transaction does not stop those. The check runs on every call.

Each query runs in a read-only transaction that is always rolled back, with a
statement timeout. User SQL goes through a server-side cursor, so only a single
SELECT/WITH/VALUES/TABLE statement is accepted (no DO, COPY, NOTIFY, ANALYZE),
and only the capped number of rows ever leaves the database.

Connections are pooled. Tool calls are logged to stderr.

Needs a direct connection, not pgbouncer in transaction mode (it rejects or
drops the `options` startup parameter).
"""

import atexit
import functools
import json
import logging
import math
import os
import sys
import threading
import time
from contextvars import ContextVar
from urllib.parse import urlparse
from decimal import Decimal

import psycopg
import uvicorn
from psycopg.rows import dict_row
from psycopg.types.string import TextLoader
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool, PoolTimeout, TooManyRequests
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

import auth

DATABASE_URL = os.environ.get("DATABASE_URL")
HTTP = os.environ.get("MCP_TRANSPORT", "stdio") == "http"
MAX_ROWS = int(os.environ.get("PG_MCP_MAX_ROWS", "200"))
TIMEOUT_MS = int(os.environ.get("PG_MCP_TIMEOUT_MS", "10000"))
MAX_CELL_CHARS = 2000
MAX_OUTPUT_CHARS = 50_000
POOL_SIZE = int(os.environ.get("PG_MCP_POOL_SIZE", "5"))
POOL_TIMEOUT_S = 10
POOL_MAX_WAITING = max(POOL_SIZE, 1) * 4
LOG_SQL_CHARS = 200

# Own stderr handler: stdout carries the stdio protocol.
log = logging.getLogger("postgres_mcp")
_handler = logging.StreamHandler(sys.stderr)
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
log.addHandler(_handler)
log.propagate = False
_level = os.environ.get("PG_MCP_LOG_LEVEL", "INFO").upper()
log.setLevel(_level if _level in logging.getLevelNamesMapping() else "INFO")

# Return these types as Postgres prints them: keeps 'infinity' dates readable
# and avoids lossy conversions.
TEXT_TYPES = ("date", "timestamp", "timestamptz", "time", "timetz", "interval", "numeric", "bytea")

DANGEROUS_ROLES = ("pg_execute_server_program", "pg_write_server_files", "pg_signal_backend")

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

mcp = MCPServer(
    "postgres",
    instructions=(
        "Read-only access to a PostgreSQL database. Use list_tables and "
        "describe_table to learn the schema before writing queries."
    ),
    **(auth.oauth_settings() if HTTP else {}),
)

ROLE_CHECK_SQL = """
SELECT r.rolname, r.rolsuper, r.rolreplication,
       {memberships},
       EXISTS (SELECT 1 FROM pg_proc p
               WHERE p.proname IN ('dblink_connect', 'dblink_connect_u', 'dblink')
                 AND has_function_privilege(r.rolname, p.oid, 'EXECUTE')) AS dblink
FROM pg_roles r
WHERE r.rolname IN (session_user, current_user)
""".format(
    memberships=", ".join(
        f"pg_has_role(r.rolname, '{d}', 'MEMBER') AS m{i}" for i, d in enumerate(DANGEROUS_ROLES)
    )
)


def _check_role(conn: psycopg.Connection) -> None:
    """Refuse roles a read-only transaction cannot contain.

    Runs on every call (one catalog query), so a grant made while the server
    runs is noticed. Checks both the login role and the current role: a
    superuser login with a default `SET role` would otherwise pass, then
    switch back with set_config('role', ...) inside a query.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT session_user = current_user AS same")
        if not cur.fetchone()["same"]:
            raise ToolError(
                "Refusing to run: the login role differs from the current role (a role "
                "default `SET role` is in effect). Log in directly as the SELECT-only role."
            )
        cur.execute(ROLE_CHECK_SQL)
        rows = cur.fetchall()
    for row in rows:
        user, superuser, replication, *flags, dblink = row.values()
        bad = [d for d, has in zip(DANGEROUS_ROLES, flags) if has]
        if replication:
            bad.append("REPLICATION (can create WAL-retaining slots)")
        if dblink:
            bad.append("EXECUTE on dblink (opens a second, writable session)")
        if superuser or bad:
            why = "is a superuser" if superuser else "has " + ", ".join(bad)
            raise ToolError(
                f"Refusing to run: role {user!r} {why}. A read-only transaction cannot stop "
                "that. Connect as a SELECT-only role."
            )


class _RedactPassword(logging.Filter):
    """Keep the DATABASE_URL password out of psycopg's own log messages."""

    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if self.secret in msg:
            record.msg, record.args = msg.replace(self.secret, "***"), None
        return True


def _connection_kwargs() -> dict:
    """Validate DATABASE_URL and build connection kwargs, keeping any options it sets."""
    try:
        params = conninfo_to_dict(DATABASE_URL)
    except psycopg.Error:
        params = None
    if params is None:
        # Raised outside the except block so libpq's message, which can quote the
        # password, is not even attached as __context__.
        raise ToolError("DATABASE_URL is not a valid connection string.")
    if params.get("password"):
        for name in ("psycopg", "psycopg.pool"):
            logging.getLogger(name).addFilter(_RedactPassword(params["password"]))
    ours = f"-c default_transaction_read_only=on -c statement_timeout={TIMEOUT_MS}"
    options = f"{params['options']} {ours}" if params.get("options") else ours
    return {"row_factory": dict_row, "options": options}


_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()


def _configure(conn: psycopg.Connection) -> None:
    conn.read_only = True
    for t in TEXT_TYPES:
        conn.adapters.register_loader(t, TextLoader)


def _reset(conn: psycopg.Connection) -> None:
    # Session-level advisory locks survive a rollback; don't let them outlive a call.
    conn.execute("SELECT pg_advisory_unlock_all()")
    conn.rollback()


def _get_pool() -> ConnectionPool:
    global _pool
    if not DATABASE_URL:
        raise ToolError("DATABASE_URL is not set.")
    with _pool_lock:
        if _pool is None:
            _pool = ConnectionPool(
                DATABASE_URL,
                kwargs=_connection_kwargs(),
                min_size=1,
                max_size=max(POOL_SIZE, 1),
                timeout=POOL_TIMEOUT_S,
                # Fail fast instead of piling up worker threads waiting for a connection.
                max_waiting=POOL_MAX_WAITING,
                configure=_configure,
                reset=_reset,
                check=ConnectionPool.check_connection,
                open=True,
            )
        return _pool


def _close_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
            _pool = None


atexit.register(_close_pool)


def _run(fn):
    """Call fn(conn) on a pooled connection; always roll back before returning it."""
    try:
        pool = _get_pool()
        conn = pool.getconn()
        try:
            _check_role(conn)
            return fn(conn)
        finally:
            try:
                conn.rollback()
            finally:
                pool.putconn(conn)  # a broken connection is discarded, not reused
    except TooManyRequests as e:
        raise ToolError("The database is busy: too many queries are waiting. Try again shortly.") from e
    except PoolTimeout as e:
        raise ToolError(
            f"No database connection within {POOL_TIMEOUT_S} s: the database is unreachable "
            "or all pooled connections are busy. The server log has connection errors."
        ) from e
    except psycopg.Error as e:
        raise ToolError(f"{type(e).__name__}: {str(e).strip()}") from e


_row_count: ContextVar[int | None] = ContextVar("row_count", default=None)


def _logged(fn):
    """Log each tool call: name, duration and row count or error class."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        sql = kwargs.get("sql", args[0] if args and fn.__name__ in ("query", "explain") else None)
        detail = "" if sql is None else f" sql={sql[:LOG_SQL_CHARS]!r}"
        _row_count.set(None)
        start = time.perf_counter()
        try:
            result = fn(*args, **kwargs)
        except Exception as e:
            ms = (time.perf_counter() - start) * 1000
            # Class name only: database error messages can quote row values.
            error = type(e.__cause__ or e).__name__
            log.warning("tool=%s ms=%.1f error=%s%s", fn.__name__, ms, error, detail)
            raise
        ms = (time.perf_counter() - start) * 1000
        log.info("tool=%s ms=%.1f rows=%s%s", fn.__name__, ms, _row_count.get(), detail)
        return result

    return wrapper


def _fetch_trusted(sql: str, params: tuple | None = None) -> list[dict]:
    """Run one of this server's own catalog queries."""

    def go(conn):
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    return _run(go)


def _clean(value):
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bytes, memoryview)):
        return f"<{len(value)} bytes>"
    if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
        return value[:MAX_CELL_CHARS] + f"... <{len(value)} chars>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, dict, str)):
        return value  # json/jsonb and arrays; strings handled above
    return str(value)


def _dump(obj) -> str:
    out = json.dumps(obj, default=str, allow_nan=False)
    if len(out) > MAX_OUTPUT_CHARS:
        out = out[:MAX_OUTPUT_CHARS] + f"\n... (output cut at {MAX_OUTPUT_CHARS} chars; select fewer columns or rows)"
    return out


@mcp.tool(annotations=READ_ONLY)
@_logged
def list_schemas() -> str:
    """List non-system schemas in the database."""
    rows = _fetch_trusted(
        """
        SELECT nspname AS schema FROM pg_namespace
        WHERE nspname NOT IN ('pg_catalog', 'information_schema')
          AND nspname NOT LIKE 'pg_toast%' AND nspname NOT LIKE 'pg_temp%'
        ORDER BY nspname
        """
    )
    _row_count.set(len(rows))
    return _dump([r["schema"] for r in rows])


@mcp.tool(annotations=READ_ONLY)
@_logged
def list_tables(schema: str = "public") -> str:
    """List tables and views in a schema, with estimated row counts."""
    rows = _fetch_trusted(
        """
        SELECT c.relname AS name,
               CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned table'
                              WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view'
                              WHEN 'f' THEN 'foreign table' END AS type,
               GREATEST(c.reltuples, 0)::bigint AS estimated_rows
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
        ORDER BY c.relname
        """,
        (schema,),
    )
    _row_count.set(len(rows))
    return _dump(rows)


@mcp.tool(annotations=READ_ONLY)
@_logged
def describe_table(table: str, schema: str = "public") -> str:
    """Show columns, constraints and indexes of a table, view or materialized view."""

    def go(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type,
                       NOT a.attnotnull AS nullable, pg_get_expr(d.adbin, d.adrelid) AS default
                FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum
                """,
                (schema, table),
            )
            cols = cur.fetchall()
            if not cols:
                return None
            cur.execute(
                """
                SELECT con.conname AS name, con.contype AS kind,
                       pg_get_constraintdef(con.oid) AS definition
                FROM pg_constraint con
                JOIN pg_class c ON c.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = %s AND c.relname = %s
                ORDER BY con.contype, con.conname
                """,
                (schema, table),
            )
            constraints = cur.fetchall()
            cur.execute(
                "SELECT indexname AS name, indexdef AS definition FROM pg_indexes "
                "WHERE schemaname = %s AND tablename = %s ORDER BY indexname",
                (schema, table),
            )
            return {"columns": cols, "constraints": constraints, "indexes": cur.fetchall()}

    result = _run(go)
    if result is None:
        raise ToolError(f"Table {schema}.{table} not found. Use list_tables to see names.")
    kinds = {"p": "primary key", "f": "foreign key", "u": "unique", "c": "check", "x": "exclusion"}
    for con in result["constraints"]:
        con["kind"] = kinds.get(con["kind"], con["kind"])
    _row_count.set(len(result["columns"]))
    return _dump(result)


@mcp.tool(annotations=READ_ONLY)
@_logged
def query(sql: str) -> str:
    """Run one read-only query (SELECT, WITH, VALUES or TABLE) and return the rows.

    Returns {"columns": [...], "rows": [[...]], "truncated": bool}. Results are
    capped, so use LIMIT and aggregates instead of pulling whole tables. Only a
    single statement is accepted; SHOW, EXPLAIN, DO and COPY are not. Use the
    explain tool for query plans and current_setting('name') for settings.
    """

    def go(conn):
        # A named (server-side) cursor wraps the SQL in DECLARE ... CURSOR FOR,
        # which accepts exactly one query and streams only what we fetch.
        with conn.cursor(name="mcp_query", row_factory=psycopg.rows.tuple_row) as cur:
            cur.execute(sql)
            rows = cur.fetchmany(MAX_ROWS + 1)
            columns = [d.name for d in cur.description]
        return columns, rows

    columns, rows = _run(go)
    _row_count.set(min(len(rows), MAX_ROWS))
    return _dump(
        {
            "columns": columns,
            "rows": [[_clean(v) for v in row] for row in rows[:MAX_ROWS]],
            "truncated": len(rows) > MAX_ROWS,
        }
    )


@mcp.tool(annotations=READ_ONLY)
@_logged
def explain(sql: str) -> str:
    """Show the planner's query plan for one statement without running it."""

    def go(conn):
        with conn.cursor() as cur:
            # Fixed option list: a leading "ANALYZE" in sql becomes a syntax
            # error instead of executing the statement. prepare=True makes
            # Postgres reject a second command.
            cur.execute(f"EXPLAIN (FORMAT TEXT) {sql}", prepare=True)
            return cur.fetchall()

    plan = _run(go)
    _row_count.set(len(plan))
    return "\n".join(r["QUERY PLAN"] for r in plan)


def serve_http() -> None:
    """Serve over Streamable HTTP. Refuses to start without authentication."""
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "8000"))
    public_url = os.environ.get("MCP_PUBLIC_URL", f"http://localhost:{port}/mcp")
    api_token = os.environ.get("MCP_API_TOKEN")
    oauth = bool(os.environ.get("OAUTH_ISSUER"))

    if not (oauth or api_token):
        sys.exit("Refusing to serve HTTP without auth: set OAUTH_ISSUER or MCP_API_TOKEN.")
    if api_token and len(api_token) < 32:
        sys.exit("MCP_API_TOKEN is too short; generate one with: openssl rand -hex 32")

    # Only accept requests addressed to our own host name (DNS rebinding guard).
    public_host = urlparse(public_url).netloc
    security = TransportSecuritySettings(
        allowed_hosts=[public_host, "localhost:*", "127.0.0.1:*"],
        allowed_origins=[f"{urlparse(public_url).scheme}://{public_host}", "http://localhost:*"],
    )
    app = mcp.streamable_http_app(host=host, transport_security=security)
    if not oauth:
        app = auth.ApiKeyMiddleware(app, api_token)
    print(f"MCP over HTTP at {public_url} ({'OAuth' if oauth else 'API key'} auth)", file=sys.stderr)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    serve_http() if HTTP else mcp.run()
