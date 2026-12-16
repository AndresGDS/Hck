"""Servicio de SMS saliente (1 via) para clientes/pacientes de Aparta.

Disenado para avisos transaccionales cortos en Mexico (confirmacion de cita, link de pago CoDi
y recibo de pago). Todos los mensajes se normalizan a 1 solo segmento GSM-7 (<= 160 caracteres
ASCII imprimibles) para evitar recargos por UCS-2 o mensajes multipart.
"""
import logging
import re
import unicodedata
from abc import ABC, abstractmethod
from datetime import timezone

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import Cita, Cobro, Evento, Servicio, SmsEnvio, SmsEstado
from app.servicios import cobros_dueno, negocio as negocio_svc

logger = logging.getLogger(__name__)

_REEMPLAZOS_GSM = str.maketrans({
    "¿": "",
    "¡": "",
    "«": '"',
    "»": '"',
    "“": '"',
    "”": '"',
    "‘": "'",
    "’": "'",
    "—": "-",
    "–": "-",
    "·": "-",
    "…": "...",
    "\u00a0": " ",
    "`": "'",
    "^": "",
    "{": "(",
    "}": ")",
    "[": "(",
    "]": ")",
    "\\": "/",
    "~": "-",
    "|": "/",
})

_EVENTOS_COBRO_CREADO = ("COBRO_SALDO_CREADO", "COBRO_EXTRA_CREADO", "COBRO_LIBRE_CREADO")
_EVENTOS_COBRO_PAGADO = ("COBRO_SALDO_PAGADO", "COBRO_EXTRA_PAGADO", "COBRO_LIBRE_PAGADO")


class ErrorSMS(RuntimeError):
    """Error al comunicarse con el proveedor de SMS."""


def _ocultar_secretos(texto: str, *secretos: str) -> str:
    resultado = texto
    for secreto in secretos:
        if secreto:
            resultado = resultado.replace(secreto, "***")
    return resultado


def _pesos(cts: int) -> str:
    return f"${cts / 100:,.2f}"


class SMSBase(ABC):
    proveedor: str

    @abstractmethod
    def enviar(self, telefono10: str, mensaje: str) -> str:
        """Envia un SMS a un telefono mexicano de 10 digitos y devuelve el ID del proveedor."""


class ClienteSMSMasivos(SMSBase):
    """Cliente HTTP para SMSMasivos (https://api.smsmasivos.com.mx/sms/send)."""

    proveedor = "smsmasivos"
    ENDPOINT = "https://api.smsmasivos.com.mx/sms/send"

    def __init__(
        self,
        api_key: str,
        codigo_pais: str = "52",
        timeout: float = 10.0,
        sandbox: bool = False,
        transporte: httpx.BaseTransport | None = None,
    ) -> None:
        clave = (api_key or "").strip()
        if not clave:
            raise ErrorSMS("SMS_API_KEY no esta configurado para SMSMasivos.")
        self._api_key = clave
        self._codigo_pais = (codigo_pais or "52").strip().lstrip("+") or "52"
        self._sandbox = bool(sandbox)
        self._http = httpx.Client(timeout=timeout, transport=transporte)

    def close(self) -> None:
        self._http.close()

    def enviar(self, telefono10: str, mensaje: str) -> str:
        try:
            resp = self._http.post(
                self.ENDPOINT,
                headers={"apikey": self._api_key},
                data={
                    "message": mensaje,
                    "numbers": telefono10,
                    "country_code": self._codigo_pais,
                    "sandbox": "1" if self._sandbox else "0",
                },
            )
        except httpx.HTTPError as exc:
            raise ErrorSMS(f"Error de red con SMSMasivos: {type(exc).__name__}") from None

        try:
            cuerpo = resp.json()
        except ValueError:
            cuerpo = None

        if resp.status_code >= 400:
            detalle = ""
            if isinstance(cuerpo, dict):
                detalle = str(cuerpo.get("message") or cuerpo.get("error") or cuerpo.get("detail") or "")
            detalle = _ocultar_secretos(detalle or f"HTTP {resp.status_code}", self._api_key)[:180]
            raise ErrorSMS(f"SMSMasivos rechazo el envio (HTTP {resp.status_code}): {detalle}") from None

        if isinstance(cuerpo, dict) and "success" in cuerpo and not cuerpo.get("success"):
            detalle = str(cuerpo.get("message") or cuerpo.get("error") or cuerpo.get("code") or "error")
            detalle = _ocultar_secretos(detalle, self._api_key)[:180]
            raise ErrorSMS(f"SMSMasivos rechazo el envio: {detalle}") from None

        if isinstance(cuerpo, dict):
            refs = cuerpo.get("references")
            data_obj = cuerpo.get("data")
            candidato = (
                cuerpo.get("id")
                or cuerpo.get("message_id")
                or cuerpo.get("reference")
                or (refs[0] if isinstance(refs, list) and refs else None)
                or (data_obj.get("id") if isinstance(data_obj, dict) else None)
            )
            if candidato is not None:
                return str(candidato)[:80]
        return ""


