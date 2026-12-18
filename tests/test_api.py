from datetime import date
from fastapi.testclient import TestClient
from decimal import Decimal
import psycopg2
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.access_control import get_entity_scope
from app.database import get_connection, get_write_connection
from app.erp_operations import _previous_months
from app.main import app
from app.routes import (
    _month_closing_check,
    get_month_options,
    update_month_contract,
)
from app.schemas import ContractCreate, MonthContractUpdate
from app.security import (
    ROLE_ADMIN,
    ROLE_ANALYST,
    ROLE_SUPERVISOR,
    SESSION_COOKIE,
    create_session_token,
    read_session_token,
    revoke_session,
    require_session,
)


class FakeCursor:
    def __init__(self, results):
        self.results = iter(results)
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, parameters=None):
        self.statements.append((query, parameters))

    def fetchone(self):
        return next(self.results)

    def fetchall(self):
        return next(self.results)


class FakeConnection:
    def __init__(self, results):
        self.cursor_instance = FakeCursor(results)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def cursor(self, cursor_factory=None):
        return self.cursor_instance

    def close(self):
        pass


def test_contract_create_accepts_serums_as_an_independent_regime():
    contract = ContractCreate(
        dni="12345678",
        nombre="Persona de prueba",
        entidad="DIRIS",
        contrato="CT-1",
        regimen="SERUMS",
        cuotas_total=12,
        importe_cuota=Decimal("100"),
        tipo_venta="PLANILLA SERUMS",
    )

    assert contract.regimen == "SERUMS"


def test_month_options_include_operational_states_and_details():
    connection = FakeConnection([{"estado": "ABIERTO"}, [], []])

    options = get_month_options("202612", connection)

    assert options.estados_mensuales[0].value == "PLANILLA_VISO"
    assert options.estados_mensuales[-1].value == "PROCESO_ANULACION"
    assert any(option.value == "SIN_DSCTO_VISO" for option in options.detalles_mes)
    assert any(
        option.value == "DSCTO_FRACCIONADO_MOTIVO"
        for option in options.detalles_mes
    )


def test_month_contract_update_saves_classification_separately():
    connection = FakeConnection(
        [
            {"estado": "ABIERTO"},
            {
                "importe_enviado": Decimal("100.00"),
                "estado_mensual": None,
                "mes_detalle": None,
            },
            {"valid": True},
        ]
    )
    data = MonthContractUpdate(
        estado_trabajador="EXCLUIDO",
        id_motivo=4,
        estado_mensual="SUSPENDIDO_VISO",
        mes_detalle="SIN_DSCTO_VISO",
    )

    result = update_month_contract("202612", 55, data, connection, None)

    assert result == {"status": "ok"}
    update_sql, parameters = connection.cursor_instance.statements[-1]
    assert "estado_mensual = %s" in update_sql
    assert "mes_detalle = %s" in update_sql
    assert parameters[-3:] == (
        "SUSPENDIDO_VISO",
        "SIN_DSCTO_VISO",
        55,
    )


def test_month_contract_update_preserves_unsubmitted_classification():
    connection = FakeConnection(
        [
            {"estado": "ABIERTO"},
            {
                "importe_enviado": Decimal("100.00"),
                "estado_mensual": "PLANILLA_VISO",
                "mes_detalle": "SIN_DSCTO_VISO",
            },
            {"valid": True},
        ]
    )
    data = MonthContractUpdate(estado_trabajador="EXCLUIDO", id_motivo=4)

    update_month_contract("202612", 55, data, connection, None)

    _, parameters = connection.cursor_instance.statements[-1]
    assert parameters[-3:] == (
        "PLANILLA_VISO",
        "SIN_DSCTO_VISO",
        55,
    )


def test_month_contract_cannot_stay_pago_directo_observado_consecutively():
    connection = FakeConnection(
        [
            {"estado": "ABIERTO"},
            {
                "id_operacion": 81,
                "importe_enviado": Decimal("100.00"),
                "estado_mensual": None,
                "mes_detalle": None,
            },
            {"exists": 1},
        ]
    )
    data = MonthContractUpdate(
        estado_trabajador="SIN_CONFIRMAR",
        estado_mensual="PAGO_DIRECTO_OBSERVADO",
    )

    with pytest.raises(HTTPException) as error:
        update_month_contract("202612", 55, data, connection, None)

    assert error.value.status_code == 409
    assert "no puede mantenerse" in error.value.detail
    _, adjacent_periods = connection.cursor_instance.statements[-1]
    assert adjacent_periods == ("202611", "202701", 81)


