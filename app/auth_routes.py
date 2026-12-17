import logging

import psycopg2
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg2.extras import Json, RealDictCursor

from app.database import (
    get_connection,
    get_write_connection,
    open_identity_connection,
)
from app.schemas import (
    AssignableEntityRead,
    AuthenticatedUserRead,
    Base4ReviewPermissionUpdate,
    DatabaseAppUserAssignmentUpdate,
    DatabaseAppUserCreate,
    DatabaseAppUserRead,
    DatabaseAppUserUpdate,
    DatabaseLoginRequest,
)
from app.security import (
    ROLE_ADMIN,
    ROLE_ANALYST,
    ROLE_SUPERVISOR,
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    create_session_token,
    require_admin,
    require_session,
    revoke_session,
    revoke_user_sessions,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])


@router.post("/login", response_model=AuthenticatedUserRead)
def login(
    data: DatabaseLoginRequest,
    request: Request,
    response: Response,
) -> AuthenticatedUserRead:
    connection = None
    try:
        connection = open_identity_connection(data.username, data.password)
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """SELECT pg_has_role(current_user, %s, 'MEMBER') AS administrador,
                          pg_has_role(current_user, %s, 'MEMBER') AS supervisor,
                          pg_has_role(current_user, %s, 'MEMBER') AS analista""",
                (ROLE_ADMIN, ROLE_SUPERVISOR, ROLE_ANALYST),
            )
            memberships = cursor.fetchone()
    except psycopg2.OperationalError as exc:
        if getattr(exc, "pgcode", None) in {"28P01", "28000"}:
            raise HTTPException(
                status_code=401,
                detail="Usuario o contraseña incorrectos",
            ) from exc
        logger.exception("No se pudo validar la cuenta PostgreSQL")
        raise HTTPException(
            status_code=503,
            detail="No se pudo validar la cuenta contra PostgreSQL",
        ) from exc
    except psycopg2.errors.UndefinedObject as exc:
        raise HTTPException(
            status_code=503,
            detail="No están configurados los roles de aplicación en PostgreSQL",
        ) from exc
    finally:
        if connection is not None:
            connection.close()

    role = next(
        (
            role_name
            for role_name, is_member in (
                (ROLE_ADMIN, memberships["administrador"]),
                (ROLE_SUPERVISOR, memberships["supervisor"]),
                (ROLE_ANALYST, memberships["analista"]),
            )
            if is_member
        ),
        None,
    )
    if role is None:
        raise HTTPException(
            status_code=403,
            detail="La cuenta no tiene asignado un rol de la aplicación",
        )

    token = create_session_token(data.username, role, data.password)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )
    return AuthenticatedUserRead(username=data.username, role=role)


@router.get("/me", response_model=AuthenticatedUserRead)
def get_current_user(
    user: dict[str, str] = Depends(require_session),
) -> AuthenticatedUserRead:
    return AuthenticatedUserRead(**user)


def _validate_active_entities(cursor, entity_ids: list[int]) -> dict[int, str]:
    cursor.execute(
        "SELECT id_ue, nombre FROM cobranzas.unidad_ejecutora "
        "WHERE id_ue = ANY(%s) AND activo",
        (entity_ids,),
    )
    entities = {row["id_ue"]: row["nombre"] for row in cursor.fetchall()}
    if set(entities) != set(entity_ids):
        raise HTTPException(
            status_code=422,
            detail="Una o más entidades no existen o están inactivas",
        )
    return entities


