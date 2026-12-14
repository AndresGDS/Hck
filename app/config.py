from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore", populate_by_name=True
    )

    app_name: str = "Aparta"
    negocio_nombre: str = "Estudio Demo"
    # Los siguientes se editan desde el panel (tabla `negocio`); aquí solo son los valores iniciales.
    negocio_giro: str = "salon"
    negocio_titulo: str = "Aparta tu lugar"
    negocio_descripcion: str = "Elige servicio y horario. Tu cita queda confirmada en cuanto pagas por CoDi: elige si apartas con un anticipo o pagas todo desde ahora."
    negocio_direccion: str = ""
    negocio_telefono: str = ""
    etiqueta_servicio: str = "Servicio"
    etiqueta_recurso: str = "Silla"
    etiqueta_cliente: str = "Cliente"
    log_level: str = "INFO"

    # Base de datos (PostgreSQL en producción; SQLite solo para desarrollo/pruebas)
    database_url: str = "sqlite:///./aparta.db"

    # API de pagos (producción). Credenciales SOLO por variables de entorno.
    pey_api_base_url: str = "https://api.pey.mx"
    pey_api_key: str = ""
    pey_webhook_secret: str = ""
    pey_bank_account_id: str = ""  # opcional; si se omite se usa la cuenta ligada a la API key
    pey_http_timeout: float = Field(default=15.0, gt=0)
    push_habilitado: bool = False  # el push cobra a un teléfono tecleado por el cliente: apagado por defecto

    # Panel del dueño
    admin_token: str = ""
    # Cobros que genera el dueño (saldo o extra)
    cobro_dueno_max_pesos: int = Field(default=5000, ge=1)  # tope por cobro
    cobro_dueno_expira_seg: int = Field(default=900, ge=360)
    cobros_activos: bool = True  # False = interruptor de emergencia (se edita en el panel)

    # Reglas de reserva
    hold_seconds: int = Field(default=600, ge=360)  # pey exige expiración mínima de 360 s
    grace_seconds: int = Field(default=45, ge=0)
    max_pendientes_por_contacto: int = Field(default=2, ge=1)
    zona_horaria: str = "America/Mexico_City"
    apertura: str = "10:00"
    cierre: str = "19:00"
    dias_abiertos: str = "0,1,2,3,4,5"  # 0 = lunes
    slot_min: int = Field(default=30, ge=15)
    min_anticipacion_min: int = Field(default=30, ge=0)

    # Tareas de fondo
    tareas_activas: bool = True
    intervalo_reconciliacion_seg: int = Field(default=10, ge=2)
    intervalo_expiracion_seg: int = Field(default=15, ge=2)
    espera_extra_si_pey_falla_seg: int = Field(default=300, ge=0)

    # URL pública de la app (para generar links cortos /p/{codigo} en SMS y WhatsApp)
    public_base_url: str = ""

    # Asistente de Telegram del dueño (opcional). El token SOLO por variable de entorno.
    telegram_bot_token: str = ""
    telegram_webhook_url: str = ""  # si se define, Telegram llama a esta URL (Cloud Run); si no, el bot consulta por polling
    telegram_webhook_secret: str = ""
    asistente_nombre: str = "Aparta"  # nombre con el que puedes llamarlo ("Aparta, cobra $45 al ...")
    telegram_resumen_hora: str = Field(default="08:00", pattern=r"^\d{2}:\d{2}$")
    telegram_propuesta_vigencia_seg: int = Field(default=120, ge=30, le=900)
    intervalo_avisos_seg: int = Field(default=5, ge=2)

    # Asistente de WhatsApp del dueño (Meta Cloud API o Kapso). Credenciales SOLO por variables de entorno.
    whatsapp_proveedor: str = Field(default="ninguno", pattern="^(ninguno|meta|kapso)$")
    whatsapp_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_app_secret: str = ""  # Meta: verificación HMAC-SHA256 (X-Hub-Signature-256)
    whatsapp_verify_token: str = ""  # Meta: verificación GET hub.challenge
    whatsapp_webhook_secret: str = ""  # Kapso: verificación HMAC del webhook
    whatsapp_api_version: str = "v21.0"
    whatsapp_kapso_url: str = "https://api.kapso.ai"
    whatsapp_dueno_telefono: str = ""  # opcional: 10 dígitos MX para pre-vincular al dueño
    whatsapp_template_aviso: str = ""  # opcional: plantilla Utility de Meta para avisos fuera de ventana 24h
    whatsapp_http_timeout: float = Field(default=15.0, gt=0)
    whatsapp_propuesta_vigencia_seg: int = Field(default=120, ge=30, le=900)

    # SMS saliente (1 vía) para clientes/pacientes: confirmaciones, links de pago y recibos.
    sms_proveedor: str = Field(default="ninguno", pattern="^(ninguno|smsmasivos|twilio)$")
    sms_api_key: str = ""  # SMSMasivos apikey | Twilio Account SID
    sms_api_secret: str = ""  # Twilio Auth Token (opcional en SMSMasivos)
    sms_from: str = ""  # Twilio número remitente E.164 (+52... / +1...)
    sms_codigo_pais: str = "52"
    sms_sandbox: bool = False  # True = modo prueba en SMSMasivos (valida sin gastar créditos reales)
    sms_http_timeout: float = Field(default=10.0, gt=0)
    intervalo_sms_seg: int = Field(default=5, ge=2)

    # Promociones sugeridas (siempre las acepta o rechaza el dueño)
    promo_descuento_max_pct: int = Field(default=20, ge=5, le=50)
    promo_umbral_ocupacion: float = Field(default=0.35, gt=0, lt=1)
    promo_max_ocupacion_actual: float = Field(default=0.5, gt=0, le=1)
    promo_min_citas_historial: int = Field(default=40, ge=1)
    promo_semanas_historial: int = Field(default=8, ge=2, le=26)
    promo_dias_adelante: int = Field(default=7, ge=1, le=21)
    promo_max_sugerencias: int = Field(default=5, ge=1, le=20)
    promo_bloques_minimos: int = Field(default=2, ge=1)
    intervalo_sugerencias_seg: int = Field(default=21600, ge=60)

    # IA (opcional): redacción de motivos, reserva conversacional y asistente del dueño
    llm_proveedor: str = Field(default="auto", pattern="^(auto|ollama|gemini|ninguno)$", validation_alias=AliasChoices("LLM_PROVIDER", "LLM_PROVEEDOR", "llm_proveedor"))
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b-instruct"
    ollama_timeout: float = Field(default=90.0, gt=0)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    llm_timeout: float = Field(default=25.0, gt=0)
    chat_max_por_minuto: int = Field(default=20, ge=1)

    # Catálogo de demostración (solo si la base está vacía)
    sembrar_demo: bool = True

    @property
    def dias_abiertos_set(self) -> set[int]:
        return {int(x) for x in self.dias_abiertos.split(",") if x.strip() != ""}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
