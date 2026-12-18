# Sistema de Gestión de Cobranzas MINSA

Aplicación local con PostgreSQL como fuente principal. Permite consultar trabajadores y contratos, validar/importar remesas, migrar BASE4, generar estados de cuenta y gestionar lotes, pagos directos, alertas y cheques. Incluye **Generar planillas** para crear cartas, listados, archivos PRN/TXT y Excel MCT, y **Enviar planillas** para revisar destinatarios/adjuntos y enviar desde Outlook o guardar borradores. El módulo **Meses de cobranza** está implementado en fase 1, pendiente de aplicar y validar su migración. Los Excel originales no se modifican.

## Conexión a PostgreSQL

Cada persona se conecta a PostgreSQL con su propio usuario y contraseña. El servidor guarda la contraseña únicamente en la memoria del proceso durante la sesión; no configures una cuenta compartida, `PGUSER`, `PGPASSWORD`, `DATABASE_URL` ni `API_KEY`.

Configura solo el host, puerto y nombre de la base de datos en la PowerShell donde iniciarás Uvicorn:

```powershell
$env:PGHOST = "<servidor PostgreSQL>"
$env:PGPORT = "5432"
$env:PGDATABASE = "cobranzas"
$env:PGDATABASE = "cobranzas"
```

Cada solicitud abre su conexión con las credenciales de la sesión activa. La cookie contiene solo un identificador aleatorio opaco; al reiniciar el servidor se invalidan todas las sesiones.

## Aplicar migraciones

Ejecuta cada archivo una sola vez, en orden, como administrador PostgreSQL (`postgres`). La migración 005 instala una función `SECURITY DEFINER` que crea roles limitados, por lo que requiere una cuenta con permisos para administrar roles. Las migraciones crean tablas para los lotes, preservan las columnas originales y otorgan permisos a los roles del esquema:

```powershell
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\001_remesas.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\002_base4_historico.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\003_erp_operaciones.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\004_periodo_norm.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\005_admin_user_management.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\006_manage_app_users.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\007_per_user_sessions.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\009_payroll_email_dispatch.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\010_base4_review_alerts.sql"
psql -h $env:PGHOST -p $env:PGPORT -U postgres -d $env:PGDATABASE -v ON_ERROR_STOP=1 -f "C:\cobranzas-backend\migrations\011_base4_review_permissions.sql"
```

Si `psql` no está en `PATH`, usa su ruta completa de instalación de PostgreSQL. No ejecutes estas migraciones contra otra base.
La migración 007 otorga a los roles de analista y supervisor lectura de sus asignaciones de entidades, y ejecución de funciones de administración al rol administrador. La función de gestión permite renombrar, cambiar el rol entre analista/supervisor, restablecer contraseña y activar/desactivar; desactivar bloquea el inicio de sesión sin borrar la cuenta ni sus asignaciones. No puede promover cuentas a administrador ni modificar cuentas administradoras. `cobranzas.periodo_norm(text)` unifica periodos `YYYYMM` y `YYYY-MM` como `YYYY-MM` al consultar fuentes distintas.

La migración `008_month_closure.sql` está preparada para **Meses de cobranza**, pero aún no se ha ejecutado. Añade el estado mensual, los datos de seguimiento y depósito que faltan, el catálogo de estados operativos y MES-DETALLE, las validaciones de cierre/reapertura y permisos de escritura limitados por columna para el rol supervisor. Los estados operativos y MES-DETALLE se guardan por separado del resultado financiero `INCLUIDO`/`EXCLUIDO`/`SIN_CONFIRMAR`; no alteran importes ni validaciones de cierre. Hasta que se autorice y aplique, los endpoints de Meses pueden responder que falta la migración.

La migración `009_payroll_email_dispatch.sql` es independiente de la 008 y crea la auditoría PostgreSQL necesaria para **Enviar planillas**. Debe aplicarse una vez con `postgres` antes de usar la vista previa o enviar correos. Registra borradores, pruebas, envíos y errores sin guardar el cuerpo del mensaje; envíos ya confirmados o pendientes bloquean duplicados del mismo periodo salvo que el administrador confirme explícitamente un reenvío. Un registro `PENDIENTE` indica que el resultado de Outlook podría ser incierto y se bloquea por seguridad.

## Ejecutar la aplicación

Durante las solicitudes de datos y cargas, la interfaz muestra una barra global indeterminada con mensajes rotativos. Las tareas que reportan avance real, como generar planillas, mantienen además su porcentaje propio.