class ClienteTwilioSMS(SMSBase):
    """Cliente HTTP para Twilio Programmable Messaging."""

    proveedor = "twilio"

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        from_number: str,
        codigo_pais: str = "52",
        timeout: float = 10.0,
        transporte: httpx.BaseTransport | None = None,
    ) -> None:
        sid = (account_sid or "").strip()
        token = (auth_token or "").strip()
        origen = (from_number or "").strip()
        if not sid or not token or not origen:
            raise ErrorSMS("Credenciales de Twilio incompletas (SMS_API_KEY, SMS_API_SECRET, SMS_FROM).")
        self._account_sid = sid
        self._auth_token = token
        self._from_number = origen
        self._codigo_pais = (codigo_pais or "52").strip().lstrip("+") or "52"
        self._url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
        self._http = httpx.Client(timeout=timeout, transport=transporte, auth=(sid, token))

    def close(self) -> None:
        self._http.close()

    def enviar(self, telefono10: str, mensaje: str) -> str:
        try:
            resp = self._http.post(
                self._url,
                data={
                    "From": self._from_number,
                    "To": f"+{self._codigo_pais}{telefono10}",
                    "Body": mensaje,
                },
            )
        except httpx.HTTPError as exc:
            raise ErrorSMS(f"Error de red con Twilio: {type(exc).__name__}") from None

        try:
            cuerpo = resp.json()
        except ValueError:
            cuerpo = None

        if resp.status_code >= 400:
            detalle = ""
            if isinstance(cuerpo, dict):
                detalle = str(cuerpo.get("message") or cuerpo.get("code") or "")
            detalle = _ocultar_secretos(detalle or f"HTTP {resp.status_code}", self._auth_token)[:180]
            raise ErrorSMS(f"Twilio rechazo el envio (HTTP {resp.status_code}): {detalle}") from None

        if isinstance(cuerpo, dict) and cuerpo.get("sid"):
            return str(cuerpo["sid"])[:80]
        return ""


def crear_sms(settings: Settings) -> SMSBase | None:
    """Fabrica de cliente SMS segun settings.sms_proveedor. Devuelve None si esta desactivado o incompleto."""
    prov = (settings.sms_proveedor or "ninguno").strip().lower()
    if prov == "ninguno":
        return None
    if prov == "smsmasivos":
        if not (settings.sms_api_key or "").strip():
            logger.warning("SMS_PROVEEDOR=smsmasivos pero falta SMS_API_KEY; canal SMS desactivado.")
            return None
        return ClienteSMSMasivos(
            api_key=settings.sms_api_key,
            codigo_pais=settings.sms_codigo_pais,
            timeout=settings.sms_http_timeout,
            sandbox=settings.sms_sandbox,
        )
    if prov == "twilio":
        if not ((settings.sms_api_key or "").strip() and (settings.sms_api_secret or "").strip() and (settings.sms_from or "").strip()):
            logger.warning("SMS_PROVEEDOR=twilio pero faltan credenciales (SMS_API_KEY/SMS_API_SECRET/SMS_FROM); canal SMS desactivado.")
            return None
        return ClienteTwilioSMS(
            account_sid=settings.sms_api_key,
            auth_token=settings.sms_api_secret,
            from_number=settings.sms_from,
            codigo_pais=settings.sms_codigo_pais,
            timeout=settings.sms_http_timeout,
        )
    logger.warning("Proveedor SMS desconocido: %s", prov)
    return None


