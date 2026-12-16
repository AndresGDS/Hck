# Aparta

Reservas con anticipo. La cita **no existe hasta que el anticipo se confirma** por CoDi (API de pey, producción).
El cliente elige qué paga por CoDi: **solo el anticipo** (el resto en el local) o **el total** desde ese momento.
Todo el flujo es automático, sin aprobación del dueño:

`elige horario → se aparta el horario → QR de anticipo → pago → webhook → CONFIRMADA`
`sin pago a tiempo → el horario se libera solo`

> El nombre del proyecto no incluye "pey" ni "CoDi" (regla del hackatón); en la descripción puede decirse "usa CoDi" o "integrado con el API de pey".

## Estructura

```
app/
  main.py              rutas HTTP, errores, tareas de fondo
  config.py            variables de entorno (pydantic-settings)
  models.py            tablas (SQLAlchemy); dinero en centavos (enteros)
  estados.py           máquina de estados (única vía para cambiar el estado)
  pey.py               cliente del API de pey + verificación de firma (Standard Webhooks)
  servicios/agenda.py  disponibilidad y reserva (doble reserva evitada por restricción única)
  servicios/pagos.py   webhook, consulta de respaldo, expiración, pagos tardíos/duplicados
  servicios/cobros_dueno.py  cobros de saldo, extra y libres del dueño (con código público /p/{codigo})
  servicios/sms.py     SMS saliente 1 vía (SMSMasivos MX / Twilio), GSM-7 <=160 chars, idempotente
  servicios/promociones.py  pronóstico de ocupación y sugerencias de promoción (el dueño decide)
  whatsapp/            asistente del dueño en WhatsApp (Meta Cloud API / Kapso) con notas de voz y botones
  telegram/            asistente opcional del dueño en Telegram
  ia/llm.py            cliente de Gemini/Ollama, transcripción de voz y guardia anti-cifras-inventadas
  ia/reserva_chat.py   reserva conversacional (propone; nunca cobra)
  ia/asistente_dueno.py  preguntas del dueño sobre su negocio (solo lectura)
  tareas.py            bucles de fondo (reconciliación, expiración, sugerencias, avisos WA/TG, SMS)
  static/              reservar.html (cliente), pagar.html (/p/{codigo}) y panel.html (dueño)
scripts/generar_historial.py  historial SINTÉTICO para demostrar pronóstico y sugerencias
tests/                 248+ pruebas automatizadas (clientes falsos solo aquí)
```

## IA: qué hace y qué NO hace

Principio: **la IA interpreta y redacta; el código calcula y cobra.** Ningún monto, horario ni cobro sale de un modelo.

| Función | Qué hace la IA | Qué garantiza el código |
|---|---|---|
| Reserva conversacional (`/api/chat`) | Entiende "quiero corte el viernes por la tarde" y arma una propuesta con herramientas | Precios y horarios vienen de las herramientas; el texto de confirmación lo escribe el código; **solo se cobra al pulsar «Confirmar y pagar»** (mismo endpoint que el formulario). Si no hay IA, el formulario sigue igual |
| Promociones sugeridas | (Opcional) reescribe el motivo en tono natural | El pronóstico es un promedio por día/hora de las últimas semanas; tope de descuento (20 %), múltiplos de 5, sin traslapes, no reinsiste en lo rechazado. **Una sugerencia no cambia ningún precio hasta que el dueño la acepta**, y las reservas nunca esperan al dueño |
| Asistente del dueño | Elige una de 5 consultas predefinidas y redacta la respuesta | Solo lectura (no puede cancelar, cambiar precios ni aceptar promociones); las cifras salen de SQL y se muestran las tablas fuente |