@router.get(
    "/users",
    response_model=list[DatabaseAppUserRead],
    dependencies=[Depends(require_admin)],
)
def list_database_users(
    connection=Depends(get_connection),
) -> list[DatabaseAppUserRead]:
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """SELECT r.rolname AS username,
                          CASE
                            WHEN pg_has_role(r.rolname, %s, 'MEMBER') THEN %s
                            WHEN pg_has_role(r.rolname, %s, 'MEMBER') THEN %s
                            ELSE %s
                          END AS role,
                          r.rolcanlogin AS enabled,
                          COALESCE(p.habilitado, false) AS base4_review_enabled,
                          COALESCE(
                            array_agg(DISTINCT a.id_ue ORDER BY a.id_ue)
                              FILTER (WHERE a.id_ue IS NOT NULL),
                            ARRAY[]::integer[]
                          ) AS entity_ids,
                          COALESCE(
                            array_agg(DISTINCT ue.nombre ORDER BY ue.nombre)
                              FILTER (WHERE ue.id_ue IS NOT NULL),
                            ARRAY[]::text[]
                          ) AS entities
                     FROM pg_catalog.pg_roles r
                     LEFT JOIN cobranzas.app_user_entity a
                       ON a.username = r.rolname
                     LEFT JOIN cobranzas.unidad_ejecutora ue
                       ON ue.id_ue = a.id_ue
                     LEFT JOIN cobranzas.base4_revision_permiso p
                       ON p.username = r.rolname
                     WHERE r.rolname NOT IN (%s, %s, %s)
                      AND (
                            pg_has_role(r.rolname, %s, 'MEMBER')
                            OR pg_has_role(r.rolname, %s, 'MEMBER')
                            OR pg_has_role(r.rolname, %s, 'MEMBER')
                          )
                    GROUP BY r.rolname, r.rolcanlogin, p.habilitado
                    ORDER BY r.rolname""",
                (
                    ROLE_ADMIN,
                    ROLE_ADMIN,
                    ROLE_SUPERVISOR,
                    ROLE_SUPERVISOR,
                    ROLE_ANALYST,
                    ROLE_ADMIN,
                    ROLE_SUPERVISOR,
                    ROLE_ANALYST,
                    ROLE_ADMIN,
                    ROLE_SUPERVISOR,
                    ROLE_ANALYST,
                ),
            )
            return [DatabaseAppUserRead.model_validate(row) for row in cursor.fetchall()]
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "Falta aplicar migrations/011_base4_review_permissions.sql en PostgreSQL"
                if getattr(exc.diag, "table_name", None) == "base4_revision_permiso"
                else "Falta aplicar migrations/005_admin_user_management.sql en PostgreSQL"
            ),
        ) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=503,
            detail="Tu cuenta no tiene permisos para consultar la administración de usuarios.",
        ) from exc
    except psycopg2.Error as exc:
        logger.error("PostgreSQL user listing failed (SQLSTATE %s)", exc.pgcode)
        raise HTTPException(
            status_code=503,
            detail="No se pudo consultar la lista de usuarios en PostgreSQL.",
        ) from exc