```powershell
cd C:\cobranzas-backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
python -m uvicorn app.main:app --reload --port 8765
```

Por defecto, abre <http://127.0.0.1:8765>; la aplicación solo acepta conexiones desde este equipo. Inicia sesión con tu cuenta PostgreSQL individual; la contraseña se valida contra PostgreSQL y permanece únicamente en la memoria del servidor durante un máximo de 8 horas. La cookie `HttpOnly` y `Secure` en HTTPS contiene solo un identificador aleatorio. Un reinicio del servidor invalida las sesiones.

### Inicio automático en Windows

Ejecuta una sola vez, desde tu cuenta de Windows:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\cobranzas-backend\setup_autostart.ps1"
```

El asistente solicita solo host, puerto y base de datos, y registra una tarea programada que inicia Uvicorn al iniciar sesión en Windows; no guarda credenciales de PostgreSQL ni la contraseña de Windows. PostgreSQL también debe tener su servicio en inicio automático. Para quitar la tarea, ejecuta `Unregister-ScheduledTask -TaskName "Cobranzas Backend"`.

Cada usuario ingresa sus credenciales individuales directamente en la aplicación.

### Acceso desde otras computadoras de la oficina

Para habilitar HTTPS desde la LAN, abre PowerShell como administrador y ejecuta una vez:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\cobranzas-backend\enable_lan_access.ps1"
```

El asistente crea un certificado HTTPS local, cambia el perfil de la red de oficina confirmada a **Privada**, actualiza la tarea programada y agrega una regla de firewall limitada a la subred local. El servidor escucha en todas las interfaces, pero el firewall limita el puerto 8765 al perfil privado y a la subred local.

En cada computadora de oficina, copia `Cobranzas-Office-RootCA.cer` desde el servidor e impórtalo en **Certificados del usuario actual > Entidades de certificación raíz de confianza** (en PowerShell: `Import-Certificate -FilePath "<ruta>\Cobranzas-Office-RootCA.cer" -CertStoreLocation Cert:\CurrentUser\Root`). Después abre la URL HTTPS que muestra el asistente. Si la IP del servidor cambia, reserva su dirección en el router o vuelve a configurar el certificado y la regla.

### Usuarios y roles

El inicio de sesión usa cuentas PostgreSQL individuales y reconoce las membresías `rol_administrador`, `rol_supervisor` y `rol_analista`. Las cuentas supervisor y analista son de solo lectura; únicamente administrador puede ejecutar operaciones de escritura. Cada auditoría de operación incluye el usuario autenticado.

Después de aplicar las migraciones 005 a 007, inicia sesión con la cuenta administradora y abre **Usuarios**. Desde ese panel puedes crear cuentas de analista o supervisor, asignar una o varias unidades ejecutoras y cambiar las asignaciones más adelante. Las consultas y los conteos de la API se limitan a las entidades asignadas; una cuenta sin entidades no recibe datos. La contraseña inicial solo se usa para crear el login PostgreSQL y no se devuelve ni se guarda en la aplicación. Entrégala al usuario por un canal seguro. El panel no permite crear otros administradores.

Las cuentas PostgreSQL que ya existían antes del panel deben recibir sus entidades desde **Usuarios**; sin asignación, no verán datos. Si necesitas crear manualmente una cuenta de forma excepcional, el administrador PostgreSQL puede ejecutar:

```sql
CREATE ROLE usuario_analista LOGIN;
GRANT rol_analista TO usuario_analista;
```

Luego establece la contraseña de esa cuenta dentro de `psql` con `\password usuario_analista`; no la incluyas en una sentencia SQL ni en el historial de PowerShell. Para las cuentas que ya existen, solo hace falta otorgarles el rol correspondiente con `GRANT`.

## Flujo de datos

### Remesas nuevas

En **Remesas**, selecciona el archivo `.xlsx` o `.xlsm` y pulsa **Validar remesa**. Se revisan los campos requeridos, DNI, fecha, cuotas, montos, régimen, estado aprobado y duplicados dentro del mismo archivo. La vista previa muestra el periodo y conteos, sin mostrar datos personales. Solo al pulsar **Guardar en PostgreSQL** se ejecuta una transacción.

- Guarda cada columna original en `cobranzas.remesa_registro.datos_origen`.
- Vincula o crea trabajador, entidad, contrato y operación.
- Mapea `CAS` a `CAS`, `NOMBRADO`/`276` a `NOM` y conserva `SERUMS` como régimen independiente.
- Si el archivo ya fue importado, lo rechaza por SHA-256.
- Si un contrato existente tiene datos financieros distintos, cancela toda la transacción para revisión.

