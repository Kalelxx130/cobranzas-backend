import logging
import os
from collections.abc import Iterator

import psycopg2
from fastapi import Depends, HTTPException, Request

from app.security import get_session_credentials, require_session
logger = logging.getLogger(__name__)


def _open_connection(
    request: Request, readonly: bool
) -> psycopg2.extensions.connection:
    connection = None
    try:
        required = {
            "host": os.getenv("PGHOST"),
            "dbname": os.getenv("PGDATABASE"),
        }
        missing = [key for key, value in required.items() if not value]
        if missing:
            raise HTTPException(
                status_code=503,
                detail="Configura PGHOST y PGDATABASE",
            )
        username, password = get_session_credentials(request)
        connection = psycopg2.connect(
            **required,
            user=username,
            password=password,
            port=os.getenv("PGPORT", "5432"),
            connect_timeout=5,
            application_name="cobranzas-backend",
        )
        connection.set_session(readonly=readonly)
    except HTTPException:
        raise
    except psycopg2.Error as exc:
        if connection is not None:
            connection.close()
        logger.exception("No se pudo conectar a PostgreSQL")
        raise HTTPException(status_code=503, detail="Base de datos no disponible") from exc
    return connection


def open_identity_connection(
    username: str, password: str, *, readonly: bool = True
) -> psycopg2.extensions.connection:
    required = {
        "host": os.getenv("PGHOST"),
        "dbname": os.getenv("PGDATABASE"),
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise HTTPException(
            status_code=503,
            detail="Configura PGHOST y PGDATABASE",
        )
    connection = psycopg2.connect(
        **required,
        user=username,
        password=password,
        port=os.getenv("PGPORT", "5432"),
        connect_timeout=5,
        application_name="cobranzas-login",
    )
    try:
        connection.set_session(readonly=readonly)
    except psycopg2.Error:
        connection.close()
        raise
    return connection


def get_connection(
    request: Request,
    _user: dict[str, str] = Depends(require_session),
) -> Iterator[psycopg2.extensions.connection]:
    connection = _open_connection(request, readonly=True)
    try:
        yield connection
    finally:
        connection.close()


def get_write_connection(
    request: Request,
    _user: dict[str, str] = Depends(require_session),
) -> Iterator[psycopg2.extensions.connection]:
    connection = _open_connection(request, readonly=False)
    try:
        yield connection
    finally:
        connection.close()