- **Guardia anti-invención:** si el texto del modelo trae un número que no está en los resultados calculados (o, en las sugerencias, omite alguno), se descarta y se usa la plantilla o la tabla.
- **Historial sintético:** para la demo no hay ventas reales, así que `python -m scripts.generar_historial` crea citas marcadas `sintetica=True`. El panel, las sugerencias y el asistente lo **declaran** ("basado en historial de ejemplo"), y esas citas no cuentan en los KPIs. Con ventas reales, el pronóstico las usa solas.
- **Modelo local o en la nube (a elegir con `LLM_PROVEEDOR`):**
  - `ollama` — modelo LOCAL con [Ollama](https://ollama.com): `ollama pull qwen2.5:7b-instruct`, luego `LLM_PROVEEDOR=ollama`. Sin claves y sin que los datos salgan de tu equipo. Los modelos chicos fallan más al llamar herramientas, pero las guardias (cifras, texto de confirmación fijo, solo lectura) hacen que un error degrade a "usa el formulario", no a un cobro o dato incorrecto. Si tu equipo es justo, prueba `qwen2.5:3b-instruct` (menos fiable) o sube `OLLAMA_TIMEOUT`.
  - `gemini` — nube (Google) con `GEMINI_API_KEY`. Se envían a Google los mensajes del chat, las preguntas del dueño y los resultados de las consultas; **no** claves, CLABE ni datos de pago. Declararlo como componente de terceros.
  - `ninguno`/`auto` sin clave — la app funciona completa sin IA.
  - Cloud Run no alcanza un Ollama en tu laptop: para la demo en vivo córrelo en local, o expón Ollama con un túnel, o usa Gemini en la nube.
- Límite de 20 mensajes/min por IP en el chat (en memoria, por instancia).

## Verlo funcionando sin credenciales (modo demo)

Requisitos: **Python 3.11–3.13 oficial de python.org** (no el de MSYS2/`C:\msys64`, que no tiene instaladores para varias dependencias).

```powershell
py -3.12 -m venv .venv          # o: py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt  # PostgreSQL es aparte: pip install -r requirements-postgres.txt
python -m scripts.demo          # http://127.0.0.1:8000  ·  panel: /panel  (token: demo)
```

Cobros SIMULADOS (botón «Simular que ya pagué»; el webhook sí viaja firmado y pasa por la verificación real), 600+ citas de
ejemplo para el pronóstico y las sugerencias, y la IA que tengas configurada (`LLM_PROVEEDOR`). Sin IA configurada usa un
asistente DE REGLAS (no es IA) solo para poder ver el chat. No se usa en producción: vive en `scripts/`, fuera de `app/`.

Además trae simuladores web listos para probar los 3 canales sin credenciales:
- **WhatsApp del dueño** en `/demo/whatsapp` (ya vinculado, incluye botón de nota de voz demo, botones Confirmar/Cancelar y entrega de QR en imagen).
- **SMS del cliente (1 vía)** en `/demo/sms` (muestra los SMS reales de 1 segmento GSM-7 con enlaces clicables `/p/{codigo}`).
- **Telegram simulado** en `/demo/telegram` (opcional, ya vinculado).

## Ejecutar en local (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# Crea .env en la raíz con: PEY_API_KEY, PEY_WEBHOOK_SECRET y ADMIN_TOKEN
uvicorn app.main:app_produccion --factory --reload --port 8080
```

- Reservar: http://localhost:8080/
- Panel del dueño: http://localhost:8080/panel (pide `ADMIN_TOKEN`)
- Documentación de la API: http://localhost:8080/docs

La aplicación usa el API **de producción** de pey; no hay modo simulado. Cada reserva genera un cobro real:
mantén los precios del catálogo bajos mientras pruebas (`app/seed.py`).

## Pruebas

```powershell
python -m pytest -q
```

Para correr la misma suite contra PostgreSQL real (recomendado antes de entregar):

```powershell
docker run -d --name pg -e POSTGRES_PASSWORD=pg -e POSTGRES_DB=aparta_test -p 5544:5432 postgres:16
$env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:pg@localhost:5544/aparta_test"
python -m pytest -q
```

La suite cubre: reserva y cobro, confirmación por webhook, el mismo webhook dos veces, la misma transacción con otro
`webhook-id`, segundo pago sobre el mismo QR, monto distinto, firma inválida/vieja/alterada, reservas simultáneas
(solo ganan tantas como sillas), servicios largos, expiración, consulta de respaldo, pago tardío (reactiva o
revisión manual), fallo del proveedor al crear el cobro, push, transiciones inválidas y autenticación del panel, además de
promociones (aceptar/rechazar/tope/no reinsistir/precio descontado en el QR), chat (propone sin cobrar, cifras inventadas,
IA caída, límite) y asistente (solo lectura, cifras reales).

## Mi negocio: giro, textos, horario, servicios y lugares (desde el panel)

La pestaña **Mi negocio** del panel permite adaptar la herramienta a salón, consultorio médico, dentista, spa u otro giro **sin tocar código ni `.env`**:

- **Plantillas por giro:** cambian el título, el mensaje de bienvenida y los nombres que ve el cliente («Consulta»/«Paciente»/«Consultorio», «Servicio»/«Cliente»/«Silla», etc.). Opcionalmente agregan servicios de ejemplo; **nunca borran** servicios ni citas.
- **Datos del negocio:** nombre, dirección y teléfono (se muestran en la página del cliente), y los tres nombres personalizables.
- **Horario:** apertura, cierre, días de atención, intervalo entre citas (10–60 min; solo si no hay citas futuras) y anticipación mínima. Cambiarlo no cancela citas ya hechas.
- **Servicios:** crear, editar precio/duración/anticipo y ocultar. Los cambios aplican a reservas nuevas; las citas existentes conservan su precio. Siempre queda al menos un servicio activo.
- **Lugares de atención** (sillas, consultorios, profesionales): cada uno atiende una cita a la vez; agregar más permite más citas simultáneas.

Se guarda en la tabla `negocio` (una fila) y **manda sobre el `.env`**, que solo da los valores iniciales. Con varias instancias, cada una relee la configuración con una caché de 2 s. En giros de salud, la plantilla recuerda no capturar datos clínicos: la herramienta solo guarda nombre y contacto.

> Cambio de esquema: tabla nueva `negocio` (se crea sola con `create_all`).

## Anticipo o pago total

`POST /api/citas` acepta `pago: "anticipo" | "total"` (por defecto `anticipo`). El QR se genera por ese monto (con la promoción
ya aplicada) y la cita solo se confirma si el webhook trae **exactamente** ese monto; si el cliente paga otra cantidad queda
`MONTO_DISTINTO` para revisión. La respuesta incluye `cobrado_ahora` y `saldo_local`. El anticipo mínimo nunca es 0.

> Cambio de esquema: se agregó la columna `citas.pago_total`. La app usa `create_all` (sin migraciones): en tu base de demo
> existente borra `aparta.db` (o `ALTER TABLE citas ADD COLUMN pago_total BOOLEAN DEFAULT FALSE`) antes de arrancar.

## Cobros del dueño: saldo y extras

Desde **Agenda y cobros**, cada cita confirmada tiene un botón **Cobrar**. Abre un diálogo donde eliges:

- **Saldo pendiente**: lo que falta del precio (puedes cobrar una parte; nunca más que el saldo).
- **Cobro extra**: un monto y un concepto libre (por ejemplo, «tinte adicional»). No reduce el saldo.
- **Cómo cobrar**: QR en pantalla para que el cliente escanee, o solicitud al celular del cliente (push de CoDi).

El panel pide **confirmar** (monto, a quién y por qué canal) antes de generar nada y muestra el estado en vivo hasta que se paga.

Reglas de seguridad (las aplica el servidor, no la pantalla):

- Solo con el token de administrador; el QR de estos cobros no es público.
- **Tope por cobro** (`COBRO_DUENO_MAX_PESOS`, por omisión $5,000).
- **Un solo cobro pendiente por cita**: lo garantiza la base de datos (índice único parcial), así que dos clics no cobran doble.
- **Pausar cobros**: botón en el panel. Detiene reservas y cobros nuevos; los pagos en camino se siguen registrando.
- Un pago con monto distinto queda en revisión; un segundo pago sobre el mismo cobro se marca como duplicado. Si el cliente paga un QR vencido o anulado, el dinero se registra igual.
- El modelo de lenguaje nunca crea cobros: solo una acción explícita y confirmada del dueño.

> Cambio de esquema (la app usa `create_all`, sin migraciones). En una base de demo basta con borrar `aparta.db`. En PostgreSQL:
> ```sql
> ALTER TABLE cobros ADD COLUMN tipo VARCHAR(10) NOT NULL DEFAULT 'anticipo';
> ALTER TABLE cobros ADD COLUMN concepto VARCHAR(80) NOT NULL DEFAULT '';
> ALTER TABLE cobros DROP CONSTRAINT cobros_cita_id_key;
> CREATE INDEX ix_cobros_cita_id ON cobros (cita_id);
> CREATE UNIQUE INDEX uq_cobro_anticipo_por_cita ON cobros (cita_id) WHERE tipo = 'anticipo';
> CREATE UNIQUE INDEX uq_cobro_dueno_pendiente_por_cita ON cobros (cita_id) WHERE tipo <> 'anticipo' AND estado = 'pendiente';
> ALTER TABLE negocio ADD COLUMN cobros_pausados BOOLEAN NOT NULL DEFAULT FALSE;
> -- cobros libres (sin cita) y origen del cobro:
> ALTER TABLE cobros ALTER COLUMN cita_id DROP NOT NULL;
> ALTER TABLE cobros ADD COLUMN telefono VARCHAR(10);
> ALTER TABLE cobros ADD COLUMN origen VARCHAR(10) NOT NULL DEFAULT 'panel';
> CREATE UNIQUE INDEX uq_cobro_libre_pendiente_por_telefono ON cobros (telefono) WHERE tipo = 'libre' AND estado = 'pendiente' AND telefono IS NOT NULL;
> -- enlace público corto (/p/{codigo}) para SMS y pantalla completa:
> ALTER TABLE cobros ADD COLUMN codigo VARCHAR(24);
> CREATE UNIQUE INDEX uq_cobros_codigo ON cobros (codigo);
> ```
> Las tablas `telegram_*`, `whatsapp_*` y `sms_*` son nuevas y `create_all` las crea solas.

### Arquitectura omnicanal: Web + WhatsApp (dueño) + SMS 1 vía (cliente)

- **Web (`/`, `/panel`, `/p/{codigo}`):** el cliente reserva con formulario o chat IA, descarga su cita en `.ics` y paga cualquier cobro de saldo/extra/libre desde un enlace público corto (`/p/{codigo}`) sin exponer datos personales (`Cache-Control: no-store`). El panel incluye KPI de ahorro estimado vs. terminal tradicional, QR en pantalla completa, historial de cobros libres y vinculación de WhatsApp/SMS.
- **Asistente de WhatsApp del dueño (`WHATSAPP_PROVEEDOR=meta` o `kapso`):**
  - Verificación criptográfica obligatoria (`X-Hub-Signature-256` en Meta / HMAC en Kapso) y verificación `GET /webhooks/whatsapp`.
  - Vinculación segura desde el panel con `/vincular CÓDIGO` (o `WHATSAPP_DUENO_TELEFONO`). Cualquier otro número se ignora en silencio.
  - Soporta **texto y notas de voz**: el audio se transcribe con Gemini (sin retener bloqueos de BD) y pasa por el mismo intérprete determinista y confirmación explícita por botón (**Confirmar QR / Enviar Push / Cancelar**). El LLM nunca cobra ni confirma por sí solo.
  - Respeta la ventana gratuita de 24 h de Meta (con soporte opcional de `WHATSAPP_TEMPLATE_AVISO` fuera de ventana).
- **SMS saliente de 1 vía para clientes (`SMS_PROVEEDOR=smsmasivos` o `twilio`):**
  - Envía confirmaciones de cita, enlaces cortos `/p/{codigo}` y recibos de pago a clientes con celular de 10 dígitos.
  - Sanitización estricta a **GSM-7 básico de 1 septeto (`<= 160` caracteres = 1 segmento)**, idempotencia por clave única (`sms_envios`) y tolerancia a fallos (un error de SMS nunca interrumpe reservas ni pagos).

### Cobro libre (sin cita)

El botón **+ Cobro libre** cobra un monto a quien quieras, sin que tenga cita (una venta suelta): con QR para que escanee o con una
solicitud push al celular (10 dígitos; acepta `+52`, espacios y guiones). Solo se permite un cobro libre pendiente por teléfono.

## Asistente de Telegram (opcional)

Un bot privado que (1) te avisa de citas confirmadas, pagos recibidos, cobros vencidos, pagos con monto raro, promociones sugeridas y un
resumen de la agenda cada mañana, y (2) cobra por escrito. Los clientes siguen usando solo la página web.

Cómo activarlo:

1. En Telegram abre `@BotFather`, escribe `/newbot` y guarda el token. **No lo pegues en ningún chat ni lo subas a git.**
2. Ponlo en `.env`: `TELEGRAM_BOT_TOKEN=...` (opcional: `ASISTENTE_NOMBRE=Aparta`) y reinicia.
3. En el panel, **Asistente de Telegram → Vincular mi Telegram**; envía `/vincular CÓDIGO` a tu bot (el código sirve una vez y vence en 10 min).
   Solo ese chat puede dar órdenes; a cualquier otra persona el bot no le responde.

Qué le puedes escribir (con o sin el nombre del asistente al inicio):

| Orden | Resultado |
|---|---|
| `cobra $45 al 5567485873` | solicitud push al celular (cobro libre) |
| `cobra 45 por shampoo` | QR que el bot te manda como imagen (cobro libre) |
| `cobra el saldo a María` | saldo pendiente de la cita de María |
| `cobra 350 a María por el tinte` | cobro extra sobre su cita |
| `qué hay hoy` · `pausar cobros` | agenda de hoy · detiene reservas y cobros nuevos |
| `cuánto gané este mes` | consultas de solo lectura (requiere LLM) |

**Siempre pide confirmación:** el bot responde «Se cobrarán $45.00 al 55 6748 5873 con solicitud push… ¿Confirmas?» con botones
**Confirmar / Cancelar**. El botón sirve una sola vez, caduca (2 min por defecto) y una orden nueva cancela la anterior. Las órdenes de
cobro se interpretan con reglas (no con el modelo de lenguaje) y se validan con el mismo servicio que el panel: tope por cobro, pausa,
un cobro pendiente por cita o teléfono. Un teléfono con 11 dígitos se rechaza en lugar de adivinar.

Modos de conexión: sin `TELEGRAM_WEBHOOK_URL` el bot consulta a Telegram (polling; ideal para tu computadora o una sola instancia). En
Cloud Run usa webhook: `TELEGRAM_WEBHOOK_URL=https://TU-SERVICIO/webhooks/telegram` y `TELEGRAM_WEBHOOK_SECRET=<cadena larga aleatoria>`;
los avisos corren como tarea de fondo, así que mantén al menos una instancia activa (`--min-instances 1`). Las notas de voz son el
siguiente paso; por ahora el bot pide el texto.

## Recibir el webhook (probar en local)

1. Expón tu puerto: `cloudflared tunnel --url http://localhost:8080` (o `ngrok http 8080`). Copia la URL HTTPS.
2. En **portal.pey.mx/developers** → engrane de tu API key → agrega `https://TU-URL/webhooks/pey` → **Crear Webhook**.
3. Copia el secreto que se muestra (`whsec_...`) a `PEY_WEBHOOK_SECRET` y reinicia.
4. Cada API key admite **un solo webhook**: al pasar a la URL pública definitiva, cambia la URL del mismo webhook.

Aunque el webhook no llegue (túnel caído, reintentos fuera de la ventana de 5 min), una tarea de fondo consulta cada
10 s `GET /transaction/codi/qr/{id}` de los cobros pendientes y concilia igual.

## Despliegue en Google Cloud Run

Las tareas de fondo necesitan CPU fuera de las peticiones: usa `--no-cpu-throttling` y `--min-instances=1`.
Guarda `DATABASE_URL`, `PEY_API_KEY`, `PEY_WEBHOOK_SECRET` y `ADMIN_TOKEN` en Secret Manager.

```powershell
gcloud run deploy aparta `
  --source . `
  --region us-central1 `
  --allow-unauthenticated `
  --min-instances 1 `
  --no-cpu-throttling `
  --set-env-vars "NEGOCIO_NOMBRE=Estudio Demo,SEMBRAR_DEMO=true" `
  --set-secrets "DATABASE_URL=aparta-database-url:latest,PEY_API_KEY=aparta-pey-key:latest,PEY_WEBHOOK_SECRET=aparta-pey-webhook:latest,ADMIN_TOKEN=aparta-admin-token:latest"
```

Se puede escalar a varias instancias: la idempotencia no depende de memoria sino de restricciones únicas en la base
(`pagos.transaction_id`, `webhook_eventos.webhook_id`, `ocupaciones(recurso, bloque)`, `cobros.cita_id`).

## Cómo se garantiza que no se cobre ni se agende dos veces

| Riesgo | Protección |
|---|---|
| Dos personas piden el mismo horario | Restricción única `(recurso, bloque)`; gana una, la otra recibe 409 |
| Webhook repetido | `webhook-id` único + `transaction_id` único |
| Un QR pagado dos veces (pey lo permite hasta que expire) | El segundo pago se registra como `PAGO_DUPLICADO`, sin cambiar la cita; el dueño lo devuelve |
| Monto distinto al cobrado | La cita pasa a `REVISION_MANUAL` |
| Webhook perdido | Consulta de respaldo cada 10 s y antes de expirar |
| Pago después de expirar | Se reactiva si el horario sigue libre; si no, `REVISION_MANUAL` (reembolso manual) |
| Cobro que no se pudo crear | La cita queda `FALLIDA` y el horario se libera |
| Cobros no solicitados | Solo se cobra al pedir una reserva; el QR se muestra a quien la pidió; máx. 2 pendientes por contacto |

## Checklist antes de la demo

- [ ] Cuenta bancaria de cobro en estado `ACTIVE` y API key de producción.
- [ ] Webhook registrado con la URL pública definitiva y secreto actualizado.
- [ ] Un cobro real de punta a punta con tu app bancaria (anticipo de $1 a $10).
- [ ] **Dos QR a la vez**: otro equipo reportó un límite de un cobro vivo por comercio; confirma que contigo no ocurre.
- [ ] Dejar vencer un QR: la cita pasa a `EXPIRADA` y el horario vuelve a estar libre.
- [ ] Apagar el túnel unos segundos, pagar y verificar que la consulta de respaldo confirma.
- [ ] Notificaciones del banco activadas en el teléfono que va a pagar.
- [ ] Demo y repositorio con datos ficticios o propios (reglas del hackatón); sin CLABE ni teléfonos de terceros.
- [ ] `ADMIN_TOKEN` largo; credenciales fuera del repositorio.
- [ ] Video de máximo 3 minutos mostrando el cobro completo, y plan B grabado.

## Datos que se guardan

Nombre y contacto tecleados por quien reserva, horario, montos, identificadores de cobro y transacción, y la bitácora.
**No se guarda** el teléfono usado en el cobro por push, ni el `metadata` del webhook (que puede traer CLABE y clave de
rastreo del pagador). La documentación de pey no enumera los datos no almacenables: confirmar con legal@pey.mx.

## TODO y supuestos

- **No se ha probado contra el API real**: aquí no hay credenciales. Lo probado: 94 pruebas con cliente falso y la
  verificación REAL de firmas, en SQLite y en PostgreSQL 16, y un servidor en vivo con el cliente falso.
- Se asume que `codiQrId` del webhook = `id` de `POST /codi/qr` (ambos son el IDC). Si no coincidiera, el webhook queda
  como `WEBHOOK_SIN_COBRO` en la bitácora y la consulta de respaldo confirma el pago igualmente.
- Se asume que el `id` de las transacciones de `GET /transaction/codi/qr/{id}` = `transactionId` del webhook (si no, el
  único efecto es un aviso `PAGO_DUPLICADO` espurio, sin cambiar la cita).
- La documentación no describe reintentos, timeouts ni límites de uso (429). Se responde 200 rápido y se consulta con
  espera exponencial; los cobros se crean sin reintento automático para no duplicarlos.
- `numRef` = id de la cita (máx. 7 dígitos). El `numRef` del webhook se describe como "asignado por Banxico", así que no
  se usa para conciliar.
- Reembolsos: el API revisado no expone un endpoint; los duplicados, tardíos y montos distintos quedan marcados para que el dueño devuelva.
- Cobro por push implementado (`/codi/pn`) pero apagado por defecto (activar con `PUSH_HABILITADO=true` en `.env`).
- Pronóstico = promedio simple por (día, hora): línea base explicable. Un modelo (p. ej. XGBoost) solo se justifica con
  historial real; hay que compararlo contra esta línea base antes de adoptarlo.
- Las promociones no se acumulan (gana el mayor descuento) y las citas ya reservadas conservan su precio si el dueño desactiva la promoción.
- El chat no se probó con Gemini ni con Ollama reales (aquí no hay ninguno): las pruebas usan un LLM falso y un servidor HTTP simulado
  con el mismo formato. Verifica con tu modelo real que llama bien a las herramientas y ajusta `OLLAMA_MODEL`/`GEMINI_MODEL`.
- El precio se fija al crear la cita. Si el dueño desactiva una promoción entre la propuesta del chat y la confirmación, el monto final es el que muestra la pantalla de pago.
