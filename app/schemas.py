from datetime import date, datetime
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator

Item = TypeVar("Item")


class Page(BaseModel, Generic[Item]):
    items: list[Item]
    total: int
    limit: int
    offset: int


class DatabaseLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=63, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=1, max_length=256)


class AuthenticatedUserRead(BaseModel):
    username: str
    role: Literal["rol_administrador", "rol_supervisor", "rol_analista"]


class DatabaseAppUserCreate(BaseModel):
    username: str = Field(
        min_length=1,
        max_length=63,
        pattern=r"^[a-z][a-z0-9_]{0,62}$",
    )
    password: SecretStr
    role: Literal["rol_analista", "rol_supervisor"]
    entity_ids: list[int] = Field(min_length=1, max_length=250)

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, value: SecretStr) -> SecretStr:
        if not 12 <= len(value.get_secret_value()) <= 128:
            raise ValueError("La contraseña debe tener entre 12 y 128 caracteres")
        return value

    @field_validator("entity_ids")
    @classmethod
    def validate_unique_entity_ids(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("No repitas entidades")
        return value


class DatabaseAppUserRead(BaseModel):
    username: str
    role: Literal["rol_administrador", "rol_analista", "rol_supervisor"]
    enabled: bool = True
    base4_review_enabled: bool = False
    entity_ids: list[int]
    entities: list[str]


class DatabaseAppUserAssignmentUpdate(BaseModel):
    entity_ids: list[int] = Field(max_length=250)

    @field_validator("entity_ids")
    @classmethod
    def validate_unique_entity_ids(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("No repitas entidades")
        return value


class Base4ReviewPermissionUpdate(BaseModel):
    enabled: bool


class DatabaseAppUserUpdate(BaseModel):
    username: str = Field(
        min_length=1,
        max_length=63,
        pattern=r"^[a-z][a-z0-9_]{0,62}$",
    )
    password: SecretStr | None = Field(default=None, min_length=12, max_length=128)
    role: Literal["rol_analista", "rol_supervisor"]
    enabled: bool
    entity_ids: list[int] = Field(max_length=250)

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not 12 <= len(value.get_secret_value()) <= 128:
            raise ValueError("La contraseña debe tener entre 12 y 128 caracteres")
        return value

    @field_validator("entity_ids")
    @classmethod
    def validate_unique_entity_ids(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("No repitas entidades")
        return value


class AssignableEntityRead(BaseModel):
    id_ue: int
    codigo: str
    nombre: str


class EntityRead(BaseModel):
    id_ue: int
    codigo: str
    nombre: str
    tipo_personal: str | None
    regimen: str | None
    ciudad: str | None
    usuarios: int = 0
    contratos: int = 0
    activo: bool


class WorkerDirectoryRead(BaseModel):
    id_trabajador: int
    dni: str
    nombre: str
    entidades: int
    contratos: int
    activo: bool


class WorkerDirectoryPage(BaseModel):
    items: list[WorkerDirectoryRead]
    total: int
    limit: int
    offset: int


class WorkerRelatedContractRead(BaseModel):
    id_contrato: int
    id_operacion: int | None
    contrato: str
    entidad: str | None
    regimen: str | None
    fecha_contrato: date | None
    cuotas_total: int | None
    cuotas_pagadas: int | None
    cuotas_pendientes: int | None
    requiere_revision: bool
    monto_total: str | None
    saldo_pendiente: str | None
    estado: str | None


class WorkerDetailRead(BaseModel):
    id_trabajador: int
    dni: str
    apellido_paterno: str | None
    apellido_materno: str | None
    nombres: str | None
    activo: bool
    contratos: list[WorkerRelatedContractRead]


class WorkerRead(BaseModel):
    id_trabajador: int
    id_operacion: int | None = None
    dni: str
    apellido_paterno: str | None
    apellido_materno: str | None
    nombres: str | None
    fecha_contrato: date | None = None
    cuotas_pagadas: int | None = None
    cuotas_pendientes: int | None = None
    requiere_revision: bool = False
    regimen: str | None = None
    entidad: str | None = None
    contrato: str | None = None
    monto_total: str | None = None
    saldo_pendiente: str | None = None
    activo: bool


class WorkerPage(BaseModel):
    items: list[WorkerRead]
    total: int
    total_trabajadores: int
    limit: int
    offset: int


class RemesaIssueRead(BaseModel):
    row: int
    message: str


class RemesaSummaryRead(BaseModel):
    unidad_ejecutora: str
    regimen: str
    tipo_venta: str
    cantidad: int


class RemesaPreviewRead(BaseModel):
    filename: str
    sha256: str
    valid: bool
    periodo: str | None
    rows_seen: int
    rows_valid: int
    issues: list[RemesaIssueRead]
    summary: list[RemesaSummaryRead]


class RemesaImportRead(BaseModel):
    id_remesa_importacion: int
    periodo: str
    registros: int
    trabajadores_nuevos: int
    contratos_nuevos: int
    operaciones_nuevas: int
    registros_reutilizados: int


class Base4PendingRead(BaseModel):
    condicion_origen: str
    cantidad: int


class Base4RecordRead(BaseModel):
    datos_origen: dict[str, Any]


class Base4RecordsPage(BaseModel):
    items: list[Base4RecordRead]
    total: int
    limit: int
    offset: int


class Base4AlertRead(BaseModel):
    id_base4_registro: int
    current_manager: str | None
    assigned_username: str | None
    filename: str
    excel_row: int
    observations: list[str]
    dni: str
    name: str
    contract: str
    entity: str
    source_values: dict[str, str | None]
    correction_pending_admin: bool
    can_edit: bool
    can_approve: bool


class Base4CorrectionUpdate(BaseModel):
    changes: dict[str, str | None] = Field(min_length=1, max_length=15)

    @field_validator("changes")
    @classmethod
    def validate_changes(
        cls, value: dict[str, str | None]
    ) -> dict[str, str | None]:
        allowed = {
            "dni",
            "contract",
            "contract_date",
            "paternal_surname",
            "maternal_surname",
            "names",
            "worker_code",
            "entity",
            "installments",
            "installment_amount",
            "credit_total",
            "saldo_pendiente",
            "condition",
            "sale_type",
            "operation_state",
        }
        if not value or not set(value).issubset(allowed):
            raise ValueError("Incluye al menos un campo BASE4 permitido")
        if any(item is not None and len(item) > 500 for item in value.values()):
            raise ValueError("Los valores de corrección no pueden superar 500 caracteres")
        return value


class Base4AlertsPage(BaseModel):
    items: list[Base4AlertRead]
    total: int
    limit: int
    offset: int


class Base4PreviewRead(BaseModel):
    filename: str
    sha256: str
    valid: bool
    rows_seen: int
    rows_to_load: int
    rows_pending_review: int
    periods_per_record: int
    observations: list[RemesaIssueRead]
    pending_conditions: list[Base4PendingRead]


class Base4ImportRead(BaseModel):
    id_base4_importacion: int
    filas_leidas: int
    filas_importadas: int
    filas_en_revision: int
    trabajadores_nuevos: int
    contratos_nuevos: int
    operaciones_nuevas: int
    historial_periodos: int


class Base4BatchDuplicateCopyRead(BaseModel):
    current_manager: str
    row: int


class Base4BatchDuplicateRead(BaseModel):
    duplicate_id: int
    copies: list[Base4BatchDuplicateCopyRead]


class Base4BatchFilePreviewRead(BaseModel):
    current_manager: str
    assigned_username: str
    sheet_name: str
    preview: Base4PreviewRead


class Base4BatchPreviewRead(BaseModel):
    sha256: str
    valid: bool
    files: list[Base4BatchFilePreviewRead]
    rows_seen: int
    rows_to_load: int
    rows_pending_review: int
    cross_file_duplicates: list[Base4BatchDuplicateRead]


class Base4BatchImportFileRead(BaseModel):
    current_manager: str
    assigned_username: str
    filename: str
    result: Base4ImportRead


class Base4BatchImportTotalsRead(BaseModel):
    filas_leidas: int
    filas_importadas: int
    filas_en_revision: int
    trabajadores_nuevos: int
    contratos_nuevos: int
    operaciones_nuevas: int
    historial_periodos: int


class Base4BatchImportRead(BaseModel):
    files: list[Base4BatchImportFileRead]
    totals: Base4BatchImportTotalsRead


class AccountStatementCandidateRead(BaseModel):
    id_contrato: int
    id_operacion: int
    dni: str
    nombre: str
    entidad: str
    contrato: str
    fecha_contrato: date | None
    regimen: str | None
    cuotas_total: int
    monto_total: Decimal | None
    requiere_revision: bool


class AccountStatementCandidatesPage(BaseModel):
    items: list[AccountStatementCandidateRead]
    total: int
    limit: int
    offset: int


class AccountStatementInstallmentRead(BaseModel):
    numero: int
    periodo: str
    cuota: Decimal
    descuento_por: str
    detalle: str
    descontado: Decimal


class AccountStatementRead(AccountStatementCandidateRead):
    fecha_emision: date
    total_descontado: Decimal
    saldo: Decimal
    cuotas_canceladas: int
    saldo_cuotas: int
    estado: Literal["CANCELADO", "PENDIENTE"]
    items: list[AccountStatementInstallmentRead]


class CollectionLotPreviewItem(BaseModel):
    id_operacion: int
    dni: str
    nombre: str
    entidad: str
    contrato: str
    tipo_venta: Literal["PLANILLA", "PLANILLA CAS", "PLANILLA SERUMS"]
    monto_total: Decimal
    saldo: Decimal
    importe_cuota: Decimal
    monto_enviar: Decimal
    nuevo: bool


class CollectionLotPreviewRead(BaseModel):
    periodo: str
    items: list[CollectionLotPreviewItem]
    cantidad: int
    monto_total: Decimal


class CollectionLotCreate(BaseModel):
    periodo: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class CollectionLotSummaryRead(BaseModel):
    id_lote: int
    periodo: str
    estado: Literal["PENDIENTE", "CONCILIADO"]
    creado_en: datetime
    cantidad: int
    monto_enviado: Decimal
    monto_descontado: Decimal | None


class CollectionLotDetailRead(BaseModel):
    id_detalle: int
    id_operacion: int
    dni: str
    nombre: str
    entidad: str
    contrato: str
    tipo_venta: str
    monto_enviado: Decimal
    monto_descontado: Decimal | None
    sobre_descuento: bool
    motivo_diferencia: str | None


class CollectionLotResultItem(BaseModel):
    id_detalle: int
    monto_descontado: Decimal = Field(ge=0)
    motivo_diferencia: str = Field(default="", max_length=500)


class CollectionLotResultsRequest(BaseModel):
    items: list[CollectionLotResultItem] = Field(min_length=1)


class DirectPaymentCreate(BaseModel):
    id_operacion: int
    periodo: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    importe: Decimal = Field(gt=0)
    referencia: str = Field(min_length=1, max_length=200)


class DirectPaymentRead(BaseModel):
    id_movimiento: int
    id_operacion: int
    periodo: str
    tipo_venta: Literal["PAGO DIRECTO"]
    importe: Decimal
    saldo_pendiente: Decimal


class ChequeCreate(BaseModel):
    entidad: str = Field(min_length=1, max_length=200)
    numero_cheque: str = Field(min_length=1, max_length=100)
    importe_bruto: Decimal = Field(gt=0)
    retencion_pct: Decimal = Field(ge=0, le=100)
    importe_depositado: Decimal = Field(default=Decimal("0"), ge=0)
    numero_operacion: str = Field(default="", max_length=200)


class ChequeRead(BaseModel):
    id_cheque: int
    entidad: str
    numero_cheque: str
    importe_bruto: Decimal
    retencion_pct: Decimal
    importe_neto: Decimal
    importe_depositado: Decimal
    diferencia: Decimal
    numero_operacion: str
    creado_en: datetime


class AlertRead(BaseModel):
    id_operacion: int
    dni: str
    nombre: str
    entidad: str
    contrato: str
    tipo_venta: str
    motivo: str
    tipo_venta_sugerido: str
    situacion_sugerida: str
    origen: Literal["OPERATIVO", "BASE4"] = "OPERATIVO"
    requiere_revision: bool = False


class AlertReviewPeriodRead(BaseModel):
    periodo: str
    estimado: str | None
    detalle: str | None
    resultado: str | None


class AlertReviewPeriodUpdate(BaseModel):
    periodo: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    resultado: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    detalle: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def require_detail_for_zero_discount(self):
        if self.resultado == 0 and not self.detalle.strip():
            raise ValueError("Indica el detalle cuando confirmas que no hubo descuento")
        return self


class AlertReviewPeriodsUpdate(BaseModel):
    periodos: list[AlertReviewPeriodUpdate] = Field(min_length=2, max_length=2)


class AlertReviewRead(BaseModel):
    alerta: AlertRead
    periodos: list[AlertReviewPeriodRead]


class AlertReviewUpdateRead(BaseModel):
    alerta: AlertRead | None
    periodos: list[AlertReviewPeriodRead]


class AlertReviewRequest(BaseModel):
    confirmar: Literal[True]


class AlertApplyRequest(BaseModel):
    tipo_venta: Literal["PLANILLA", "PLANILLA CAS", "PLANILLA SERUMS", "PAGO DIRECTO"]
    situacion: Literal["NORMAL", "OBSERVADO", "SUSPENDIDO_CONVENIO"]


class ContractCreate(BaseModel):
    dni: str = Field(pattern=r"^\d{8}$")
    nombre: str = Field(min_length=2, max_length=200)
    entidad: str = Field(min_length=2, max_length=200)
    contrato: str = Field(min_length=1, max_length=100)
    regimen: Literal["CAS", "NOM", "SERUMS"]
    fecha_contrato: date | None = None
    cuotas_total: int = Field(ge=1, le=48)
    importe_cuota: Decimal = Field(gt=0)
    tipo_venta: Literal["PLANILLA", "PLANILLA CAS", "PLANILLA SERUMS", "PAGO DIRECTO"]


class ContractCreateRead(BaseModel):
    id_contrato: int
    id_operacion: int
    dni: str
    contrato: str
    entidad: str
    cuotas_total: int
    monto_total: Decimal


class MonthCreate(BaseModel):
    periodo: str = Field(pattern=r"^\d{6}$")


MONTH_OPERATIONAL_STATUS_OPTIONS = (
    {
        "value": "PLANILLA_VISO",
        "label": "PLANILLA - VISO",
        "description": "Se envió a planilla, pero las autorizaciones están en trámite de VISO.",
    },
    {
        "value": "PLANILLA_REITERATIVO",
        "label": "PLANILLA - REITERATIVO",
        "description": "El convenio está en trámite, pero se envió planilla reiterativa para el descuento.",
    },
    {
        "value": "CONTADO",
        "label": "CONTADO",
        "description": "El usuario se compromete a realizar el pago en una sola cuota.",
    },
    {
        "value": "SEMI_CONTADO",
        "label": "SEMI CONTADO",
        "description": "El usuario se compromete a realizar el pago en dos o tres cuotas.",
    },
    {
        "value": "PAGO_DIRECTO_OBSERVADO",
        "label": "PAGO DIRECTO - OBSERVADO",
        "description": "Pasó de planilla a pago directo observado; debe permanecer como máximo un mes.",
    },
    {
        "value": "PAGO_DIRECTO",
        "label": "PAGO DIRECTO",
        "description": "La venta ingresa desde el inicio como pago directo.",
    },
    {
        "value": "SUSPENDIDO_RECLAMO",
        "label": "SUSPENDIDO - RECLAMO",
        "description": "Se suspendió la planilla y el usuario no se consideró en el envío del mes.",
    },
    {
        "value": "SUSPENDIDO_VISO",
        "label": "SUSPENDIDO - VISO",
        "description": "No se envía la planilla hasta obtener las autorizaciones visadas.",
    },
    {
        "value": "SUSPENDIDO_CONVENIO",
        "label": "SUSPENDIDO - CONVENIO",
        "description": "No se envía el descuento por planilla mientras se suscribe el convenio.",
    },
    {
        "value": "CANCELADO",
        "label": "CANCELADO",
        "description": "Saldo cero; se procede a cancelar.",
    },
    {
        "value": "ANULADO",
        "label": "ANULADO",
        "description": "Contrato anulado; ya no debe considerarse en el envío de planilla.",
    },
    {
        "value": "POTENCIAL_CANCELACION",
        "label": "POTENCIAL CANCELACIÓN",
        "description": "Estado temporal mientras se obtiene el resultado del último mes.",
    },
    {
        "value": "PROCESO_ANULACION",
        "label": "PROCESO DE ANULACIÓN",
        "description": "El contrato se anulará en meses posteriores según la información de ATC.",
    },
)
MONTH_OPERATIONAL_STATUS_VALUES = frozenset(
    option["value"] for option in MONTH_OPERATIONAL_STATUS_OPTIONS
)

MONTH_DETAIL_OPTIONS = (
    {"value": "SOBREGIRADO", "label": "SOBREGIRADO (Sin Liquidez)"},
    {"value": "SIN_DSCTO_MOTIVO", "label": "SIN DSCTO - MOTIVO"},
    {
        "value": "SIN_DSCTO_USUARIO_NO_LABORA",
        "label": "SIN DSCTO - USUARIO NO LABORA",
    },
    {
        "value": "SIN_DSCTO_LSGH_MATERNIDAD",
        "label": "SIN DSCTO - CON LSGH POR MATERNIDAD",
    },
    {
        "value": "SIN_DSCTO_LSGH_SALUD",
        "label": "SIN DSCTO - CON LSGH POR SALUD",
    },
    {
        "value": "SIN_DSCTO_PERSONAL_NOMBRADO_CAS",
        "label": "SIN DSCTO - USUARIO ES PERSONAL NOMBRADO / CAS",
    },
    {
        "value": "SIN_DSCTO_RECLAMO_ENTIDAD",
        "label": "SIN DSCTO - POR RECLAMO ANTE LA ENTIDAD",
    },
    {"value": "SIN_DSCTO_VISO", "label": "SIN DSCTO - POR VISO"},
    {
        "value": "SIN_DSCTO_NO_FIGURA_PADRON",
        "label": "SIN DSCTO - USUARIO NO FIGURA EN PADRÓN",
    },
    {
        "value": "SIN_PROCESO_MOTIVO",
        "label": "SIN PROCESO - MOTIVO",
    },
    {
        "value": "SIN_PROCESO_ERROR_SISTEMA",
        "label": "SIN PROCESO - POR ERROR DE SISTEMA",
    },
    {
        "value": "SIN_PROCESO_SOLICITAN_CONVENIO",
        "label": "SIN PROCESO - SOLICITAN CONVENIO",
    },
    {
        "value": "SIN_PROCESO_SOLICITAN_VISO",
        "label": "SIN PROCESO - SOLICITAN VISO",
    },
    {
        "value": "SIN_PROCESO_FIRMA_MANUSCRITA",
        "label": "SIN PROCESO - PIDEN FIRMA MANUSCRITA",
    },
    {
        "value": "SIN_PROCESO_RECLAMO_ENTIDAD",
        "label": "SIN PROCESO - POR RECLAMOS ANTE LA ENTIDAD",
    },
    {
        "value": "DSCTO_FRACCIONADO_MOTIVO",
        "label": "DSCTO FRACCIONADO - MOTIVO",
    },
)
MONTH_DETAIL_VALUES = frozenset(option["value"] for option in MONTH_DETAIL_OPTIONS)


class MonthClassificationOptionRead(BaseModel):
    value: str
    label: str
    description: str | None = None


class MonthRead(BaseModel):
    periodo: str
    estado: Literal["ABIERTO", "CERRADO"]
    unidades: int
    contratos: int
    total_enviado: Decimal
    total_descontado: Decimal
    total_depositado: Decimal


class MonthContractRead(BaseModel):
    id_detalle: int
    id_operacion: int
    id_ue: int
    unidad: str
    regimen: str | None
    codigo_contrato: str
    dni: str
    nombre: str
    situacion_laboral: str
    importe_enviado: Decimal
    cuotas_a_descontar: int
    estado_trabajador: Literal["INCLUIDO", "EXCLUIDO", "SIN_CONFIRMAR"]
    estado_mensual: str | None
    mes_detalle: str | None
    importe_descontado: Decimal | None
    id_motivo: int | None
    motivo: str | None


class MonthContractUpdate(BaseModel):
    estado_trabajador: Literal["INCLUIDO", "EXCLUIDO", "SIN_CONFIRMAR"]
    importe_descontado: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    id_motivo: int | None = None
    estado_mensual: str | None = Field(default=None, max_length=40)
    mes_detalle: str | None = Field(default=None, max_length=60)

    @field_validator("estado_mensual")
    @classmethod
    def validate_month_status(cls, value: str | None) -> str | None:
        if value is not None and value not in MONTH_OPERATIONAL_STATUS_VALUES:
            raise ValueError("Selecciona un estado mensual válido")
        return value

    @field_validator("mes_detalle")
    @classmethod
    def validate_month_detail(cls, value: str | None) -> str | None:
        if value is not None and value not in MONTH_DETAIL_VALUES:
            raise ValueError("Selecciona un MES-DETALLE válido")
        return value


class MonthMotiveRead(BaseModel):
    id_motivo: int
    codigo: str
    descripcion: str


class MonthUnitRead(BaseModel):
    id_ue: int
    codigo: str
    nombre: str
    id_envio: int
    codigo_envio: str
    numero_documento: str | None
    fecha_envio: date | None
    estado_recepcion: Literal["PENDIENTE", "CONFIRMADA"]
    fecha_recepcion: date | None
    estado_procesamiento: Literal["PENDIENTE", "CONFIRMADO", "PARCIAL", "RECHAZADO"]
    fecha_cobranza: date | None
    estado: str
    siguiente: str
    contratos: int
    contratos_descontados: int
    contratos_no_descontados: int
    contratos_pendientes: int
    total_enviado: Decimal
    importe_descontado: Decimal
    importe_recibido: Decimal
    importe_depositado: Decimal
    depositos: int
    comision: Decimal
    representante_id: int | None
    representante: str | None
    comision_pactada: Decimal | None


class MonthTrackingUpdate(BaseModel):
    fecha_envio: date | None = None
    numero_documento: str | None = Field(default=None, max_length=100)
    estado_recepcion: Literal["PENDIENTE", "CONFIRMADA"] | None = None
    fecha_recepcion: date | None = None
    estado_procesamiento: Literal["PENDIENTE", "CONFIRMADO", "PARCIAL", "RECHAZADO"] | None = None
    fecha_cobranza: date | None = None


class MonthDepositRead(BaseModel):
    id_recaudacion: int
    id_ue: int
    periodo: str
    fecha_recepcion: date
    medio: Literal["CHEQUE", "TRANSFERENCIA", "DEPOSITO", "OTRO"]
    referencia: str | None
    importe_recibido: Decimal
    importe_depositado: Decimal | None
    banco: str | None
    codigo_oficina: str | None
    gestion_por: Literal["ENTIDAD", "REPRESENTANTE", "OTRO"]
    id_representante: int | None
    representante: str | None = None
    modalidad: Literal[
        "RECOJO_Y_DEPOSITO", "RECOJO_Y_ENVIO", "ENTIDAD_DEPOSITA", "ENTIDAD_ENVIA", "OTRO"
    ] | None
    courier: str | None
    guia_envio: str | None
    fecha_recojo: date | None
    fecha_deposito: date | None
    comision: Decimal | None
    comision_pagada: bool
    fecha_pago_comision: date | None
    observaciones: str | None


class MonthDepositCreate(BaseModel):
    fecha_recepcion: date
    medio: Literal["CHEQUE", "TRANSFERENCIA", "DEPOSITO", "OTRO"]
    referencia: str | None = Field(default=None, max_length=200)
    importe_recibido: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    importe_depositado: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    banco: str | None = Field(default=None, max_length=120)
    codigo_oficina: str | None = Field(default=None, max_length=80)
    gestion_por: Literal["ENTIDAD", "REPRESENTANTE", "OTRO"]
    id_representante: int | None = None
    modalidad: Literal[
        "RECOJO_Y_DEPOSITO", "RECOJO_Y_ENVIO", "ENTIDAD_DEPOSITA", "ENTIDAD_ENVIA", "OTRO"
    ] | None = None
    courier: str | None = Field(default=None, max_length=100)
    guia_envio: str | None = Field(default=None, max_length=120)
    fecha_recojo: date | None = None
    fecha_deposito: date | None = None
    comision: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    comision_pagada: bool = False
    fecha_pago_comision: date | None = None
    observaciones: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_collection_management(self):
        if (self.gestion_por == "REPRESENTANTE") != (self.id_representante is not None):
            raise ValueError("Selecciona representante solo cuando él gestionó el cobro")
        if self.comision is not None and self.gestion_por != "REPRESENTANTE":
            raise ValueError("La comisión solo corresponde a un representante")
        if self.comision_pagada and self.comision is None:
            raise ValueError("Indica la comisión antes de marcarla como pagada")
        return self


class MonthDepositUpdate(BaseModel):
    fecha_recepcion: date | None = None
    medio: Literal["CHEQUE", "TRANSFERENCIA", "DEPOSITO", "OTRO"] | None = None
    referencia: str | None = Field(default=None, max_length=200)
    importe_recibido: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    importe_depositado: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    banco: str | None = Field(default=None, max_length=120)
    codigo_oficina: str | None = Field(default=None, max_length=80)
    gestion_por: Literal["ENTIDAD", "REPRESENTANTE", "OTRO"] | None = None
    id_representante: int | None = None
    modalidad: Literal[
        "RECOJO_Y_DEPOSITO", "RECOJO_Y_ENVIO", "ENTIDAD_DEPOSITA", "ENTIDAD_ENVIA", "OTRO"
    ] | None = None
    courier: str | None = Field(default=None, max_length=100)
    guia_envio: str | None = Field(default=None, max_length=120)
    fecha_recojo: date | None = None
    fecha_deposito: date | None = None
    comision: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    comision_pagada: bool | None = None
    fecha_pago_comision: date | None = None
    observaciones: str | None = Field(default=None, max_length=1000)


class MonthOptionsRead(BaseModel):
    motivos: list[MonthMotiveRead]
    couriers: list[str]
    estados_mensuales: list[MonthClassificationOptionRead]
    detalles_mes: list[MonthClassificationOptionRead]


class MonthSummaryUnitRead(BaseModel):
    id_ue: int
    codigo: str
    unidad: str
    contratos: int
    total_enviado: Decimal
    contratos_descontados: int
    importe_descontado: Decimal
    contratos_no_descontados: int
    deposito: Decimal
    diferencia: Decimal
    gestion: str | None
    comision: Decimal


class MonthSummaryRead(BaseModel):
    periodo: str
    unidades: list[MonthSummaryUnitRead]
    contratos: int
    total_enviado: Decimal
    contratos_descontados: int
    importe_descontado: Decimal
    contratos_no_descontados: int
    deposito: Decimal
    diferencia: Decimal
    comision: Decimal


class MonthClosingDifference(BaseModel):
    id_ue: int
    unidad: str
    descontado: Decimal
    deposito: Decimal
    diferencia: Decimal


class MonthClosingCheckRead(BaseModel):
    periodo: str
    contratos: int
    contratos_pendientes: int
    unidades_con_descuento: int
    unidades_sin_deposito: int
    puede_cerrar: bool
    unidades_sin_presentacion: list[str]
    diferencias: list[MonthClosingDifference]


class MonthStateRead(BaseModel):
    periodo: str
    estado: Literal["ABIERTO", "CERRADO"]
    cerrado_en: datetime | None = None
    cerrado_por: str | None = None


class PayrollLetterGroupRead(BaseModel):
    unidad_ejecutora: str
    regimen: str
    personas: int
    total: Decimal
    numero_carta: str


class PayrollPrnGroupRead(BaseModel):
    unidad_ejecutora: str
    regimen: str
    personas: int
    archivos: int


class PayrollMctGroupRead(BaseModel):
    unidad_ejecutora: str
    archivo: str
    registros: int


class PayrollPreviewRead(BaseModel):
    periodo: str
    cantidad_cartas: int
    cantidad_archivos_prn_txt: int
    cantidad_archivos_excel_mct: int
    personas_listado: int
    personas_prn_txt: int
    registros_excel_mct: int
    filas_omitidas: int
    cartas: list[PayrollLetterGroupRead]
    archivos_prn_txt: list[PayrollPrnGroupRead]
    archivos_excel_mct: list[PayrollMctGroupRead]
    avisos: list[str]


class PayrollJobRead(BaseModel):
    id: str
    estado: Literal["PENDIENTE", "EN_PROCESO", "COMPLETADO", "ERROR"]
    progreso: int = Field(ge=0, le=100)
    mensaje: str


class PayrollEmailItemRead(BaseModel):
    entidad: str
    entidad_key: str
    destinatarios: list[str]
    adjuntos: list[str]
    adjuntos_bytes: int
    errores: list[str]
    advertencias: list[str]
    ya_enviado: str | None
    incluir: bool
    sugerencia: str | None = None


class PayrollEmailPreviewRead(BaseModel):
    batch_id: str
    periodo: str
    origen: str
    total: int
    duplicados_txt: int
    items: list[PayrollEmailItemRead]


class PayrollEmailSendRequest(BaseModel):
    modo: Literal["BORRADOR", "ENVIAR"]
    entidades: list[str] = Field(min_length=1, max_length=1000)
    destinatarios: dict[str, list[str]] = Field(default_factory=dict)
    cc: str = Field(default="", max_length=2000)
    asunto: str = Field(min_length=1, max_length=998)
    cuerpo_html: str = Field(max_length=50000)
    incluir_firma: bool = True
    cuenta_outlook: str | None = Field(default=None, max_length=320)
    pausa_segundos: float = Field(default=1, ge=0, le=300)
    confirmar_envio: bool = False
    confirmar_reenvio: bool = False


class PayrollEmailTestRequest(BaseModel):
    entidad_key: str = Field(min_length=1, max_length=300)
    correo_prueba: str = Field(min_length=3, max_length=320)
    cc: str = Field(default="", max_length=2000)
    asunto: str = Field(min_length=1, max_length=998)
    cuerpo_html: str = Field(max_length=50000)
    incluir_firma: bool = True
    cuenta_outlook: str | None = Field(default=None, max_length=320)


class PayrollEmailJobRead(BaseModel):
    batch_id: str
    estado: str
    progreso: int
    total: int
    enviados: int
    borradores: int
    pruebas: int
    errores: int
    mensaje: str
    resultados: list[dict[str, str]]


