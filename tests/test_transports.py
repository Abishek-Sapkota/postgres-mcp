"""Run server.py as a real process over HTTP and stdio."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2 as httpx
import pytest

SERVER = str(Path(__file__).resolve().parent.parent / "server.py")
TOKEN = "t" * 32
HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


def server_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "OAUTH_", "PG_MCP_"))}
    env.update(extra)
    return env


@pytest.fixture(scope="module")
def http_url(reader_url, tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = server_env(
        DATABASE_URL=reader_url, MCP_TRANSPORT="http", MCP_PORT=str(port), MCP_API_TOKEN=TOKEN
    )
    log_path = tmp_path_factory.mktemp("http") / "server.log"
    with open(log_path, "w") as log:
        proc = subprocess.Popen([sys.executable, SERVER], env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                assert proc.poll() is None, log_path.read_text()
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                pytest.fail("server did not start: " + log_path.read_text())
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            proc.terminate()
            proc.wait(timeout=10)


@pytest.mark.parametrize("auth", [{}, {"Authorization": "Bearer wrong"}])
def test_http_requires_token(http_url, auth):
    assert httpx.post(http_url, json=INITIALIZE, headers=HEADERS | auth).status_code == 401


def test_http_with_token(http_url):
    headers = HEADERS | {"Authorization": f"Bearer {TOKEN}"}
    response = httpx.post(http_url, json=INITIALIZE, headers=headers)
    assert response.status_code == 200
    assert "postgres" in response.text


def test_http_refuses_to_start_without_auth():
    proc = subprocess.run(
        [sys.executable, SERVER],
        env=server_env(MCP_TRANSPORT="http"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "Refusing to serve HTTP without auth" in proc.stderr


def test_stdio_logs_go_to_stderr(reader_url):
    proc = subprocess.Popen(
        [sys.executable, SERVER],
        env=server_env(DATABASE_URL=reader_url),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def send(message):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    try:
        send(INITIALIZE)
        assert json.loads(proc.stdout.readline())["id"] == 1
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        call = {"name": "query", "arguments": {"sql": "SELECT 41 + 1"}}
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call})
        reply = json.loads(proc.stdout.readline())  # fails if a log line is on stdout
        assert "42" in reply["result"]["content"][0]["text"]
        rest, err = proc.communicate(timeout=30)
    finally:
        proc.kill()
    assert "tool=query" not in rest
    assert "tool=query" in err