@router.put(
    "/users/{username}/base4-review",
    dependencies=[Depends(require_admin)],
)
def update_base4_review_permission(
    username: str,
    data: Base4ReviewPermissionUpdate,
    request: Request,
    connection=Depends(get_write_connection),
) -> dict[str, bool | str]:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """SELECT CASE
                                WHEN pg_has_role(rolname, %s, 'MEMBER') THEN %s
                                WHEN pg_has_role(rolname, %s, 'MEMBER') THEN %s
                                WHEN pg_has_role(rolname, %s, 'MEMBER') THEN %s
                           END AS role,
                           rolcanlogin AS enabled
                         FROM pg_catalog.pg_roles
                        WHERE rolname = %s""",
                    (
                        ROLE_ADMIN,
                        ROLE_ADMIN,
                        ROLE_SUPERVISOR,
                        ROLE_SUPERVISOR,
                        ROLE_ANALYST,
                        ROLE_ANALYST,
                        username,
                    ),
                )
                account = cursor.fetchone()
                if account is None:
                    raise HTTPException(status_code=404, detail="No se encontró la cuenta")
                if account["role"] == ROLE_ADMIN:
                    raise HTTPException(
                        status_code=409,
                        detail="El administrador siempre conserva acceso a las alertas BASE4",
                    )
                if account["role"] not in (ROLE_ANALYST, ROLE_SUPERVISOR):
                    raise HTTPException(
                        status_code=409,
                        detail="La cuenta no tiene un rol de aplicación asignado",
                    )
                if not account["enabled"] and data.enabled:
                    raise HTTPException(
                        status_code=409,
                        detail="No se puede activar el permiso de una cuenta deshabilitada",
                    )

                cursor.execute(
                    """INSERT INTO cobranzas.base4_revision_permiso
                           (username, habilitado, actualizado_por)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (username) DO UPDATE
                           SET habilitado = EXCLUDED.habilitado,
                               actualizado_por = EXCLUDED.actualizado_por,
                               actualizado_en = now()""",
                    (username, data.enabled, request.state.auth_user["username"]),
                )
                cursor.execute(
                    """INSERT INTO cobranzas.erp_auditoria (accion, detalle)
                       VALUES ('BASE4_PERMISO_ACTUALIZADO', %s)""",
                    (
                        Json(
                            {
                                "usuario_objetivo": username,
                                "habilitado": data.enabled,
                                "administrador": request.state.auth_user["username"],
                            }
                        ),
                    ),
                )
        return {"username": username, "enabled": data.enabled}
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/011_base4_review_permissions.sql en PostgreSQL",
        ) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=503,
            detail="Tu cuenta no tiene permisos para cambiar este permiso.",
        ) from exc
    except psycopg2.Error as exc:
        logger.error("BASE4 permission update failed (SQLSTATE %s)", exc.pgcode)
        raise HTTPException(
            status_code=503,
            detail="No se pudo actualizar el permiso de revisión BASE4.",
        ) from exc


@router.get(
    "/users/assignable-entities",
    response_model=list[AssignableEntityRead],
    dependencies=[Depends(require_admin)],
)
def list_assignable_entities(
    connection=Depends(get_connection),
) -> list[AssignableEntityRead]:
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT id_ue, codigo, nombre FROM cobranzas.unidad_ejecutora "
                "WHERE activo ORDER BY nombre, codigo, id_ue"
            )
            return [
                AssignableEntityRead.model_validate(row)
                for row in cursor.fetchall()
            ]
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=503,
            detail="Tu cuenta no tiene permisos para consultar las entidades.",
        ) from exc


@router.post(
    "/users",
    response_model=DatabaseAppUserRead,
    status_code=201,
    dependencies=[Depends(require_admin)],
)
def create_database_user(
    data: DatabaseAppUserCreate,
    request: Request,
    connection=Depends(get_write_connection),
) -> DatabaseAppUserRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                entities = _validate_active_entities(cursor, data.entity_ids)
                cursor.execute(
                    "SELECT cobranzas.create_app_login(%s, %s, %s)",
                    (
                        data.username,
                        data.password.get_secret_value(),
                        data.role,
                    ),
                )
                for entity_id in data.entity_ids:
                    cursor.execute(
                        """INSERT INTO cobranzas.app_user_entity
                               (username, id_ue, assigned_by)
                           VALUES (%s, %s, %s)""",
                        (
                            data.username,
                            entity_id,
                            request.state.auth_user["username"],
                        ),
                    )
        logger.info(
            "Admin %s created PostgreSQL login %s with role %s",
            request.state.auth_user["username"],
            data.username,
            data.role,
        )
        return DatabaseAppUserRead(
            username=data.username,
            role=data.role,
            enabled=True,
            entity_ids=data.entity_ids,
            entities=[entities[entity_id] for entity_id in data.entity_ids],
        )
    except psycopg2.errors.DuplicateObject as exc:
        raise HTTPException(
            status_code=409,
            detail="Ya existe una cuenta PostgreSQL con ese usuario",
        ) from exc
    except psycopg2.errors.UndefinedFunction as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/005_admin_user_management.sql en PostgreSQL",
        ) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/005_admin_user_management.sql en PostgreSQL",
        ) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        logger.error(
            "PostgreSQL user creation permission denied (SQLSTATE %s)",
            exc.pgcode,
        )
        raise HTTPException(
            status_code=503,
            detail="Tu cuenta no tiene permisos de administración configurados.",
        ) from exc
    except psycopg2.errors.InvalidParameterValue as exc:
        raise HTTPException(status_code=422, detail=str(exc).splitlines()[0]) from exc
    except psycopg2.Error as exc:
        logger.error("PostgreSQL user creation failed (SQLSTATE %s)", exc.pgcode)
        raise HTTPException(
            status_code=503,
            detail="No se pudo completar la creación de la cuenta en PostgreSQL.",
        ) from exc


