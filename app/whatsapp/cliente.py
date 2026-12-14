"""Clientes HTTP para WhatsApp Business Cloud API (Meta) y Kapso.

Credenciales únicamente por variables de entorno; nunca se registran ni se exponen en excepciones.
"""
import hashlib
import hmac
import logging
import re
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

BotonesWA = list[tuple[str, str]]  # [(titulo <= 20 chars, callback_id)], máx 3 botones
MAX_MEDIA_BYTES = 5 * 1024 * 1024  # 5 MB
_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class ErrorWhatsApp(RuntimeError):
    pass


class ErrorFirmaWhatsApp(PermissionError):
    pass


def _obtener_header(headers: dict[str, str], nombre: str) -> str:
    objetivo = nombre.lower()
    for k, v in headers.items():
        if k.lower() == objetivo:
            return (v or "").strip()
    return ""


def _limpiar_parametro_plantilla(valor: str) -> str:
    """Meta rechaza saltos de línea, tabuladores o >4 espacios consecutivos en parámetros de plantilla."""
    return " ".join(str(valor).split())[:1024]


class WhatsAppBase(ABC):
    proveedor: str = ""

    @abstractmethod
    def enviar_texto(self, to_wa_id: str, texto: str) -> str: ...

    @abstractmethod
    def enviar_botones(self, to_wa_id: str, texto: str, botones: BotonesWA) -> str: ...

    @abstractmethod
    def enviar_imagen(self, to_wa_id: str, png: bytes, pie: str = "") -> str: ...

    @abstractmethod
    def enviar_plantilla(self, to_wa_id: str, nombre: str, parametros: list[str], idioma: str = "es_MX") -> str: ...

    @abstractmethod
    def descargar_media(self, media_id: str) -> tuple[bytes, str]: ...

    @abstractmethod
    def verificar_firma(self, raw_body: bytes, headers: dict[str, str]) -> None: ...