def limpiar_gsm7(texto: str, max_len: int = 160) -> str:
    """Normaliza texto a ASCII imprimible (32..126) sin acentos ni emojis y <= max_len caracteres.

    Garantiza que cada SMS quepa en 1 solo segmento GSM-7 (<= 160 caracteres).
    """
    if not texto or max_len <= 0:
        return ""
    s = texto.translate(_REEMPLAZOS_GSM)
    s = re.sub(r"[\r\n\t]+", " ", s)
    descompuesto = unicodedata.normalize("NFD", s)
    limpio = "".join(
        ch for ch in descompuesto
        if unicodedata.category(ch) != "Mn" and 32 <= ord(ch) <= 126
    )
    limpio = " ".join(limpio.split())
    if len(limpio) <= max_len:
        return limpio
    if max_len <= 3:
        return limpio[:max_len]
    corte = limpio[: max_len - 3]
    espacio = corte.rfind(" ")
    if espacio >= (max_len - 3) // 2:
        corte = corte[:espacio]
    return f"{corte.rstrip()}..."


def enmascarar_telefono(tel: str) -> str:
    """Enmascara un telefono de 10 digitos como 55****5678 para bitacoras y panel."""
    if not tel:
        return ""
    norm = cobros_dueno.normalizar_telefono(tel)
    d = norm if norm is not None else re.sub(r"\D", "", tel)
    if not d:
        return ""
    if len(d) <= 6:
        return "*" * len(d)
    return f"{d[:2]}{'*' * (len(d) - 6)}{d[-4:]}"


def url_pago_publico(settings: Settings, cobro: Cobro) -> str:
    """Genera el enlace corto publico /p/{codigo} si PUBLIC_BASE_URL y cobro.codigo estan presentes."""
    base = (settings.public_base_url or "").strip().rstrip("/")
    if not base or not cobro.codigo:
        return ""
    return f"{base}/p/{cobro.codigo}"


def enviar_idempotente(
    db: Session,
    sms: SMSBase,
    clave: str,
    telefono: str | None,
    mensaje: str,
) -> SmsEnvio | None:
    """Envia un SMS exactamente una vez por clave_idempotencia sin retener bloqueos de BD en red.

    - Si el telefono no es un celular mexicano de 10 digitos (ej. correo), devuelve None.
    - Reserva la fila en estado 'pendiente' y hace commit ANTES de llamar al proveedor HTTP.
    - Ante errores del proveedor registra 'fallido' y devuelve la fila sin propagar excepciones.
    """
    tel10 = cobros_dueno.normalizar_telefono(telefono)
    if tel10 is None:
        return None
    limpio = limpiar_gsm7(mensaje, 160)
    if not limpio:
        return None
    clave_norm = clave[:80]

    existente = db.scalar(select(SmsEnvio).where(SmsEnvio.clave_idempotencia == clave_norm))
    if existente is not None:
        return existente

    envio = SmsEnvio(
        clave_idempotencia=clave_norm,
        telefono=tel10,
        mensaje=limpio,
        proveedor=sms.proveedor,
        estado="pendiente",
    )
    db.add(envio)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return db.scalar(select(SmsEnvio).where(SmsEnvio.clave_idempotencia == clave_norm))

    envio_id = envio.id
    try:
        externo_id = sms.enviar(tel10, limpio)
    except ErrorSMS as exc:
        logger.warning("Fallo envio SMS (%s) a %s: %s", sms.proveedor, enmascarar_telefono(tel10), exc)
        fila = db.get(SmsEnvio, envio_id)
        if fila is not None:
            fila.estado = "fallido"
            fila.error = str(exc)[:240]
            db.commit()
        return fila
    except Exception as exc:
        logger.warning(
            "Error inesperado en SMS (%s) a %s: %s",
            sms.proveedor,
            enmascarar_telefono(tel10),
            type(exc).__name__,
        )
        fila = db.get(SmsEnvio, envio_id)
        if fila is not None:
            fila.estado = "fallido"
            fila.error = type(exc).__name__[:240]
            db.commit()
        return fila

    fila = db.get(SmsEnvio, envio_id)
    if fila is not None:
        fila.estado = "enviado"
        fila.externo_id = str(externo_id or "")[:80]
        fila.error = ""
        db.commit()
    return fila


