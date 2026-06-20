"""Fixtures. Needs a throwaway Postgres: TEST_DATABASE_URL is a superuser URL.

The suite (re)creates its own database, postgres_mcp_test, and the login role
mcp_reader (its password is reset to a test value).
"""

import os

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

import server

ADMIN_URL = os.environ.get("TEST_DATABASE_URL")
TEST_DB = "postgres_mcp_test"
READER = "mcp_reader"
READER_PASSWORD = "r"

SCHEMA = f"""
CREATE TABLE authors (id int PRIMARY KEY, name text NOT NULL);
CREATE TABLE books (
    id int PRIMARY KEY,
    author_id int NOT NULL REFERENCES authors(id),
    title text NOT NULL
);
CREATE INDEX books_author_idx ON books (author_id);
CREATE MATERIALIZED VIEW book_counts AS
    SELECT author_id, count(*) AS n FROM books GROUP BY author_id;
CREATE TABLE odd_values (d date, f float8, t text);
INSERT INTO authors VALUES (1, 'Ursula'), (2, 'Italo');
INSERT INTO books VALUES (1, 1, 'The Dispossessed'), (2, 2, 'Invisible Cities');
REFRESH MATERIALIZED VIEW book_counts;
INSERT INTO odd_values VALUES ('infinity', 'NaN', repeat('x', 5000));
GRANT USAGE ON SCHEMA public TO {READER};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {READER};
"""


def pytest_collection_modifyitems(items):
    if not ADMIN_URL:
        skip = pytest.mark.skip(reason="TEST_DATABASE_URL is not set")
        for item in items:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def admin_url():
    """Superuser URL for the freshly built test database."""
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER,)).fetchone():
            conn.execute(f"CREATE ROLE {READER}")
        conn.execute(f"ALTER ROLE {READER} LOGIN PASSWORD '{READER_PASSWORD}'")
    url = make_conninfo(ADMIN_URL, dbname=TEST_DB)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(SCHEMA)
    return url


@pytest.fixture(scope="session")
def reader_url(admin_url):
    return make_conninfo(admin_url, user=READER, password=READER_PASSWORD)


@pytest.fixture
def db(monkeypatch, reader_url):
    """The server module pointed at the reader role, with a fresh pool."""
    server._close_pool()
    monkeypatch.setattr(server, "DATABASE_URL", reader_url)
    yield server
    server._close_pool()