class _GraphWhatsAppBase(WhatsAppBase):
    """Lógica común para APIs compatibles con Meta Graph WhatsApp Cloud API."""

    def __init__(
        self,
        token: str,
        phone_number_id: str,
        graph_base: str,
        timeout: float = 15.0,
        transporte: httpx.BaseTransport | None = None,
    ) -> None:
        if not token:
            raise ErrorWhatsApp("WHATSAPP_TOKEN no está configurado.")
        if not phone_number_id:
            raise ErrorWhatsApp("WHATSAPP_PHONE_NUMBER_ID no está configurado.")
        self._token = token
        self._phone_number_id = phone_number_id
        self._graph_base = graph_base.rstrip("/")
        self._base = f"{self._graph_base}/{phone_number_id}"
        self._http = httpx.Client(timeout=timeout, transport=transporte)

    @abstractmethod
    def _auth_headers(self) -> dict[str, str]: ...

    def _sanitizar_error(self, texto: str) -> str:
        if self._token and self._token in texto:
            return texto.replace(self._token, "[REDACTED]")
        return texto

    def _extraer_error(self, r: httpx.Response) -> str:
        try:
            body = r.json()
            err = body.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("error_user_msg") or str(r.status_code)
                return self._sanitizar_error(str(msg)[:200])
            if isinstance(err, str):
                return self._sanitizar_error(err[:200])
        except ValueError:
            pass
        return f"HTTP {r.status_code}"

    def _post(self, ruta: str, *, json: dict[str, Any] | None = None, data: dict[str, Any] | None = None, files: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self._base}/{ruta.lstrip('/')}"
        try:
            r = self._http.post(url, headers=self._auth_headers(), json=json, data=data, files=files)
        except httpx.HTTPError as exc:
            raise ErrorWhatsApp(f"No se pudo conectar con WhatsApp ({self.proveedor}): {type(exc).__name__}") from None
        if r.status_code >= 400:
            raise ErrorWhatsApp(f"WhatsApp ({self.proveedor}) rechazó {ruta}: {self._extraer_error(r)}")
        try:
            return r.json()
        except ValueError:
            raise ErrorWhatsApp(f"Respuesta inválida de WhatsApp ({self.proveedor}) en {ruta}.") from None

    @staticmethod
    def _extraer_message_id(data: dict[str, Any]) -> str:
        msgs = data.get("messages")
        if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
            return str(msgs[0].get("id") or "")
        return str(data.get("id") or "")

    def enviar_texto(self, to_wa_id: str, texto: str) -> str:
        cuerpo = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_wa_id,
            "type": "text",
            "text": {"preview_url": False, "body": texto[:4096]},
        }
        return self._extraer_message_id(self._post("messages", json=cuerpo))

    def enviar_botones(self, to_wa_id: str, texto: str, botones: BotonesWA) -> str:
        if not botones:
            return self.enviar_texto(to_wa_id, texto)
        lista = [
            {"type": "reply", "reply": {"id": str(cid)[:256], "title": str(titulo)[:20]}}
            for titulo, cid in botones[:3]
        ]
        cuerpo = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_wa_id,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": texto[:1024]},
                "action": {"buttons": lista},
            },
        }
        return self._extraer_message_id(self._post("messages", json=cuerpo))

    def enviar_imagen(self, to_wa_id: str, png: bytes, pie: str = "") -> str:
        subida = self._post(
            "media",
            data={"messaging_product": "whatsapp", "type": "image/png"},
            files={"file": ("qr.png", png, "image/png")},
        )
        media_id = str(subida.get("id") or "")
        if not media_id:
            raise ErrorWhatsApp(f"WhatsApp ({self.proveedor}) no devolvió id de imagen.")
        imagen: dict[str, Any] = {"id": media_id}
        if pie:
            imagen["caption"] = pie[:1024]
        cuerpo = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_wa_id,
            "type": "image",
            "image": imagen,
        }
        return self._extraer_message_id(self._post("messages", json=cuerpo))

    def enviar_plantilla(self, to_wa_id: str, nombre: str, parametros: list[str], idioma: str = "es_MX") -> str:
        plantilla: dict[str, Any] = {
            "name": nombre,
            "language": {"code": idioma},
        }
        if parametros:
            plantilla["components"] = [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": _limpiar_parametro_plantilla(p)} for p in parametros],
                }
            ]
        cuerpo = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_wa_id,
            "type": "template",
            "template": plantilla,
        }
        return self._extraer_message_id(self._post("messages", json=cuerpo))

    def descargar_media(self, media_id: str) -> tuple[bytes, str]:
        if not media_id or not _MEDIA_ID_RE.match(media_id):
            raise ErrorWhatsApp("Identificador de media inválido.")
        url_meta = f"{self._graph_base}/{media_id}"
        try:
            r_meta = self._http.get(
                url_meta,
                params={"phone_number_id": self._phone_number_id},
                headers=self._auth_headers(),
            )
        except httpx.HTTPError as exc:
            raise ErrorWhatsApp(f"No se pudo consultar media en WhatsApp: {type(exc).__name__}") from None
        if r_meta.status_code >= 400:
            raise ErrorWhatsApp(f"WhatsApp rechazó consulta de media: {self._extraer_error(r_meta)}")
        try:
            meta = r_meta.json()
        except ValueError:
            raise ErrorWhatsApp("Metadatos de media inválidos.") from None

        url_descarga = str(meta.get("download_url") or meta.get("url") or "").strip()
        parsed = urlparse(url_descarga)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ErrorWhatsApp("URL de descarga de media inválida (se requiere HTTPS).")
        mime = str(meta.get("mime_type") or "audio/ogg").split(";")[0].strip() or "audio/ogg"

        buf = bytearray()
        try:
            with self._http.stream("GET", url_descarga, headers=self._auth_headers()) as r_bin:
                if r_bin.status_code >= 400:
                    raise ErrorWhatsApp(f"No se pudo descargar media: HTTP {r_bin.status_code}")
                cl = r_bin.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > MAX_MEDIA_BYTES:
                    raise ErrorWhatsApp("El archivo de audio excede el límite máximo de 5 MB.")
                if not meta.get("mime_type") and r_bin.headers.get("content-type"):
                    mime = r_bin.headers["content-type"].split(";")[0].strip() or mime
                for chunk in r_bin.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_MEDIA_BYTES:
                        raise ErrorWhatsApp("El archivo de audio excede el límite máximo de 5 MB.")
        except ErrorWhatsApp:
            raise
        except httpx.HTTPError as exc:
            raise ErrorWhatsApp(f"Error de red descargando media de WhatsApp: {type(exc).__name__}") from None

        if not buf:
            raise ErrorWhatsApp("El archivo de media descargado está vacío.")
        return bytes(buf), mime


