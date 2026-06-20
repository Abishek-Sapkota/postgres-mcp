import json
import logging

import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from psycopg.conninfo import make_conninfo

from conftest import READER


def rows(db, sql):
    return json.loads(db.query(sql))["rows"]


def test_list_schemas(db):
    assert json.loads(db.list_schemas()) == ["public"]


def test_list_tables(db):
    found = {r["name"]: r["type"] for r in json.loads(db.list_tables())}
    assert found == {
        "authors": "table",
        "books": "table",
        "book_counts": "materialized view",
        "odd_values": "table",
    }


def test_describe_table(db):
    out = json.loads(db.describe_table("books"))
    assert [c["name"] for c in out["columns"]] == ["id", "author_id", "title"]
    assert {"primary key", "foreign key"} <= {c["kind"] for c in out["constraints"]}
    assert "books_author_idx" in {i["name"] for i in out["indexes"]}


def test_describe_materialized_view(db):
    out = json.loads(db.describe_table("book_counts"))
    assert [c["name"] for c in out["columns"]] == ["author_id", "n"]


def test_describe_missing_table(db):
    with pytest.raises(ToolError, match="not found"):
        db.describe_table("nope")


def test_query(db):
    out = json.loads(db.query("SELECT id, name FROM authors ORDER BY id"))
    assert out == {"columns": ["id", "name"], "rows": [[1, "Ursula"], [2, "Italo"]], "truncated": False}


@pytest.mark.parametrize("sql", ["VALUES (1)", "WITH x AS (SELECT 1) SELECT * FROM x", "SELECT 1;"])
def test_query_other_forms(db, sql):
    assert rows(db, sql) == [[1]]


def test_explain(db):
    assert "Scan" in db.explain("SELECT * FROM authors")


def test_duplicate_column_names(db):
    out = json.loads(db.query("SELECT 1 AS a, 2 AS a"))
    assert out["columns"] == ["a", "a"]
    assert out["rows"] == [[1, 2]]


def test_like_percent(db):
    assert rows(db, "SELECT name FROM authors WHERE name LIKE '%su%'") == [["Ursula"]]


def test_row_truncation(db, monkeypatch):
    monkeypatch.setattr(db, "MAX_ROWS", 3)
    out = json.loads(db.query("SELECT generate_series(1, 10)"))
    assert out["rows"] == [[1], [2], [3]]
    assert out["truncated"] is True


def test_odd_values(db):
    ((d, f, t),) = rows(db, "SELECT d, f, t FROM odd_values")
    assert (d, f) == ("infinity", "nan")
    assert t.endswith("... <5000 chars>")
    assert len(t) < 2100


def test_output_truncation(db):
    out = db.query("SELECT repeat('x', 1000) FROM generate_series(1, 100)")
    assert "output cut at" in out


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO authors VALUES (3, 'x')",
        "DROP TABLE authors",
        "DO $$ BEGIN PERFORM 1; END $$",
        "COPY authors TO '/tmp/postgres_mcp_copy'",
        "NOTIFY channel",
        "ANALYZE",
        "select 1; select 2",
        "WITH d AS (DELETE FROM authors RETURNING *) SELECT * FROM d",
    ],
)
def test_query_rejects(db, sql):
    with pytest.raises(ToolError):
        db.query(sql)
    assert rows(db, "SELECT count(*) FROM authors") == [[2]]


@pytest.mark.parametrize(
    "sql",
    [
        "ANALYZE SELECT * FROM authors",
        "(ANALYZE) SELECT * FROM authors",
        "SELECT 1; SELECT 2",
        "SELECT 1; DROP TABLE authors",
    ],
)
def test_explain_rejects(db, sql):
    with pytest.raises(ToolError):
        db.explain(sql)
    assert rows(db, "SELECT count(*) FROM authors") == [[2]]


def test_statement_timeout(db, monkeypatch):
    monkeypatch.setattr(db, "TIMEOUT_MS", 100)  # the pool is created after this
    with pytest.raises(ToolError, match="QueryCanceled"):
        db.query("SELECT pg_sleep(5)")


