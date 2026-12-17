import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, HTTPException, Request

ROLE_ADMIN = "rol_administrador"
ROLE_SUPERVISOR = "rol_supervisor"
ROLE_ANALYST = "rol_analista"
SESSION_COOKIE = "cobranzas_session"
SESSION_TTL_SECONDS = 12 * 60 * 60


@dataclass(frozen=True)
class Session:
    username: str
    role: str
    password: str
    expires_at: float


_sessions: dict[str, Session] = {}
_sessions_lock = threading.RLock()


def create_session_token(username: str, role: str, password: str = "") -> str:
    token = secrets.token_urlsafe(32)
    with _sessions_lock:
        _remove_expired_sessions()
        _sessions[token] = Session(
            username=username,
            role=role,
            password=password,
            expires_at=time.monotonic() + SESSION_TTL_SECONDS,
        )
    return token


def read_session_token(token: str | None) -> dict[str, str] | None:
    if not token:
        return None
    with _sessions_lock:
        session = _sessions.get(token)
        if session is None:
            return None
        if session.expires_at <= time.monotonic():
            del _sessions[token]
            return None
        return {"username": session.username, "role": session.role}


def get_session_credentials(request: Request) -> tuple[str, str]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Inicia sesión para continuar")
    with _sessions_lock:
        session = _sessions.get(token)
        if session is None or session.expires_at <= time.monotonic():
            if session is not None:
                del _sessions[token]
            raise HTTPException(status_code=401, detail="Inicia sesión para continuar")
        return session.username, session.password


def revoke_session(token: str | None) -> None:
    if token:
        with _sessions_lock:
            _sessions.pop(token, None)


def revoke_user_sessions(username: str) -> None:
    with _sessions_lock:
        expired_or_matching = [
            token
            for token, session in _sessions.items()
            if session.username == username or session.expires_at <= time.monotonic()
        ]
        for token in expired_or_matching:
            del _sessions[token]


def _remove_expired_sessions() -> None:
    now = time.monotonic()
    for token in [
        token for token, session in _sessions.items() if session.expires_at <= now
    ]:
        del _sessions[token]


def require_session(request: Request) -> dict[str, str]:
    user = read_session_token(request.cookies.get(SESSION_COOKIE))
    if user is None:
        raise HTTPException(status_code=401, detail="Inicia sesión para continuar")
    request.state.auth_user = user
    return user


def require_admin(user: dict[str, Any] = Depends(require_session)) -> dict[str, Any]:
    if user["role"] != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Tu rol tiene acceso de solo lectura")
    return user