class MetaWhatsAppCliente(_GraphWhatsAppBase):
    """Cliente directo contra Meta WhatsApp Cloud API (https://graph.facebook.com)."""

    proveedor = "meta"

    def __init__(
        self,
        token: str,
        phone_number_id: str,
        app_secret: str = "",
        api_version: str = "v21.0",
        timeout: float = 15.0,
        transporte: httpx.BaseTransport | None = None,
    ) -> None:
        self._app_secret = app_secret
        self._api_version = api_version
        super().__init__(
            token=token,
            phone_number_id=phone_number_id,
            graph_base=f"https://graph.facebook.com/{api_version}",
            timeout=timeout,
            transporte=transporte,
        )

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def verificar_firma(self, raw_body: bytes, headers: dict[str, str]) -> None:
        if not self._app_secret:
            raise ErrorFirmaWhatsApp("WHATSAPP_APP_SECRET no configurado.")
        firma = _obtener_header(headers, "X-Hub-Signature-256")
        if not firma.lower().startswith("sha256="):
            raise ErrorFirmaWhatsApp("Falta la firma X-Hub-Signature-256.")
        recibida = firma[len("sha256="):].strip().lower()
        esperada = hmac.new(self._app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if not recibida or not hmac.compare_digest(recibida, esperada):
            raise ErrorFirmaWhatsApp("Firma X-Hub-Signature-256 inválida.")


class KapsoWhatsAppCliente(_GraphWhatsAppBase):
    """Cliente contra Kapso (proxy compatible con Meta WhatsApp Cloud API)."""

    proveedor = "kapso"

    def __init__(
        self,
        token: str,
        phone_number_id: str,
        webhook_secret: str = "",
        kapso_url: str = "https://api.kapso.ai",
        api_version: str = "v21.0",
        timeout: float = 15.0,
        transporte: httpx.BaseTransport | None = None,
    ) -> None:
        self._webhook_secret = webhook_secret
        self._api_version = api_version
        super().__init__(
            token=token,
            phone_number_id=phone_number_id,
            graph_base=f"{kapso_url.rstrip('/')}/meta/whatsapp/{api_version}",
            timeout=timeout,
            transporte=transporte,
        )

    def _auth_headers(self) -> dict[str, str]:
        return {"X-API-Key": self._token}

    def verificar_firma(self, raw_body: bytes, headers: dict[str, str]) -> None:
        if not self._webhook_secret:
            raise ErrorFirmaWhatsApp("WHATSAPP_WEBHOOK_SECRET no configurado.")
        firma = _obtener_header(headers, "X-Webhook-Signature") or _obtener_header(headers, "X-Hub-Signature-256")
        if not firma:
            raise ErrorFirmaWhatsApp("Falta la firma del webhook de Kapso.")
        recibida = firma[len("sha256="):] if firma.lower().startswith("sha256=") else firma
        recibida = recibida.strip().lower()
        esperada = hmac.new(self._webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if not recibida or not hmac.compare_digest(recibida, esperada):
            raise ErrorFirmaWhatsApp("Firma del webhook de Kapso inválida.")


def crear_whatsapp(settings: Settings) -> WhatsAppBase | None:
    """Fábrica de cliente WhatsApp según WHATSAPP_PROVEEDOR (ninguno | meta | kapso)."""
    prov = (settings.whatsapp_proveedor or "ninguno").strip().lower()
    if prov == "ninguno":
        return None
    if not settings.whatsapp_token or not settings.whatsapp_phone_number_id:
        logger.warning("WHATSAPP_PROVEEDOR=%s pero faltan WHATSAPP_TOKEN o WHATSAPP_PHONE_NUMBER_ID.", prov)
        return None
    if prov == "meta":
        return MetaWhatsAppCliente(
            token=settings.whatsapp_token,
            phone_number_id=settings.whatsapp_phone_number_id,
            app_secret=settings.whatsapp_app_secret,
            api_version=settings.whatsapp_api_version,
            timeout=settings.whatsapp_http_timeout,
        )
    if prov == "kapso":
        return KapsoWhatsAppCliente(
            token=settings.whatsapp_token,
            phone_number_id=settings.whatsapp_phone_number_id,
            webhook_secret=settings.whatsapp_webhook_secret,
            kapso_url=settings.whatsapp_kapso_url,
            api_version=settings.whatsapp_api_version,
            timeout=settings.whatsapp_http_timeout,
        )
    return None
