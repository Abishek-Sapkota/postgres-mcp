# postgres-mcp

Read-only MCP server for PostgreSQL. It lets an MCP client (Claude Code, Claude Desktop, ...) inspect the schema and run queries.

## Tools

| Tool | What it does |
| --- | --- |
| `list_schemas` | Non-system schemas |
| `list_tables(schema="public")` | Tables and views with estimated row counts |
| `describe_table(table, schema="public")` | Columns, constraints, indexes |
| `query(sql)` | Runs one read-only query, returns `{columns, rows, truncated}` |
| `explain(sql)` | Query plan without running the query |

## Safety

- **Connect as a SELECT-only role.** This is required. The server refuses to run queries for superusers, `REPLICATION` roles, members of `pg_execute_server_program`, `pg_write_server_files` or `pg_signal_backend`, roles that can execute `dblink`, and logins whose current role differs from the login role (a role-level `SET role` default). A read-only transaction can't stop those from running shell commands (`COPY ... TO PROGRAM`), writing files, killing sessions or opening a second, writable session. The check runs on every call, so a grant made while the server runs is noticed.
- `query` runs your SQL through a server-side cursor (`DECLARE ... CURSOR FOR <sql>`). Only one SELECT/WITH/VALUES/TABLE statement is accepted. DO, COPY, NOTIFY, ANALYZE, SHOW, data-modifying CTEs and multiple statements are rejected, and only the capped rows leave the database.
- Every call runs in a read-only transaction that is always rolled back.
- Connections are pooled. Session-level advisory locks are released before a connection is reused.
- `explain` uses a fixed `EXPLAIN (FORMAT TEXT)`, so `ANALYZE` (which would run the query) is a syntax error.
- A `statement_timeout` limits each query (default 10 s). Results are capped at 200 rows, 2000 characters per cell and 50 000 characters of output.
- Use a direct connection, not pgbouncer in transaction mode. pgbouncer rejects or drops the `options` startup parameter that sets the timeout.

Example role:

```sql
CREATE ROLE mcp_reader LOGIN PASSWORD '...';
GRANT CONNECT ON DATABASE mydb TO mcp_reader;
GRANT USAGE ON SCHEMA public TO mcp_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO mcp_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO mcp_reader;
-- if the dblink extension is installed, the server refuses the role until you run:
-- REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;  -- or revoke the dblink* functions one by one
```

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `DATABASE_URL` | required | e.g. `postgresql://mcp_reader:pw@localhost:5432/mydb` |
| `PG_MCP_MAX_ROWS` | `200` | Row cap per result |
| `PG_MCP_TIMEOUT_MS` | `10000` | Statement timeout |
| `PG_MCP_POOL_SIZE` | `5` | Maximum pooled connections |
| `PG_MCP_LOG_LEVEL` | `INFO` | Log level |

Each tool call is logged to stderr with the tool name, duration, and row count or error class. For `query` and `explain` the line includes the first 200 characters of the SQL, including any literal values written in it. Result rows are not logged.

## Run

```bash
uv sync
uv run mcp dev server.py        # MCP Inspector, for manual testing
```

Add to Claude Code:

```bash
claude mcp add postgres \
  -e DATABASE_URL=postgresql://mcp_reader:pw@localhost:5432/mydb \
  -- uv run --directory /home/abi/stuff/postgres-mcp server.py
```

Then run `/mcp` in a session to check that it connected.

## HTTP mode

The default transport is stdio. Set `MCP_TRANSPORT=http` to serve Streamable HTTP at `/mcp`. The server exits at startup unless `MCP_API_TOKEN` or `OAUTH_ISSUER` is set. It speaks plain HTTP, so put a TLS proxy in front of it for anything beyond localhost.

| Variable | Default | |
| --- | --- | --- |
| `MCP_TRANSPORT` | `stdio` | `http` to serve over HTTP |
| `MCP_HOST` | `127.0.0.1` | Listen address |
| `MCP_PORT` | `8000` | Listen port |
| `MCP_PUBLIC_URL` | `http://localhost:<port>/mcp` | URL clients use. Its host is accepted in the `Host` header. |
| `MCP_API_TOKEN` | | API key mode: shared bearer token, at least 32 characters |
| `OAUTH_ISSUER` | | OAuth mode: issuer URL of the authorization server. Takes precedence over the API key |
| `OAUTH_AUDIENCE` | `MCP_PUBLIC_URL` | Required `aud` claim of the access token |
| `OAUTH_REQUIRED_SCOPE` | | Space-separated scopes the token must have |

API key:

```bash
export TOKEN=$(openssl rand -hex 32)
DATABASE_URL=postgresql://mcp_reader:pw@localhost:5432/mydb \
  MCP_TRANSPORT=http MCP_API_TOKEN=$TOKEN uv run server.py
```

OAuth: the server is a resource server only. It verifies JWT access tokens against the issuer's JWKS and checks issuer, audience, expiry and scopes. It reads `<issuer>/.well-known/openid-configuration` at startup.

```bash
DATABASE_URL=postgresql://mcp_reader:pw@localhost:5432/mydb \
  MCP_TRANSPORT=http OAUTH_ISSUER=https://auth.example.com/realms/demo \
  OAUTH_REQUIRED_SCOPE=mcp:read uv run server.py
```

Connect Claude Code to a server using an API key:

```bash
claude mcp add --transport http postgres http://localhost:8000/mcp \
  --header "Authorization: Bearer $TOKEN"
```

## Docker

Compose starts Postgres 17 with a sample `shop` schema and the `mcp_reader` role ([docker/init.sql](docker/init.sql)), plus the MCP server in HTTP mode. It is a demo setup: the database passwords are fixed and Postgres is not published to the host.

```bash
export MCP_API_TOKEN=$(openssl rand -hex 32)
docker compose up --build -d
claude mcp add --transport http postgres http://localhost:8000/mcp \
  --header "Authorization: Bearer $MCP_API_TOKEN"
docker compose down -v
```

The server is published on `127.0.0.1:8000`. Set `MCP_HOST_PORT` to use another port. The sample tables are in the `shop` schema, so call `list_tables` with `schema="shop"`.

To run the image against your own database:

```bash
docker build -t postgres-mcp .
docker run --rm -p 127.0.0.1:8000:8000 -e DATABASE_URL -e MCP_API_TOKEN postgres-mcp
```

Inside the container, `localhost` in `DATABASE_URL` means the container itself.

## Tests

The tests need a real Postgres and a superuser URL. Use a throwaway server: the suite drops and recreates the database `postgres_mcp_test`, and creates the role `mcp_reader` or resets its password.

```bash
docker run --rm -d --name pgmcp-pytest -e POSTGRES_PASSWORD=test -p 127.0.0.1:55433:5432 postgres:17
TEST_DATABASE_URL=postgresql://postgres:test@localhost:55433/postgres uv run pytest
docker stop pgmcp-pytest
```

Without `TEST_DATABASE_URL` all tests are skipped.

## Design decisions

- **Server-side cursor for `query`.** `DECLARE ... CURSOR FOR` accepts exactly one query, so Postgres itself rejects other commands and there is no SQL parser to get wrong. It also means only the fetched rows are sent to the server process.
- **Role check.** A read-only transaction blocks data changes, not everything a privileged role can do, such as running programs or writing server files. The server checks the role instead of trusting the configuration.
- **Always roll back.** A query can call functions that change session settings. Rolling back undoes them, so one call cannot affect the next one on the same pooled connection. Advisory locks survive a rollback and are released separately.
- **No HTTP without auth.** An open port would give database read access to anyone who can reach it, so the server exits instead of starting.