### Generar planillas

El módulo **Generar planillas** está disponible para administradores. Mantiene el formato anterior con las hojas `PARA LISTADO`, `PARA CARTA` y `PRN Y TXT`; también acepta el consolidado `.xlsm` con `LISTADO`, `CARTA` y `PLANTILLA_MCT`. La vista previa muestra cantidades, unidades, régimen, importes y avisos; no muestra DNI ni nombres.

Al seleccionar **Excel MCT**, el sistema genera un `.xlsx` por Unidad Ejecutora, empresa y casillero, dentro de la carpeta de esa Unidad Ejecutora en el mismo ZIP que las cartas/listados. Usa el periodo y tipo de planilla de `PLANTILLA_MCT`, conserva sus primeras 15 columnas, exporta `finicre` como `AAAAMMDD` y mantiene `nro` como texto con ceros iniciales. Esa fuente no contiene los campos necesarios para PRN/TXT; al seleccionar MCT, esas opciones se desactivan.

La generación informa el avance mientras crea y empaqueta los archivos. Los trabajos se consultan mediante `POST /api/v1/payroll/jobs`, `GET /api/v1/payroll/jobs/{job_id}` y `GET /api/v1/payroll/jobs/{job_id}/download`; pertenecen al administrador que los inició y se conservan temporalmente en memoria. Los trabajos finalizados caducan a los 15 minutos; el servidor admite hasta dos generaciones simultáneas y ocho trabajos almacenados.

El listado y los totales de cartas se procesan por separado; no se emparejan filas de distintas hojas por su posición. Los PRN/TXT mantienen el formato de ancho fijo y codificación CP1252 del generador anterior. Las cartas se pueden descargar como PDF o Word e incluir el listado como anexo. Para generar cartas, el servidor Windows debe tener Microsoft Word instalado y disponible para la cuenta que ejecuta Uvicorn.

El libro y las plantillas se procesan en memoria; el servidor no conserva los archivos cargados ni los documentos generados. El módulo no ejecuta macros del libro Excel ni modifica PostgreSQL.

**Enviar planillas** permite usar una lista TXT o, después de generar un ZIP, las unidades incluidas en él; ambas opciones se cruzan con una hoja de un Excel de contactos: la columna A contiene la entidad y las demás columnas se revisan para extraer y deduplicar direcciones. La vista previa muestra errores, sugerencias de coincidencia, correos editables, adjuntos por entidad y envíos previos del periodo. Para una confirmación sin adjuntos basta el TXT, el Excel de contactos y el periodo seleccionado; no se necesita generar un ZIP. Para adjuntar PRN/PDF/Word/TXT/Excel MCT o usar las unidades del ZIP, sí se requiere generar primero el paquete, que se conserva en memoria durante 15 minutos. También permite usar CC y firma, seleccionar una cuenta Outlook, enviar una prueba, guardar borradores, espaciar o cancelar el procesamiento y descargar el historial PostgreSQL como CSV. El envío real solo inicia tras una confirmación explícita.

El envío utiliza Outlook clásico mediante COM y el perfil de Windows de la cuenta que ejecuta el backend; no usa SMTP ni almacena credenciales de correo. Para operar, esa sesión de Windows debe tener Outlook configurado y accesible. No se debe ejecutar el backend como servicio no interactivo para esta función. La disponibilidad COM del perfil debe comprobarse en la máquina de producción antes de enviar correos reales.

### Historial BASE4

En la misma pantalla, la migración conserva todas las filas y columnas originales en PostgreSQL y convierte las columnas BA:HX en 60 registros verticales por fila.