def test_workers_requires_session():
    app.dependency_overrides.pop(require_session, None)
    client = TestClient(app)
    try:
        response = client.get(
            "/api/v1/workers",
            headers={"X-API-Key": "legacy-shared-key"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
    assert response.json() == {"detail": "Inicia sesión para continuar"}


def test_home_serves_admin_dashboard():
    client = TestClient(app)

    response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Fuente principal: PostgreSQL" in response.text
    assert 'id="login-form"' in response.text
    assert 'id="api-key"' not in response.text


def test_postgres_login_creates_http_only_session_and_logout(monkeypatch):
    app.dependency_overrides.pop(require_session, None)
    connection = FakeConnection(
        [{"administrador": False, "supervisor": True, "analista": True}]
    )
    protected_connection = FakeConnection(
        [[{"id_ue": 3}], {"total": 0, "total_trabajadores": 0}, []]
    )
    app.dependency_overrides[get_connection] = lambda: protected_connection
    monkeypatch.setattr(
        "app.auth_routes.open_identity_connection",
        lambda username, password: connection,
    )
    client = TestClient(app)
    try:
        response = client.post(
            "/api/v1/auth/login",
            json={"username": "operador", "password": "no-log"},
        )

        assert response.status_code == 200
        assert response.json() == {
            "username": "operador",
            "role": ROLE_SUPERVISOR,
        }
        cookie = response.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie
        assert "no-log" not in cookie
        assert connection.cursor_instance.statements[0][1] == (
            ROLE_ADMIN,
            ROLE_SUPERVISOR,
            ROLE_ANALYST,
        )

        session_response = client.get("/api/v1/auth/me")
        assert session_response.status_code == 200
        assert session_response.json() == response.json()
        protected_response = client.get("/api/v1/workers?limit=5&offset=0")
        assert protected_response.status_code == 200

        logout_response = client.post("/api/v1/auth/logout")
        assert logout_response.status_code == 200
        assert client.get("/api/v1/auth/me").status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_database_login_requires_an_allowed_postgres_role(monkeypatch):
    app.dependency_overrides.pop(require_session, None)
    connection = FakeConnection(
        [{"administrador": False, "supervisor": False, "analista": False}]
    )
    monkeypatch.setattr(
        "app.auth_routes.open_identity_connection",
        lambda username, password: connection,
    )
    try:
        response = TestClient(app).post(
            "/api/v1/auth/login",
            json={"username": "sin-rol", "password": "no-log"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "La cuenta no tiene asignado un rol de la aplicación"
    )


def test_backend_account_can_login_when_assigned_an_application_role(monkeypatch):
    connection = FakeConnection(
        [{"administrador": True, "supervisor": False, "analista": False}]
    )
    monkeypatch.setattr(
        "app.auth_routes.open_identity_connection",
        lambda username, password: connection,
    )
    try:
        response = TestClient(app).post(
            "/api/v1/auth/login",
            json={"username": "cristian", "password": "ClaveValidaNoRegistrada"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {"username": "cristian", "role": ROLE_ADMIN}


def test_database_login_rejects_invalid_password(monkeypatch):
    app.dependency_overrides.pop(require_session, None)

    class InvalidPasswordError(psycopg2.OperationalError):
        @property
        def pgcode(self):
            return "28P01"

    def reject_login(username, password):
        raise InvalidPasswordError("invalid password")

    monkeypatch.setattr(
        "app.auth_routes.open_identity_connection",
        reject_login,
    )
    try:
        response = TestClient(app).post(
            "/api/v1/auth/login",
            json={"username": "operador", "password": "incorrecta"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
    assert response.json()["detail"] == "Usuario o contraseña incorrectos"


def test_write_endpoints_are_read_only_for_supervisor():
    app.dependency_overrides.pop(require_session, None)
    client = TestClient(app)
    app.dependency_overrides[get_connection] = lambda: FakeConnection(
        [(True, ROLE_SUPERVISOR)]
    )
    client.cookies.set(
        SESSION_COOKIE,
        create_session_token("supervisor", ROLE_SUPERVISOR),
    )
    try:
        response = client.post(
            "/api/v1/checks",
            json={
                "entidad": "DIRIS",
                "numero_cheque": "123",
                "importe_bruto": "100",
                "retencion_pct": "0",
            },
        )
        preview_response = client.post(
            "/api/v1/remittances/preview",
            files={"file": ("remesa.xlsx", b"contenido", "application/octet-stream")},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json()["detail"] == "Tu rol tiene acceso de solo lectura"
    assert preview_response.status_code == 403


def test_revoked_account_session_is_rejected():
    app.dependency_overrides.pop(require_session, None)
    client = TestClient(app)
    token = create_session_token("analista", ROLE_ANALYST)
    client.cookies.set(SESSION_COOKIE, token)
    revoke_session(token)
    try:
        response = client.get("/api/v1/auth/me")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
    assert response.json() == {"detail": "Inicia sesión para continuar"}


def test_session_token_rejects_tampering():
    token = create_session_token("analista", ROLE_ANALYST)

    assert read_session_token(token) == {
        "username": "analista",
        "role": ROLE_ANALYST,
    }
    assert read_session_token(token + "tampered") is None


def test_month_closing_check_blocks_pending_contracts_and_missing_deposits():
    cursor = FakeCursor(
        [
            {"contratos": 3, "contratos_pendientes": 1},
            [
                {
                    "id_ue": 4,
                    "nombre": "Unidad A",
                    "importe_descontado": Decimal("80.00"),
                    "importe_depositado": Decimal("60.00"),
                    "depositos": 1,
                    "fecha_envio": None,
                },
                {
                    "id_ue": 5,
                    "nombre": "Unidad B",
                    "importe_descontado": Decimal("20.00"),
                    "importe_depositado": Decimal("0.00"),
                    "depositos": 0,
                    "fecha_envio": date(2026, 1, 5),
                },
            ],
        ]
    )

    check = _month_closing_check(cursor, "202601", None)

    assert check.puede_cerrar is False
    assert check.contratos_pendientes == 1
    assert check.unidades_sin_deposito == 1
    assert check.unidades_sin_presentacion == ["Unidad A"]
    assert [item.diferencia for item in check.diferencias] == [
        Decimal("20.00"),
        Decimal("20.00"),
    ]


def test_month_closing_check_keeps_missing_presentation_and_amount_mismatch_as_warnings():
    cursor = FakeCursor(
        [
            {"contratos": 1, "contratos_pendientes": 0},
            [
                {
                    "id_ue": 4,
                    "nombre": "Unidad A",
                    "importe_descontado": Decimal("80.00"),
                    "importe_depositado": Decimal("60.00"),
                    "depositos": 1,
                    "fecha_envio": None,
                }
            ],
        ]
    )

    check = _month_closing_check(cursor, "202601", None)

    assert check.puede_cerrar is True
    assert check.unidades_sin_presentacion == ["Unidad A"]
    assert check.diferencias[0].diferencia == Decimal("20.00")


def test_only_supervisor_can_close_and_only_admin_can_reopen_month():
    app.dependency_overrides.clear()
    app.dependency_overrides[get_write_connection] = lambda: FakeConnection(
        [{"periodo": "202601", "estado": "ABIERTO", "cerrado_en": None, "cerrado_por": None}]
    )
    app.dependency_overrides[get_entity_scope] = lambda: None
    client = TestClient(app)
    try:
        client.cookies.set(
            SESSION_COOKIE,
            create_session_token("administrador", ROLE_ADMIN),
        )
        close_response = client.post("/api/v1/months/202601/close")

        client.cookies.set(
            SESSION_COOKIE,
            create_session_token("analista", ROLE_ANALYST),
        )
        analyst_reopen_response = client.post("/api/v1/months/202601/reopen")

        client.cookies.set(
            SESSION_COOKIE,
            create_session_token("administrador", ROLE_ADMIN),
        )
        admin_reopen_response = client.post("/api/v1/months/202601/reopen")
    finally:
        app.dependency_overrides.clear()

    assert close_response.status_code == 403
    assert close_response.json()["detail"] == "Solo un supervisor puede aperturar o cerrar meses."
    assert analyst_reopen_response.status_code == 403
    assert admin_reopen_response.status_code == 200
    assert admin_reopen_response.json()["estado"] == "ABIERTO"


def test_list_workers_filters_and_returns_contract_financials(monkeypatch):
    connection = FakeConnection(
        [
            {"total": 2, "total_trabajadores": 1},
            [
                {
                    "id_trabajador": 7,
                    "id_operacion": 12,
                    "dni": "12345678",
                    "apellido_paterno": "Pérez",
                    "apellido_materno": "López",
                    "nombres": "Ana",
                    "fecha_contrato": "2026-01-15",
                    "cuotas_pagadas": 3,
                    "cuotas_pendientes": 9,
                    "requiere_revision": False,
                    "regimen": "NOM",
                    "entidad": "DIRIS LIMA ESTE",
                    "contrato": "C-100",
                    "monto_total": "1980.00",
                    "saldo_pendiente": "1650.00",
                    "activo": True,
                },
                {
                    "id_trabajador": 7,
                    "id_operacion": 11,
                    "dni": "12345678",
                    "apellido_paterno": "Pérez",
                    "apellido_materno": "López",
                    "nombres": "Ana",
                    "fecha_contrato": "2021-12-01",
                    "cuotas_pagadas": None,
                    "cuotas_pendientes": None,
                    "requiere_revision": True,
                    "regimen": "NOM",
                    "entidad": "DIRIS LIMA ESTE",
                    "contrato": "C-099",
                    "monto_total": "2970.00",
                    "saldo_pendiente": "2970.00",
                    "activo": True,
                },
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        client = TestClient(app)
        response = client.get(
            "/api/v1/workers?search=12345678&activo=true&limit=10&offset=0",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "id_trabajador": 7,
                "id_operacion": 12,
                "dni": "12345678",
                "apellido_paterno": "Pérez",
                "apellido_materno": "López",
                "nombres": "Ana",
                "fecha_contrato": "2026-01-15",
                "cuotas_pagadas": 3,
                "cuotas_pendientes": 9,
                "requiere_revision": False,
                "regimen": "NOM",
                "entidad": "DIRIS LIMA ESTE",
                "contrato": "C-100",
                "monto_total": "1980.00",
                "saldo_pendiente": "1650.00",
                "activo": True,
            },
            {
                "id_trabajador": 7,
                "id_operacion": 11,
                "dni": "12345678",
                "apellido_paterno": "Pérez",
                "apellido_materno": "López",
                "nombres": "Ana",
                "fecha_contrato": "2021-12-01",
                "cuotas_pagadas": None,
                "cuotas_pendientes": None,
                "requiere_revision": True,
                "regimen": "NOM",
                "entidad": "DIRIS LIMA ESTE",
                "contrato": "C-099",
                "monto_total": "2970.00",
                "saldo_pendiente": "2970.00",
                "activo": True,
            },
        ],
        "total": 2,
        "total_trabajadores": 1,
        "limit": 10,
        "offset": 0,
    }
    count_sql, count_params = connection.cursor_instance.statements[0]
    assert "w.dni::text ILIKE %s" in count_sql
    assert "count(DISTINCT w.id_trabajador)" in count_sql
    assert count_params == ["%12345678%"] * 8 + [True]
    list_sql, _ = connection.cursor_instance.statements[1]
    assert "LEFT JOIN cobranzas.operacion o" in list_sql
    assert "CASE WHEN o.requiere_revision THEN NULL" in list_sql
    assert "GREATEST(o.cuotas_total - o.cuotas_pagadas, 0)" in list_sql
    assert "o.monto_total::text AS monto_total" in list_sql


def test_list_worker_people_returns_one_row_per_person(monkeypatch):
    connection = FakeConnection(
        [
            {"total": 1},
            [
                {
                    "id_trabajador": 7,
                    "dni": "12345678",
                    "nombre": "Ana Pérez López",
                    "entidades": 2,
                    "contratos": 3,
                    "activo": True,
                }
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        client = TestClient(app)
        response = client.get(
            "/api/v1/workers/people?limit=10&offset=0",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "id_trabajador": 7,
                "dni": "12345678",
                "nombre": "Ana Pérez López",
                "entidades": 2,
                "contratos": 3,
                "activo": True,
            }
        ],
        "total": 1,
        "limit": 10,
        "offset": 0,
    }
    count_sql = connection.cursor_instance.statements[0][0]
    list_sql = connection.cursor_instance.statements[1][0]
    assert "count(DISTINCT w.id_trabajador) AS total" in count_sql
    assert "GROUP BY w.id_trabajador" in list_sql


def test_get_worker_details_includes_related_contracts(monkeypatch):
    connection = FakeConnection(
        [
            {
                "id_trabajador": 7,
                "dni": "12345678",
                "apellido_paterno": "Pérez",
                "apellido_materno": "López",
                "nombres": "Ana",
                "activo": True,
            },
            [
                {
                    "id_contrato": 21,
                    "id_operacion": 31,
                    "contrato": "C-100",
                    "entidad": "DIRIS LIMA ESTE",
                    "regimen": "NOM",
                    "fecha_contrato": "2026-01-15",
                    "cuotas_total": 12,
                    "cuotas_pagadas": 3,
                    "cuotas_pendientes": 9,
                    "requiere_revision": False,
                    "monto_total": "1980.00",
                    "saldo_pendiente": "1485.00",
                    "estado": "VIGENTE",
                }
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    app.dependency_overrides[get_entity_scope] = lambda: [3]
    try:
        client = TestClient(app)
        response = client.get(
            "/api/v1/workers/7/details",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["dni"] == "12345678"
    assert payload["contratos"][0]["contrato"] == "C-100"
    assert payload["contratos"][0]["cuotas_pendientes"] == 9
    worker_query, worker_params = connection.cursor_instance.statements[0]
    contracts_query, contracts_params = connection.cursor_instance.statements[1]
    assert "AND c.id_ue = ANY(%s)" in worker_query
    assert worker_params == [7, [3]]
    assert "AND c.id_ue = ANY(%s)" in contracts_query
    assert contracts_params == [7, [3]]


def test_list_entities_filters_and_paginates(monkeypatch):
    connection = FakeConnection(
        [
            {"total": 1},
            [
                {
                    "id_ue": 3,
                    "codigo": "UE003-CAS",
                    "nombre": "Unidad de Salud",
                    "tipo_personal": "CAS",
                    "regimen": "CAS",
                    "ciudad": "Lima",
                    "activo": True,
                }
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    app.dependency_overrides[get_entity_scope] = lambda: [3]
    try:
        client = TestClient(app)
        response = client.get(
            "/api/v1/entities?search=salud&regimen=CAS&activo=true",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["items"][0]["codigo"] == "UE003-CAS"
    assert response.json()["items"][0]["usuarios"] == 0
    assert response.json()["items"][0]["contratos"] == 0
    count_sql, count_params = connection.cursor_instance.statements[0]
    assert "ue.nombre ILIKE %s OR ue.codigo ILIKE %s" in count_sql
    assert "ue.id_ue = ANY(%s)" in count_sql
    assert count_params == [[3], "%salud%", "%salud%", "CAS", True]


def test_worker_details_do_not_reveal_unassigned_worker(monkeypatch):
    connection = FakeConnection([None])
    app.dependency_overrides[get_connection] = lambda: connection
    app.dependency_overrides[get_entity_scope] = lambda: [3]
    try:
        response = TestClient(app).get("/api/v1/workers/99/details")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 404
    query, parameters = connection.cursor_instance.statements[0]
    assert "c.id_ue = ANY(%s)" in query
    assert parameters == [99, [3]]


def test_user_without_assigned_entities_sees_no_entities():
    connection = FakeConnection([[], {"total": 0}, []])
    app.dependency_overrides[get_connection] = lambda: connection

    def analyst_session(request: Request):
        user = {"username": "operador_sin_entidades", "role": ROLE_ANALYST}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = analyst_session
    try:
        response = TestClient(app).get("/api/v1/entities")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["total"] == 0
    assignment_sql, assignment_params = connection.cursor_instance.statements[0]
    count_sql, count_params = connection.cursor_instance.statements[1]
    assert "FROM cobranzas.app_user_entity" in assignment_sql
    assert assignment_params == ("operador_sin_entidades",)
    assert "ue.id_ue = ANY(%s)" in count_sql
    assert count_params == [[]]


def test_entity_scope_is_loaded_from_user_assignment_table():
    connection = FakeConnection(
        [
            [{"id_ue": 3}],
            {"total": 1},
            [
                {
                    "id_ue": 3,
                    "codigo": "UE003-CAS",
                    "nombre": "Unidad de Salud",
                    "tipo_personal": "CAS",
                    "regimen": "CAS",
                    "ciudad": "Lima",
                    "activo": True,
                }
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection

    def analyst_session(request: Request):
        user = {"username": "operador", "role": ROLE_ANALYST}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = analyst_session
    try:
        response = TestClient(app).get("/api/v1/entities")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["items"][0]["id_ue"] == 3
    assignment_sql, assignment_params = connection.cursor_instance.statements[0]
    count_sql, count_params = connection.cursor_instance.statements[1]
    assert "FROM cobranzas.app_user_entity" in assignment_sql
    assert assignment_params == ("operador",)
    assert "ue.id_ue = ANY(%s)" in count_sql
    assert count_params == [[3]]


def test_collection_lot_summaries_only_count_assigned_entities():
    connection = FakeConnection([{"total": 1}, []])
    app.dependency_overrides[get_connection] = lambda: connection
    app.dependency_overrides[get_entity_scope] = lambda: [3]
    try:
        response = TestClient(app).get("/api/v1/collections/lots")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["total"] == 1
    count_sql, count_params = connection.cursor_instance.statements[0]
    list_sql, list_params = connection.cursor_instance.statements[1]
    assert "c.id_ue = ANY(%s)" in count_sql
    assert "c.id_ue = ANY(%s)" in list_sql
    assert count_params == ([3],)
    assert list_params == ([3], 25, 0)


def test_check_lists_fail_closed_for_ambiguous_entity_names():
    connection = FakeConnection([{"total": 0}, []])
    app.dependency_overrides[get_connection] = lambda: connection
    app.dependency_overrides[get_entity_scope] = lambda: [3]
    try:
        response = TestClient(app).get("/api/v1/checks")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    count_sql, count_params = connection.cursor_instance.statements[0]
    assert "NOT EXISTS" in count_sql
    assert count_params == [[3], [3]]


def test_create_database_user_assigns_entities_without_returning_password():
    connection = FakeConnection(
        [[{"id_ue": 3, "nombre": "Unidad de Salud"}]]
    )
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).post(
            "/api/v1/auth/users",
            json={
                "username": "operador_nuevo",
                "password": "ClaveInicialMuySegura123",
                "role": ROLE_ANALYST,
                "entity_ids": [3],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 201
    assert response.json() == {
        "username": "operador_nuevo",
        "role": ROLE_ANALYST,
        "enabled": True,
        "base4_review_enabled": False,
        "entity_ids": [3],
        "entities": ["Unidad de Salud"],
    }
    assert "password" not in response.json()
    create_sql, create_params = connection.cursor_instance.statements[1]
    assert "cobranzas.create_app_login" in create_sql
    assert create_params == (
        "operador_nuevo",
        "ClaveInicialMuySegura123",
        ROLE_ANALYST,
    )


def test_admin_user_list_returns_roles_and_entity_assignments_only():
    connection = FakeConnection(
        [
            [
                {
                    "username": "operador",
                    "role": ROLE_ANALYST,
                    "enabled": False,
                    "entity_ids": [3],
                    "entities": ["Unidad de Salud"],
                }
            ]
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        response = TestClient(app).get("/api/v1/auth/users")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()[0]["entity_ids"] == [3]
    assert response.json()[0]["enabled"] is False
    query, parameters = connection.cursor_instance.statements[0]
    assert "pg_has_role(r.rolname" in query
    assert "r.oid" not in query
    assert "r.rolcanlogin AS enabled" in query
    assert "session_user" not in query
    assert "GROUP BY r.rolname, r.rolcanlogin" in query
    assert parameters[0:4] == (
        ROLE_ADMIN,
        ROLE_ADMIN,
        ROLE_SUPERVISOR,
        ROLE_SUPERVISOR,
    )


def test_admin_can_revoke_all_entity_assignments():
    connection = FakeConnection([{"role": ROLE_ANALYST, "enabled": True}, []])
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).put(
            "/api/v1/auth/users/operador/entities",
            json={"entity_ids": []},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["entity_ids"] == []
    assert response.json()["entities"] == []
    assert any("DELETE FROM cobranzas.app_user_entity" in query for query, _ in connection.cursor_instance.statements)


def test_admin_can_update_managed_database_user():
    connection = FakeConnection(
        [
            {
                "role": ROLE_ANALYST,
                "enabled": True,
            },
            [{"id_ue": 3, "nombre": "Unidad de Salud"}],
        ]
    )

    def admin_session(request: Request):
        user = {"username": "administrador", "role": ROLE_ADMIN}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = admin_session
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).patch(
            "/api/v1/auth/users/operador",
            json={
                "username": "operador_nuevo",
                "password": "NuevaClaveSegura123",
                "role": ROLE_SUPERVISOR,
                "enabled": False,
                "entity_ids": [3],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {
        "username": "operador_nuevo",
        "role": ROLE_SUPERVISOR,
        "enabled": False,
        "base4_review_enabled": False,
        "entity_ids": [3],
        "entities": ["Unidad de Salud"],
    }
    assert "password" not in response.json()
    update_sql, update_params = connection.cursor_instance.statements[2]
    assert "cobranzas.manage_app_login" in update_sql
    assert update_params == (
        "operador",
        "operador_nuevo",
        "NuevaClaveSegura123",
        ROLE_SUPERVISOR,
        False,
    )


def test_admin_cannot_edit_another_admin_account():
    connection = FakeConnection(
        [
            {
                "role": ROLE_ADMIN,
                "enabled": True,
            }
        ]
    )

    def admin_session(request: Request):
        user = {"username": "administrador", "role": ROLE_ADMIN}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = admin_session
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).patch(
            "/api/v1/auth/users/otro_admin",
            json={
                "username": "otro_admin",
                "role": ROLE_ANALYST,
                "enabled": True,
                "entity_ids": [3],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert len(connection.cursor_instance.statements) == 1


def test_user_update_rejects_admin_role_and_short_password():
    def admin_session(request: Request):
        user = {"username": "administrador", "role": ROLE_ADMIN}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = admin_session
    app.dependency_overrides[get_write_connection] = lambda: FakeConnection([])
    try:
        client = TestClient(app)
        admin_role_response = client.patch(
            "/api/v1/auth/users/operador",
            json={
                "username": "operador",
                "role": ROLE_ADMIN,
                "enabled": True,
                "entity_ids": [],
            },
        )
        short_password_response = client.patch(
            "/api/v1/auth/users/operador",
            json={
                "username": "operador",
                "password": "short",
                "role": ROLE_ANALYST,
                "enabled": True,
                "entity_ids": [],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert admin_role_response.status_code == 422
    assert short_password_response.status_code == 422


def test_non_admin_cannot_create_database_user():
    def analyst_session(request: Request):
        user = {"username": "analista", "role": ROLE_ANALYST}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = analyst_session
    try:
        response = TestClient(app).post(
            "/api/v1/auth/users",
            json={
                "username": "otro_usuario",
                "password": "ClaveInicialMuySegura123",
                "role": ROLE_ANALYST,
                "entity_ids": [3],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403


def test_user_management_does_not_allow_creating_another_admin():
    app.dependency_overrides[get_write_connection] = lambda: FakeConnection([])
    try:
        response = TestClient(app).post(
            "/api/v1/auth/users",
            json={
                "username": "otro_admin",
                "password": "ClaveInicialMuySegura123",
                "role": ROLE_ADMIN,
                "entity_ids": [3],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 422


def test_admin_can_enable_base4_corrections_for_a_user():
    connection = FakeConnection(
        [{"role": ROLE_ANALYST, "enabled": True}]
    )
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).put(
            "/api/v1/auth/users/angie/base4-review",
            json={"enabled": True},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {"username": "angie", "enabled": True}
    assert "base4_revision_permiso" in connection.cursor_instance.statements[1][0]
    assert "BASE4_PERMISO_ACTUALIZADO" in connection.cursor_instance.statements[2][0]


def test_base4_alert_list_limits_manager_to_assigned_rows():
    values = [None] * 278
    values[8] = "CT-1"
    values[17] = "12345678"
    values[31] = "DIRIS"
    row = {
        "id_base4_registro": 9,
        "current_manager": "ANGIE",
        "assigned_username": "angie",
        "filename": "BASE_MINSA_ANGIE.xlsm",
        "excel_row": 25,
        "observations": ["Régimen laboral no reconocido"],
        "current_source": {"headers": [], "values": values},
        "correction_pending_admin": False,
        "dni": "12345678",
        "name": "Persona de prueba",
        "contract": "CT-1",
        "entity": "DIRIS",
    }
    connection = FakeConnection(
        [{"can_edit": False}, {"total": 1}, [row]]
    )

    def manager_session(request: Request):
        user = {"username": "angie", "role": ROLE_ANALYST}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_session] = manager_session
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        response = TestClient(app).get("/api/v1/historical/base4/alerts")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["assigned_username"] == "angie"
    assert item["can_edit"] is False
    assert item["can_approve"] is False
    assert item["source_values"]["dni"] == "12345678"
    assert "bi.usuario_asignado = %s" in connection.cursor_instance.statements[1][0]
    assert connection.cursor_instance.statements[1][1] == ["angie"]


def test_saving_base4_correction_uses_database_permission_function():
    values = [None] * 278
    values[8] = "CT-1"
    values[17] = "12345678"
    values[31] = "DIRIS"
    row = {
        "id_base4_registro": 9,
        "current_manager": "ANGIE",
        "assigned_username": "angie",
        "filename": "BASE_MINSA_ANGIE.xlsm",
        "excel_row": 25,
        "observations": ["DNI no válido"],
        "current_source": {"headers": [], "values": values},
        "correction_pending_admin": True,
        "dni": "12345678",
        "name": "Persona de prueba",
        "contract": "CT-1",
        "entity": "DIRIS",
    }
    connection = FakeConnection([row])
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).put(
            "/api/v1/historical/base4/alerts/9/correction",
            json={"changes": {"dni": "87654321"}},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["source_values"]["dni"] == "12345678"
    function_call, parameters = connection.cursor_instance.statements[0]
    assert "cobranzas.save_base4_correction" in function_call
    assert parameters[0] == 9
    assert parameters[1].adapted == {"dni": "87654321"}


def test_base4_alert_cannot_be_applied_before_review(monkeypatch):
    previous_periods = _previous_months(date.today().strftime("%Y-%m"))
    connection = FakeConnection(
        [
            [
                {
                    "id_operacion": 9,
                    "dni": "01234569",
                    "nombre": "Rosa Díaz",
                    "entidad": "DIRIS",
                    "contrato": "C-9",
                    "tipo_venta": "",
                    "regimen": "CAS",
                    "situacion": "NORMAL",
                    "requiere_revision": True,
                }
            ],
            [],
            [],
            [
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[0],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[1],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
            ],
        ]
    )
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        client = TestClient(app)
        response = client.post(
            "/api/v1/alerts/9/apply",
            headers={"X-API-Key": "test-secret"},
            json={"tipo_venta": "PAGO DIRECTO", "situacion": "OBSERVADO"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "La sugerencia histórica BASE4 es informativa y requiere revisión manual"
    )
    assert len(connection.cursor_instance.statements) == 4


def test_base4_alert_review_returns_period_history(monkeypatch):
    previous_periods = _previous_months(date.today().strftime("%Y-%m"))
    connection = FakeConnection(
        [
            [
                {
                    "id_operacion": 9,
                    "dni": "01234569",
                    "nombre": "Rosa Díaz",
                    "entidad": "DIRIS",
                    "contrato": "C-9",
                    "tipo_venta": "PLANILLA CAS",
                    "motivo": "2 meses sin descuento",
                    "tipo_venta_sugerido": "PAGO DIRECTO",
                    "situacion_sugerida": "OBSERVADO",
                    "origen": "BASE4",
                    "requiere_revision": True,
                }
            ],
            [],
            [],
            [
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[0],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[1],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
            ],
            [
                {
                    "periodo": previous_periods[1],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                },
                {
                    "periodo": previous_periods[0],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                },
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        response = TestClient(app).get(
            "/api/v1/alerts/9/review",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["alerta"]["origen"] == "BASE4"
    assert response.json()["periodos"][0]["resultado"] == "0.00"
    history_sql, history_params = connection.cursor_instance.statements[-1]
    assert "DISTINCT ON (cobranzas.periodo_norm(h.periodo))" in history_sql
    assert history_params == (9, *previous_periods)


def test_base4_alert_review_requires_explicit_confirmation_and_audits(monkeypatch):
    previous_periods = _previous_months(date.today().strftime("%Y-%m"))
    connection = FakeConnection(
        [
            {"requiere_revision": True},
            [
                {
                    "id_operacion": 9,
                    "dni": "01234569",
                    "nombre": "Rosa Díaz",
                    "entidad": "DIRIS",
                    "contrato": "C-9",
                    "tipo_venta": "PLANILLA CAS",
                    "motivo": "2 meses sin descuento",
                    "tipo_venta_sugerido": "PAGO DIRECTO",
                    "situacion_sugerida": "OBSERVADO",
                    "origen": "BASE4",
                    "requiere_revision": True,
                }
            ],
            [],
            [],
            [
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[0],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[1],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
            ],
        ]
    )
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).post(
            "/api/v1/alerts/9/review",
            headers={"X-API-Key": "test-secret"},
            json={"confirmar": True},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["requiere_revision"] is False
    assert connection.cursor_instance.statements[0][0].endswith("FOR UPDATE")
    config_sql, config_params = connection.cursor_instance.statements[5]
    assert "INSERT INTO cobranzas.erp_operacion_config" in config_sql
    assert config_params == (9, "PAGO DIRECTO", "OBSERVADO")
    review_sql, review_params = connection.cursor_instance.statements[6]
    assert "SET requiere_revision = false" in review_sql
    assert review_params == (9,)
    audit_sql, audit_params = connection.cursor_instance.statements[-1]
    assert "INSERT INTO cobranzas.erp_auditoria" in audit_sql
    assert audit_params[0] == "ALERTA_BASE4_REVISADA"
    assert audit_params[1].adapted["usuario"] == "test-admin"


def test_base4_review_periods_can_be_corrected_and_are_audited(monkeypatch):
    previous_periods = _previous_months(date.today().strftime("%Y-%m"))
    connection = FakeConnection(
        [
            {"requiere_revision": True},
            {
                "id_base4_registro": 21,
                "estimado": "PLANILLA CAS",
                "detalle": None,
                "resultado": None,
            },
            {
                "id_base4_registro": 21,
                "estimado": "PLANILLA CAS",
                "detalle": "Sin detalle",
                "resultado": "0.00",
            },
            [],
            [],
            [],
            [],
        ]
    )
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).put(
            "/api/v1/alerts/9/review/periods",
            headers={"X-API-Key": "test-secret"},
            json={
                "periodos": [
                    {
                        "periodo": previous_periods[0],
                        "resultado": "85.50",
                        "detalle": "Descuento confirmado en boleta",
                    },
                    {
                        "periodo": previous_periods[1],
                        "resultado": "0.00",
                        "detalle": "No hubo descuento",
                    },
                ]
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["alerta"] is None
    assert response.json()["periodos"][0]["resultado"] == "85.50"
    assert response.json()["periodos"][1]["detalle"] == "No hubo descuento"
    statements = connection.cursor_instance.statements
    updates = [statement for statement in statements if "SET resultado = to_jsonb" in statement[0]]
    assert len(updates) == 2
    assert updates[0][1] == ("85.50", "Descuento confirmado en boleta", 21, previous_periods[0])
    audit_actions = [
        statement[1][0]
        for statement in statements
        if "INSERT INTO cobranzas.erp_auditoria" in statement[0]
    ]
    assert audit_actions == ["BASE4_RESULTADO_CORREGIDO", "BASE4_RESULTADO_CORREGIDO"]


def test_base4_review_recalculates_suggestion_from_corrected_details(monkeypatch):
    previous_periods = _previous_months(date.today().strftime("%Y-%m"))
    connection = FakeConnection(
        [
            {"requiere_revision": True},
            {
                "id_base4_registro": 31,
                "estimado": "PLANILLA CAS",
                "detalle": "",
                "resultado": "0.00",
            },
            {
                "id_base4_registro": 31,
                "estimado": "PLANILLA CAS",
                "detalle": "",
                "resultado": "0.00",
            },
            [
                {
                    "id_operacion": 9,
                    "dni": "01234569",
                    "nombre": "Rosa Díaz",
                    "entidad": "DIRIS",
                    "contrato": "C-9",
                    "tipo_venta": "PLANILLA CAS",
                    "regimen": "CAS",
                    "situacion": "NORMAL",
                    "requiere_revision": True,
                }
            ],
            [],
            [],
            [
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[0],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Falta de convenio",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
                {
                    "id_operacion": 9,
                    "periodo": previous_periods[1],
                    "estimado": "PLANILLA CAS",
                    "detalle": "Falta de convenio",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
            ],
        ]
    )
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).put(
            "/api/v1/alerts/9/review/periods",
            headers={"X-API-Key": "test-secret"},
            json={
                "periodos": [
                    {
                        "periodo": previous_periods[0],
                        "resultado": "0.00",
                        "detalle": "Falta de convenio",
                    },
                    {
                        "periodo": previous_periods[1],
                        "resultado": "0.00",
                        "detalle": "Falta de convenio",
                    },
                ]
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["alerta"]["tipo_venta_sugerido"] == "PLANILLA CAS"
    assert response.json()["alerta"]["situacion_sugerida"] == "SUSPENDIDO_CONVENIO"


def test_base4_review_period_rejects_zero_without_detail(monkeypatch):
    previous_periods = _previous_months(date.today().strftime("%Y-%m"))
    app.dependency_overrides[get_write_connection] = lambda: FakeConnection([])
    try:
        response = TestClient(app).put(
            "/api/v1/alerts/9/review/periods",
            headers={"X-API-Key": "test-secret"},
            json={
                "periodos": [
                    {"periodo": previous_periods[0], "resultado": "0.00", "detalle": ""},
                    {"periodo": previous_periods[1], "resultado": "15.00", "detalle": ""},
                ]
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 422
    assert "Indica el detalle" in response.text


def test_invalid_pagination_is_rejected(monkeypatch):
    app.dependency_overrides[get_connection] = lambda: FakeConnection([])
    client = TestClient(app)
    try:
        response = client.get(
            "/api/v1/entities?limit=1000",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 422


def test_lot_result_over_discount_requires_a_specific_reason(monkeypatch):
    connection = FakeConnection(
        [
            {
                "id_lote": 3,
                "periodo": "2026-12",
                "estado": "PENDIENTE",
                "creado_en": "2026-12-01T00:00:00",
            },
            [
                {
                    "id_detalle": 8,
                    "id_operacion": 12,
                    "tipo_venta": "PLANILLA",
                    "monto_enviado": Decimal("100.00"),
                }
            ],
        ]
    )
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        response = TestClient(app).post(
            "/api/v1/collections/lots/3/results",
            headers={"X-API-Key": "test-secret"},
            json={
                "items": [
                    {
                        "id_detalle": 8,
                        "monto_descontado": "120.00",
                        "motivo_diferencia": "",
                    }
                ]
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 422
    assert "motivo del sobre-descuento" in response.json()["detail"]
    assert len(connection.cursor_instance.statements) == 2


def test_lot_detail_marks_amount_greater_than_sent(monkeypatch):
    connection = FakeConnection(
        [
            [
                {
                    "id_detalle": 8,
                    "id_operacion": 12,
                    "dni": "01234567",
                    "nombre": "Ana Pérez",
                    "entidad": "DIRIS",
                    "contrato": "C-8",
                    "tipo_venta": "PLANILLA",
                    "monto_enviado": Decimal("100.00"),
                    "monto_descontado": Decimal("120.00"),
                    "motivo_diferencia": "Ajuste autorizado",
                }
            ]
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        response = TestClient(app).get(
            "/api/v1/collections/lots/3/details",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()[0]["sobre_descuento"] is True


def test_base4_records_returns_original_columns(monkeypatch):
    connection = FakeConnection(
        [
            {"total": 1},
            [
                {
                    "datos_origen": {
                        "headers": ["DNI", "CTTO"],
                        "values": ["01234567", "C-100"],
                    },
                }
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        response = TestClient(app).get(
            "/api/v1/historical/base4/records?search=01234567&limit=10",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "datos_origen": {
                    "headers": ["DNI", "CTTO"],
                    "values": ["01234567", "C-100"],
                },
            }
        ],
        "total": 1,
        "limit": 10,
        "offset": 0,
    }
    count_sql, count_params = connection.cursor_instance.statements[0]
    assert "FROM cobranzas.base4_registro b4" in count_sql
    assert count_params == ["%01234567%"] * 7
    rows_sql, _ = connection.cursor_instance.statements[1]
    assert "b4.datos_origen" in rows_sql


def test_account_statement_contract_search_only_returns_base4_records(monkeypatch):
    connection = FakeConnection(
        [
            {"total": 1},
            [
                {
                    "id_contrato": 5,
                    "id_operacion": 9,
                    "dni": "01234567",
                    "nombre": "Ana Pérez",
                    "entidad": "DIRIS LIMA ESTE",
                    "contrato": "C-100",
                    "fecha_contrato": "2023-01-15",
                    "regimen": "NOM",
                    "cuotas_total": 3,
                    "monto_total": "300.00",
                    "requiere_revision": True,
                }
            ],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        response = TestClient(app).get(
            "/api/v1/reports/account-statements/contracts?search=01234567",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["id_operacion"] == 9
    assert response.json()["items"][0]["requiere_revision"] is True
    count_sql, _ = connection.cursor_instance.statements[0]
    assert "JOIN LATERAL" in count_sql
    assert "b4.estado_migracion = 'NORMALIZADO'" in count_sql


def test_account_statement_endpoint_calculates_from_base4_history(monkeypatch):
    source_values = [None] * 42
    source_values[41] = "2024-01-15"
    connection = FakeConnection(
        [
            {
                "id_contrato": 5,
                "id_operacion": 9,
                "dni": "01234567",
                "nombre": "Ana Pérez",
                "entidad": "DIRIS LIMA ESTE",
                "contrato": "C-100",
                "fecha_contrato": "2023-01-15",
                "regimen": "NOM",
                "cuotas_total": 3,
                "importe_cuota": "100.00",
                "monto_total": "300.00",
                "requiere_revision": True,
                "id_base4_registro": 12,
                "datos_origen": {"values": source_values},
            },
            [
                {"periodo": "202401", "estimado": "PLANILLA", "resultado": 150},
                {"periodo": "202402", "estimado": "PLANILLA CAS", "resultado": 0.005},
            ],
            [],
        ]
    )
    app.dependency_overrides[get_connection] = lambda: connection
    try:
        response = TestClient(app).get(
            "/api/v1/reports/account-statements/9",
            headers={"X-API-Key": "test-secret"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    report = response.json()
    assert report["cuotas_canceladas"] == 2
    assert report["saldo_cuotas"] == 1
    assert Decimal(report["total_descontado"]) == Decimal("150")
    assert report["items"][2]["periodo"] == "202402"
    assert report["items"][2]["detalle"] == "En proceso"
    history_sql, history_params = connection.cursor_instance.statements[1]
    assert "FROM cobranzas.base4_historial_periodo" in history_sql
    assert history_params == (12,)
    movement_sql, _ = connection.cursor_instance.statements[2]
    assert "FROM cobranzas.erp_operacion_movimiento" in movement_sql
    assert "cobranzas.periodo_norm(periodo)" in movement_sql