@router.patch(
    "/users/{username}",
    response_model=DatabaseAppUserRead,
    dependencies=[Depends(require_admin)],
)
def update_database_user(
    username: str,
    data: DatabaseAppUserUpdate,
    request: Request,
    connection=Depends(get_write_connection),
) -> DatabaseAppUserRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """SELECT CASE
                                WHEN pg_has_role(r.rolname, %s, 'MEMBER') THEN %s
                                WHEN pg_has_role(r.rolname, %s, 'MEMBER') THEN %s
                                WHEN pg_has_role(r.rolname, %s, 'MEMBER') THEN %s
                           END AS role,
                           r.rolcanlogin AS enabled
                         FROM pg_catalog.pg_roles r
                        WHERE r.rolname = %s""",
                    (
                        ROLE_ADMIN,
                        ROLE_ADMIN,
                        ROLE_SUPERVISOR,
                        ROLE_SUPERVISOR,
                        ROLE_ANALYST,
                        ROLE_ANALYST,
                        username,
                    ),
                )
                account = cursor.fetchone()
                if account is None:
                    raise HTTPException(status_code=404, detail="No se encontró la cuenta")
                if account["role"] == ROLE_ADMIN:
                    raise HTTPException(
                        status_code=403,
                        detail="No se puede modificar una cuenta administradora",
                    )
                if account["role"] not in (ROLE_ANALYST, ROLE_SUPERVISOR):
                    raise HTTPException(
                        status_code=409,
                        detail="La cuenta no tiene un rol de aplicación asignado",
                    )

                entities = _validate_active_entities(cursor, data.entity_ids)
                cursor.execute(
                    "SELECT cobranzas.manage_app_login(%s, %s, %s, %s, %s)",
                    (
                        username,
                        data.username,
                        data.password.get_secret_value() if data.password else None,
                        data.role,
                        data.enabled,
                    ),
                )
                cursor.execute(
                    "DELETE FROM cobranzas.app_user_entity WHERE username = %s",
                    (data.username,),
                )
                for entity_id in data.entity_ids:
                    cursor.execute(
                        """INSERT INTO cobranzas.app_user_entity
                               (username, id_ue, assigned_by)
                           VALUES (%s, %s, %s)""",
                        (
                            data.username,
                            entity_id,
                            request.state.auth_user["username"],
                        ),
                    )

        revoke_user_sessions(username)
        if data.username != username:
            revoke_user_sessions(data.username)
        logger.info(
            "Admin %s updated PostgreSQL login %s",
            request.state.auth_user["username"],
            data.username,
        )
        return DatabaseAppUserRead(
            username=data.username,
            role=data.role,
            enabled=data.enabled,
            entity_ids=data.entity_ids,
            entities=[entities[entity_id] for entity_id in data.entity_ids],
        )
    except psycopg2.errors.DuplicateObject as exc:
        raise HTTPException(
            status_code=409,
            detail="Ya existe una cuenta PostgreSQL con ese usuario",
        ) from exc
    except psycopg2.errors.UndefinedFunction as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/006_manage_app_users.sql en PostgreSQL",
        ) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/005_admin_user_management.sql en PostgreSQL",
        ) from exc
    except psycopg2.errors.UndefinedObject as exc:
        raise HTTPException(status_code=404, detail="No se encontró la cuenta") from exc
    except psycopg2.errors.InvalidParameterValue as exc:
        raise HTTPException(status_code=422, detail=str(exc).splitlines()[0]) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        logger.error(
            "PostgreSQL user management permission denied (SQLSTATE %s)",
            exc.pgcode,
        )
        raise HTTPException(
            status_code=503,
            detail="Tu cuenta no tiene permisos de administración configurados.",
        ) from exc
    except psycopg2.Error as exc:
        logger.error("PostgreSQL user update failed (SQLSTATE %s)", exc.pgcode)
        raise HTTPException(
            status_code=503,
            detail="No se pudo completar la actualización de la cuenta.",
        ) from exc


