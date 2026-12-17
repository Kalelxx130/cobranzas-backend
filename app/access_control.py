import psycopg2
from fastapi import Depends, HTTPException
from psycopg2.extras import RealDictCursor

from app.database import get_connection
from app.security import ROLE_ADMIN, require_session


def get_entity_scope(
    user: dict[str, str] = Depends(require_session),
    connection=Depends(get_connection),
) -> list[int] | None:
    if user["role"] == ROLE_ADMIN:
        return None

    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT id_ue FROM cobranzas.app_user_entity "
                "WHERE username = %s ORDER BY id_ue",
                (user["username"],),
            )
            return [row["id_ue"] for row in cursor.fetchall()]
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/005_admin_user_management.sql en PostgreSQL",
        ) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=503,
            detail="Tu cuenta no tiene permisos para leer las asignaciones de entidades.",
        ) from exc