def test_superuser_refused(db, monkeypatch, admin_url):
    monkeypatch.setattr(db, "DATABASE_URL", admin_url)
    for _ in range(2):  # a failed check must not be remembered as passed
        with pytest.raises(ToolError, match="superuser"):
            db.query("SELECT 1")


def test_connection_is_reused(db, monkeypatch):
    monkeypatch.setattr(db, "POOL_SIZE", 1)
    first = rows(db, "SELECT pg_backend_pid()")
    assert rows(db, "SELECT pg_backend_pid()") == first


def test_session_state_does_not_leak(db, monkeypatch):
    monkeypatch.setattr(db, "POOL_SIZE", 1)
    db.query("SELECT set_config('statement_timeout', '0', false), pg_advisory_lock(42)")
    assert rows(db, "SELECT current_setting('statement_timeout')") == [["10s"]]
    assert rows(db, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'") == [[0]]


def test_recovers_from_killed_connection(db, monkeypatch, admin_url):
    monkeypatch.setattr(db, "POOL_SIZE", 1)
    ((pid,),) = rows(db, "SELECT pg_backend_pid()")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
    assert rows(db, "SELECT pg_backend_pid()") != [[pid]]


def test_logging(db, caplog):
    db.log.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="postgres_mcp"):
            db.query("SELECT name FROM authors -- " + "p" * 300)
            with pytest.raises(ToolError):
                db.query("SELECT missing")
    finally:
        db.log.removeHandler(caplog.handler)
    ok, failed = [r.getMessage() for r in caplog.records if r.name == "postgres_mcp"][:2]
    assert "tool=query" in ok and "rows=2" in ok
    assert "Ursula" not in ok and "p" * 201 not in ok
    assert "error=UndefinedColumn" in failed


def test_role_default_set_role_refused(db, monkeypatch, admin_url):
    # A superuser login whose default `SET role` points at the reader would pass a
    # current_user-only check, then switch back inside a query.
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute("DROP ROLE IF EXISTS mcp_sneaky")
        conn.execute("CREATE ROLE mcp_sneaky LOGIN SUPERUSER PASSWORD 's'")
        conn.execute(f"ALTER ROLE mcp_sneaky SET role = {READER}")
    try:
        monkeypatch.setattr(db, "DATABASE_URL", make_conninfo(admin_url, user="mcp_sneaky", password="s"))
        with pytest.raises(ToolError, match="login role differs"):
            db.query("SELECT 1")
    finally:
        db._close_pool()
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute("DROP ROLE mcp_sneaky")


def test_dblink_refused(db, admin_url):
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS dblink")
    try:
        with pytest.raises(ToolError, match="dblink"):
            db.query("SELECT 1")
    finally:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute("DROP EXTENSION dblink")


@pytest.mark.parametrize("role", ["pg_execute_server_program", "pg_write_server_files", "pg_signal_backend"])
def test_grant_while_running_is_noticed(db, admin_url, role):
    db.query("SELECT 1")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f"GRANT {role} TO {READER}")
    try:
        with pytest.raises(ToolError, match=role):
            db.query("SELECT 1")
    finally:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(f"REVOKE {role} FROM {READER}")


def test_invalid_url_does_not_leak_password(db, monkeypatch, caplog):
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://u:SECRETPW%zz@localhost/db")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ToolError, match="not a valid connection string") as exc:
            db.query("SELECT 1")
    assert "SECRETPW" not in str(exc.value)
    assert exc.value.__context__ is None
    assert "SECRETPW" not in caplog.text


def test_url_options_are_kept(db, monkeypatch, reader_url):
    monkeypatch.setattr(db, "DATABASE_URL", make_conninfo(reader_url, options="-c search_path=pg_catalog"))
    assert rows(db, "SELECT current_setting('search_path')") == [["pg_catalog"]]
    assert rows(db, "SELECT current_setting('transaction_read_only')") == [["on"]]