@router.put(
    "/users/{username}/entities",
    response_model=DatabaseAppUserRead,
    dependencies=[Depends(require_admin)],
)
def update_database_user_entities(
    username: str,
    data: DatabaseAppUserAssignmentUpdate,
    request: Request,
    connection=Depends(get_write_connection),
) -> DatabaseAppUserRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """SELECT CASE
                                WHEN pg_has_role(rolname, %s, 'MEMBER') THEN %s
                                WHEN pg_has_role(rolname, %s, 'MEMBER') THEN %s
                                WHEN pg_has_role(rolname, %s, 'MEMBER') THEN %s
                           END AS role,
                           rolcanlogin AS enabled
                         FROM pg_catalog.pg_roles
                        WHERE rolname = %s""",
                    (
                        ROLE_ADMIN,
                        ROLE_ADMIN,
                        ROLE_SUPERVISOR,
                        ROLE_SUPERVISOR,
                        ROLE_ANALYST,
                        ROLE_ANALYST,
                        username,
                    ),
                )
                account = cursor.fetchone()
                if account is None:
                    raise HTTPException(status_code=404, detail="No se encontró la cuenta")
                if account["role"] == ROLE_ADMIN:
                    raise HTTPException(
                        status_code=403,
                        detail="La cuenta administradora conserva acceso total",
                    )
                if account["role"] not in (ROLE_ANALYST, ROLE_SUPERVISOR):
                    raise HTTPException(
                        status_code=409,
                        detail="La cuenta no tiene un rol de aplicación asignado",
                    )
                entities = _validate_active_entities(cursor, data.entity_ids)
                cursor.execute(
                    "DELETE FROM cobranzas.app_user_entity WHERE username = %s",
                    (username,),
                )
                for entity_id in data.entity_ids:
                    cursor.execute(
                        """INSERT INTO cobranzas.app_user_entity
                               (username, id_ue, assigned_by)
                           VALUES (%s, %s, %s)""",
                        (
                            username,
                            entity_id,
                            request.state.auth_user["username"],
                        ),
                    )
        logger.info(
            "Admin %s updated entity access for PostgreSQL login %s",
            request.state.auth_user["username"],
            username,
        )
        return DatabaseAppUserRead(
            username=username,
            role=account["role"],
            enabled=account["enabled"],
            entity_ids=data.entity_ids,
            entities=[entities[entity_id] for entity_id in data.entity_ids],
        )
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/005_admin_user_management.sql en PostgreSQL",
        ) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        logger.error(
            "PostgreSQL user assignment permission denied (SQLSTATE %s)",
            exc.pgcode,
        )
        raise HTTPException(
            status_code=503,
            detail="Tu cuenta no tiene permisos para actualizar asignaciones.",
        ) from exc
    except psycopg2.Error as exc:
        logger.error("PostgreSQL user assignment failed (SQLSTATE %s)", exc.pgcode)
        raise HTTPException(
            status_code=503,
            detail="No se pudo actualizar la asignación en PostgreSQL.",
        ) from exc


@router.post("/logout")
def logout(request: Request, response: Response) -> dict[str, str]:
    revoke_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(
        key=SESSION_COOKIE,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )
    return {"status": "ok"}