def notificar_cita_confirmada(
    db: Session,
    settings: Settings,
    sms: SMSBase,
    cita: Cita,
) -> SmsEnvio | None:
    """Envia confirmacion de cita (<= 160 chars GSM-7) al cliente si dejo telefono."""
    sv_obj = db.get(Servicio, cita.servicio_id)
    neg = limpiar_gsm7(settings.negocio_nombre, 26)
    sv = limpiar_gsm7(sv_obj.nombre, 26) if sv_obj else "Servicio"
    pagado = cobros_dueno.pagado_cts(db, cita.id)
    if pagado <= 0:
        pagado = cita.precio_cts if cita.pago_total else cita.anticipo_cts
    saldo = max(cita.precio_cts - pagado, 0)
    parte_saldo = f" Saldo {_pesos(saldo)}." if saldo > 0 else ""
    msg = (
        f"{neg}: Cita confirmada {cita.inicio:%d/%m %H:%M} ({sv}). "
        f"Cod {cita.codigo}. Pagado {_pesos(pagado)}.{parte_saldo}"
    )
    return enviar_idempotente(db, sms, f"cita_confirmada:{cita.id}", cita.cliente_contacto, msg)


def notificar_cobro_link(
    db: Session,
    settings: Settings,
    sms: SMSBase,
    cobro: Cobro,
    telefono: str | None,
) -> SmsEnvio | None:
    """Envia aviso de cobro con enlace corto /p/{codigo} (<= 160 chars GSM-7)."""
    url = url_pago_publico(settings, cobro)
    monto = _pesos(cobro.monto_cts)
    sufijo = f" Paga: {url}" if url else " Paga por CoDi."
    base_fija = len(f": Cobro {monto} ().") + len(sufijo)
    presupuesto = max(160 - base_fija, 16)
    max_neg = min(28, max(10, presupuesto // 2))
    max_concepto = max(10, presupuesto - max_neg)

    neg = limpiar_gsm7(settings.negocio_nombre, max_neg)
    concepto = limpiar_gsm7(cobro.concepto or "Cobro", max_concepto)
    msg = f"{neg}: Cobro {monto} ({concepto}).{sufijo}"
    return enviar_idempotente(db, sms, f"cobro_link:{cobro.id}", telefono, msg)


def notificar_cobro_pagado(
    db: Session,
    settings: Settings,
    sms: SMSBase,
    cobro: Cobro,
    telefono: str | None,
) -> SmsEnvio | None:
    """Envia recibo de pago confirmado con folio #cobro.id (<= 160 chars GSM-7)."""
    neg = limpiar_gsm7(settings.negocio_nombre, 30)
    concepto = limpiar_gsm7(cobro.concepto or "Cobro", 40)
    msg = f"{neg}: Pago recibido {_pesos(cobro.monto_cts)} ({concepto}). Folio #{cobro.id}. Gracias."
    return enviar_idempotente(db, sms, f"cobro_pagado:{cobro.id}", telefono, msg)


def inicializar_estado(db: Session, *, al_final: bool = True) -> SmsEstado:
    """Obtiene o crea SmsEstado(id=1). Con al_final=True arranca en el ultimo Evento existente."""
    st = db.get(SmsEstado, 1)
    if st is not None:
        return st
    ultimo = int(db.scalar(select(func.coalesce(func.max(Evento.id), 0))) or 0) if al_final else 0
    st = SmsEstado(id=1, ultimo_evento_id=ultimo)
    db.add(st)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        st = db.get(SmsEstado, 1)
        assert st is not None
    return st


def _telefono_de_cobro(cobro: Cobro, cita: Cita | None) -> str | None:
    if cobro.telefono and cobros_dueno.normalizar_telefono(cobro.telefono):
        return cobro.telefono
    if cita is not None and cita.cliente_contacto and cobros_dueno.normalizar_telefono(cita.cliente_contacto):
        return cita.cliente_contacto
    return None


def despachar_eventos(factory: sessionmaker[Session], settings: Settings, sms: SMSBase) -> int:
    """Procesa eventos nuevos del sistema (> ultimo_evento_id) y envia SMS a clientes reales."""
    enviados = 0
    with factory() as db:
        negocio_svc.refrescar(db, settings)
        st = inicializar_estado(db, al_final=False)
        ultimo_id = st.ultimo_evento_id
        eventos = db.scalars(
            select(Evento).where(Evento.id > ultimo_id).order_by(Evento.id).limit(50)
        ).all()
        lote = [(ev.id, ev.tipo, ev.cita_id, ev.detalle or "") for ev in eventos]

        for ev_id, ev_tipo, ev_cita_id, ev_detalle in lote:
            cita = db.get(Cita, ev_cita_id) if ev_cita_id else None
            m = re.search(r"cobro=(\d+)", ev_detalle)
            cobro = db.get(Cobro, int(m.group(1))) if m else None
            if cita is None and cobro is not None and cobro.cita_id is not None:
                cita = db.get(Cita, cobro.cita_id)

            if cita is None or not cita.sintetica:
                prev_max_id = int(db.scalar(select(func.coalesce(func.max(SmsEnvio.id), 0))) or 0)
                res: SmsEnvio | None = None

                if ev_tipo == "ESTADO_CONFIRMADA" and cita is not None:
                    res = notificar_cita_confirmada(db, settings, sms, cita)
                elif ev_tipo in _EVENTOS_COBRO_CREADO and cobro is not None and cobro.canal == "qr":
                    tel = _telefono_de_cobro(cobro, cita)
                    if tel is not None:
                        res = notificar_cobro_link(db, settings, sms, cobro, tel)
                elif ev_tipo in _EVENTOS_COBRO_PAGADO and cobro is not None:
                    tel = _telefono_de_cobro(cobro, cita)
                    if tel is not None:
                        res = notificar_cobro_pagado(db, settings, sms, cobro, tel)

                if res is not None and res.estado == "enviado" and res.id > prev_max_id:
                    enviados += 1

            st_actual = db.get(SmsEstado, 1)
            if st_actual is not None:
                st_actual.ultimo_evento_id = ev_id
                db.commit()
    return enviados


def ultimos_envios(db: Session, limite: int = 20) -> list[dict]:
    """Devuelve los envios SMS mas recientes con telefono enmascarado y fecha ISO UTC."""
    filas = db.scalars(
        select(SmsEnvio).order_by(SmsEnvio.id.desc()).limit(max(1, limite))
    ).all()
    return [
        {
            "id": r.id,
            "telefono": enmascarar_telefono(r.telefono),
            "mensaje": r.mensaje,
            "estado": r.estado,
            "proveedor": r.proveedor,
            "externo_id": r.externo_id,
            "error": r.error,
            "creado_en": r.creado_en.replace(tzinfo=timezone.utc).isoformat(),
        }
        for r in filas
    ]
