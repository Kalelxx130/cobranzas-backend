from fastapi.testclient import TestClient
from starlette.requests import Request

from app.database import _open_connection
from app.main import app
from app.security import (
    ROLE_ANALYST,
    SESSION_COOKIE,
    create_session_token,
    read_session_token,
    revoke_session,
)


class FakeConnection:
    def __init__(self):
        self.readonly = None

    def set_session(self, readonly):
        self.readonly = readonly

    def close(self):
        pass


def test_health_does_not_require_a_database_connection():
    response = TestClient(app).get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_database_connection_uses_credentials_from_memory_session(monkeypatch):
    monkeypatch.setenv("PGHOST", "localhost")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("PGDATABASE", "cobranzas")
    monkeypatch.setenv("PGUSER", "shared-user")
    monkeypatch.setenv("PGPASSWORD", "shared-password")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://shared-user:shared-password@localhost/cobranzas",
    )
    token = create_session_token("operador", ROLE_ANALYST, "private-password")
    request = Request(
        {
            "type": "http",
            "headers": [(b"cookie", f"{SESSION_COOKIE}={token}".encode())],
        }
    )
    connection = FakeConnection()
    connect_arguments = {}

    def fake_connect(**kwargs):
        connect_arguments.update(kwargs)
        return connection

    monkeypatch.setattr("app.database.psycopg2.connect", fake_connect)
    try:
        opened_connection = _open_connection(request, readonly=True)

        assert opened_connection is connection
        assert connection.readonly is True
        assert connect_arguments["user"] == "operador"
        assert connect_arguments["password"] == "private-password"
        assert connect_arguments["host"] == "localhost"
        assert connect_arguments["dbname"] == "cobranzas"
        assert "shared-password" not in repr(read_session_token(token))
    finally:
        revoke_session(token)