- Las filas con datos incompletos, DNI o cuotas inválidas, régimen no reconocido, estados ambiguos o claves repetidas se guardan como `PENDIENTE_REVISION`, con sus observaciones y sin crear operaciones activas.
- Si una fila válida encuentra un contrato existente con datos financieros distintos, se guarda igualmente como pendiente de revisión; no se modifica el contrato existente y las demás filas pueden continuar.
- En las seis bases actuales, el nombre del archivo asigna cada fila al gestor (`mariajose`, `mathias`, `cristian`, `eduardo`, `angie` o `mercedes`). Las alertas se muestran en **Historial BASE4** y cada gestor solo ve las suyas; el administrador ve todas.
- El administrador puede activar o desactivar el permiso **Edición BASE4** desde **Usuarios**. Un gestor autorizado puede proponer correcciones únicamente para las alertas asignadas a su cuenta.
- Las correcciones propuestas pueden actualizar DNI, contrato, fecha, nombres, código de trabajador, unidad ejecutora, cuotas, montos, condición laboral, tipo de venta y estado final. Se guardan con historial de cambios, sin alterar los datos originales, y quedan pendientes hasta que el administrador las valide.
- Al validar, el sistema vuelve a ejecutar las reglas BASE4 y comprueba duplicados/conflictos. Solo entonces vincula la fila con trabajador, contrato y operación; los cambios y la aprobación quedan auditados.
- Las operaciones históricas quedan con `requiere_revision = true`; las cuotas pagadas no se deducen porque los campos originales no concuerdan de forma fiable. Las operaciones con estado ambiguo quedan `PENDIENTE_REVISION`.
- Las proyecciones futuras deben excluir `requiere_revision = true` hasta la conciliación manual.
- El SHA-256 evita volver a importar el mismo archivo.

En **Importar las bases actuales por gestor**, el administrador puede validar y cargar en una sola transacción las seis hojas principales: `BaseDatos` (María José, Cristian y Eduardo), `BaseDatos actualizada` (Mathias), `BASE` (Angie) y `BD0` (Mercedes). El gestor se identifica por el nombre del archivo; la pestaña auxiliar `BaseDatos por Revisar` no se incluye. La vista previa identifica claves DNI/unidad/contrato repetidas entre gestores; para cada repetición, el administrador elige la copia válida y las demás también se guardan pendientes de revisión. La carga es de combinación: no elimina datos existentes; los archivos ya importados se rechazan por SHA-256.

## Endpoints

- `GET /health`
- `POST /api/v1/auth/login`
- `GET /api/v1/auth/me`
- `POST /api/v1/auth/logout`
- `GET /api/v1/auth/users` (administrador)
- `GET /api/v1/auth/users/assignable-entities` (administrador)
- `POST /api/v1/auth/users` (administrador)
- `PATCH /api/v1/auth/users/{username}` (administrador)
- `PUT /api/v1/auth/users/{username}/entities` (administrador)
- `PUT /api/v1/auth/users/{username}/base4-review` (administrador)
- `GET /api/v1/entities`
- `GET /api/v1/workers`
- `GET /api/v1/historical/base4/records`
- `GET /api/v1/historical/base4/alerts`
- `PUT /api/v1/historical/base4/alerts/{id_base4_registro}/correction`
- `POST /api/v1/historical/base4/alerts/{id_base4_registro}/approve` (administrador)
- `GET /api/v1/reports/account-statements/contracts`
- `GET /api/v1/reports/account-statements/{id_operacion}`
- `GET /api/v1/alerts/{id_operacion}/review`
- `PUT /api/v1/alerts/{id_operacion}/review/periods`
- `POST /api/v1/alerts/{id_operacion}/review`
- `POST /api/v1/remittances/preview`
- `POST /api/v1/remittances/import`
- `POST /api/v1/payroll/preview`
- `POST /api/v1/payroll/jobs`
- `GET /api/v1/payroll/jobs/{job_id}`
- `GET /api/v1/payroll/jobs/{job_id}/download`
- `POST /api/v1/payroll/generate`
- `POST /api/v1/payroll/email/contact-sheets`
- `GET /api/v1/payroll/email/outlook/accounts`
- `GET /api/v1/payroll/email/history.csv?period=AAAA-MM`
- `POST /api/v1/payroll/email/{job_id}/preview`
- `POST /api/v1/payroll/email/{batch_id}/test`
- `POST /api/v1/payroll/email/{batch_id}/send`
- `GET /api/v1/payroll/email/batches/{batch_id}`
- `POST /api/v1/payroll/email/batches/{batch_id}/cancel`
- `POST /api/v1/historical/base4/preview`
- `POST /api/v1/historical/base4/import`
- `POST /api/v1/historical/base4/batch-preview`
- `POST /api/v1/historical/base4/batch-import`
- `GET /api/v1/months` y `POST /api/v1/months` (apertura por supervisor)
- `GET /api/v1/months/{period}/contracts` y `PUT /api/v1/months/{period}/contracts/{id_detalle}`
- `GET /api/v1/months/{period}/units` y `PATCH /api/v1/months/{period}/units/{id_ue}/tracking`
- `POST /api/v1/months/{period}/units/{id_ue}/contracts/discounted`
- `GET`/`POST /api/v1/months/{period}/units/{id_ue}/deposits` y `PATCH` para editar un depósito
- `GET /api/v1/months/{period}/summary` y `/closing-check`
- `POST /api/v1/months/{period}/close` (supervisor) y `/reopen` (administrador)

Los endpoints de negocio `/api/v1` requieren una sesión iniciada. Las vistas previas no escriben datos; las importaciones requieren confirmación explícita. Los archivos se procesan en memoria y no se guardan en el disco del servidor. El inicio y cierre de sesión están disponibles en `/api/v1/auth/login` y `/api/v1/auth/logout`; `/api/v1/auth/me` devuelve la identidad y el rol de la sesión actual.

La sección **Entidades** permite cambiar entre el directorio de entidades y **Usuarios** (trabajadores/clientes). Usuarios se agrupa por persona; al abrir una fila se muestran sus contratos, cuotas y saldos relacionados. Al abrir una entidad se consultan sus contratos y trabajadores asociados. Las cuotas históricas marcadas para revisión se muestran como pendientes de verificar, no como cifras confirmadas.

**Alertas** revisa periodos con actividad registrada en cada uno de los dos meses previos; no interpreta la falta de historial como un descuento de cero. Las sugerencias BASE4 se abren en una ficha donde se pueden corregir el resultado y el detalle de ambos meses; confirmar un mes sin descuento requiere registrar S/ 0.00 y explicar el motivo. Las correcciones quedan registradas en auditoría y actualizan los datos históricos usados por el estado de cuenta. Si se registra un descuento en alguno de los meses, la sugerencia de dos meses sin descuento deja de poder aplicarse. Cuando sigue vigente, solo se aplica si una persona marca la confirmación explícita.

La pestaña **Historial BASE4** permite consultar y buscar las filas que ya se importaron, con todas sus columnas originales y periodos. La tabla es de solo lectura y usa paginación; las filas pendientes se muestran en **Alertas pendientes de revisión**, con su fila de Excel, datos de referencia y observaciones.

La pestaña **Reportes** permite buscar contratos vinculados a BASE4 y generar un estado de cuenta seleccionando explícitamente un contrato. El cálculo usa los resultados mensuales mayores a S/ 0.005, distribuye cada descuento entre las cuotas y muestra todas las cuotas registradas, sin el límite de 18 filas de la macro. Los registros históricos conservan su marca de revisión y el documento indica que carece de valor legal. Se puede imprimir o guardar como PDF desde el navegador.

### Módulos operativos del ERP

La migración `003_erp_operaciones.sql` habilita los módulos **Contratos**, **Extracción y lotes**, **Alertas** y **Cheques**. Desde Contratos se pueden crear operaciones y registrar pagos directos. Las cuotas pagadas se recalculan desde el monto realmente pagado y el saldo. Extracción calcula una vista previa antes de crear un lote; los descuentos se aplican al saldo solo al confirmar sus resultados. Las diferencias requieren motivo; los sobre-descuentos quedan marcados en el detalle del lote. Las alertas son sugerencias que requieren confirmación explícita. Los cheques muestran el neto después de retención y la diferencia frente al depósito.

**Meses de cobranza** organiza cada periodo en Contratos, Unidades y Cuadro. El supervisor puede crear borradores para operaciones vigentes y autorizadas, registrar resultados y seguimiento, y validar/cerrar el mes; el administrador puede reabrirlo. En Contratos se registran por separado el estado operativo mensual (PLANILLA - VISO, CONTADO, SUSPENDIDO, CANCELADO, entre otros) y MES-DETALLE, sin sustituir el resultado del descuento. El cierre exige resultados completos y depósito para las unidades con descuento; la falta de presentación y las diferencias de importes se muestran como advertencias. La descarga de planillas queda deshabilitada hasta confirmar la estructura real de archivos que genera la aplicación de escritorio.

El régimen `SERUMS` se conserva separado de CAS y NOM en importaciones, contratos y consultas. En **Generar planillas** usa la misma estructura existente de PRN/TXT; no se convierte a otro régimen.

El ZIP del ERP contiene la aplicación, no los datos guardados en su navegador. No se cargan sus registros de demostración ni se reemplazan datos de PostgreSQL. La migración del respaldo JSON local requiere primero exportarlo desde **Datos e historial** del ERP original y revisarlo; ese flujo de vista previa e importación todavía no está habilitado en esta versión.

## Pruebas

```powershell
py -m pip install pytest
python -m pytest -q
```

Las pruebas unitarias no requieren una conexión PostgreSQL. La carga efectiva requiere credenciales, conectividad y aplicar las migraciones.
