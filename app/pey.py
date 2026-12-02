"""Cliente del API de pey (producción). Endpoints y campos tomados de https://docs.pey.mx/openapi.json.

- POST /codi/qr                       -> 201 {id (IDC), qrString, qrImage|null}
- POST /codi/pn                       -> 200 {transactionId, codiId}
- GET  /transaction/codi/qr/{idc}     -> 200 {items: [{id, status PENDING|PAID, amount, datePaid?}], nextToken}
- GET  /transaction/{id}              -> 200 {id, status PENDING|PAID, amount, datePaid?}
- Webhooks firmados con Standard Webhooks (webhook-id / webhook-timestamp / webhook-signature).
"""
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

import httpx
from standardwebhooks import Webhook
from standardwebhooks.webhooks import WebhookVerificationError

logger = logging.getLogger(__name__)


class ErrorPey(RuntimeError):
    def __init__(self, mensaje: str, status: int | None = None, tipo: str = "", reintentable: bool = False):
        super().__init__(mensaje)
        self.status = status
        self.tipo = tipo
        self.reintentable = reintentable


class ErrorFirma(PermissionError):
    pass


class ErrorPayload(ValueError):
    pass


@dataclass
class QrCreado:
    id: str
    qr_string: str


@dataclass
class PushCreado:
    transaction_id: str
    codi_id: str


@dataclass
class TransaccionPey:
    id: str
    status: str  # PENDING | PAID
    amount_cts: int
    date_paid: int = 0

    @property
    def pagada(self) -> bool:
        return self.status == "PAID"


@dataclass
class WebhookPago:
    webhook_id: str
    tipo: str  # codi.qr.payment_received | codi.pn.payment_received
    transaction_id: str
    amount_cts: int
    date_paid: int
    codi_qr_id: str = ""
    num_ref: str = ""


def a_centavos(valor: Any) -> int:
    """Convierte un monto numérico del API (MXN) a centavos, sin errores de flotante."""
    return int(round(float(valor) * 100))


class ClientePeyBase(ABC):
    @abstractmethod
    def crear_qr(self, monto_cts: int, concepto: str, num_ref: str, expiracion_seg: int) -> QrCreado: ...

    @abstractmethod
    def crear_push(
        self, monto_cts: int, telefono: str, concepto: str, num_ref: str, expiracion_seg: int
    ) -> PushCreado: ...

    @abstractmethod
    def transacciones_de_qr(self, qr_id: str) -> list[TransaccionPey]: ...

    @abstractmethod
    def transaccion(self, transaction_id: str) -> Optional[TransaccionPey]: ...

    @abstractmethod
    def verificar_webhook(self, raw_body: bytes, headers: dict[str, str]) -> WebhookPago: ...


class ClientePey(ClientePeyBase):
    def __init__(
        self,
        base_url: str,
        api_key: str,
        webhook_secret: str,
        bank_account_id: str = "",
        timeout: float = 15.0,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._api_key = api_key
        self._bank_account_id = bank_account_id
        self._webhook = Webhook(webhook_secret) if webhook_secret else None
        self._http = httpx.Client(timeout=timeout)

    # ------------------------------------------------------------------ HTTP
    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            raise ErrorPey("PEY_API_KEY no está configurada en el entorno.")
        return {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}

    @staticmethod
    def _error_de(resp: httpx.Response) -> ErrorPey:
        tipo, msg = "", resp.text[:300]
        try:
            err = resp.json().get("error", {})
            tipo, msg = err.get("type", ""), err.get("message", msg)
        except Exception:
            pass
        reintentable = resp.status_code == 429 or resp.status_code >= 500
        return ErrorPey(f"HTTP {resp.status_code} {tipo}: {msg}", resp.status_code, tipo, reintentable)

    def _post(self, ruta: str, cuerpo: dict) -> dict:
        """Las creaciones NO se reintentan solas: un reintento tras un timeout podría duplicar un cobro."""
        try:
            resp = self._http.post(f"{self._base}{ruta}", json=cuerpo, headers=self._headers())
        except httpx.HTTPError as exc:
            raise ErrorPey(f"Error de red: {type(exc).__name__}: {exc}", reintentable=False) from exc
        if resp.status_code >= 400:
            raise self._error_de(resp)
        return resp.json()

    def _get(self, ruta: str, params: dict | None = None, intentos: int = 3) -> httpx.Response:
        """Las lecturas sí se reintentan con espera exponencial (429 / 5xx / red)."""
        ultimo: Exception | None = None
        for i in range(intentos):
            try:
                resp = self._http.get(f"{self._base}{ruta}", params=params, headers=self._headers())
                if resp.status_code == 429 or resp.status_code >= 500:
                    ultimo = self._error_de(resp)
                else:
                    return resp
            except httpx.HTTPError as exc:
                ultimo = ErrorPey(f"Error de red: {type(exc).__name__}: {exc}", reintentable=True)
            time.sleep(0.5 * (2 ** i))
        assert ultimo is not None
        raise ultimo if isinstance(ultimo, ErrorPey) else ErrorPey(str(ultimo), reintentable=True)

    # ------------------------------------------------------------- Creación
    def crear_qr(self, monto_cts: int, concepto: str, num_ref: str, expiracion_seg: int) -> QrCreado:
        cuerpo: dict[str, Any] = {
            "amount": monto_cts / 100,
            "concept": concepto[:40],  # máximo 40 caracteres (openapi)
            "expiration": expiracion_seg,  # mínimo 360 s (openapi)
            "numRef": num_ref,  # ^[0-9]{1,7}$ (openapi)
        }
        if self._bank_account_id:
            cuerpo["bankAccountId"] = self._bank_account_id
        data = self._post("/codi/qr", cuerpo)
        if not data.get("id") or not data.get("qrString"):
            raise ErrorPey(f"Respuesta inesperada al crear QR: claves={list(data.keys())}")
        logger.info("QR creado", extra={"num_ref": num_ref})
        return QrCreado(id=str(data["id"]), qr_string=str(data["qrString"]))

    def crear_push(
        self, monto_cts: int, telefono: str, concepto: str, num_ref: str, expiracion_seg: int
    ) -> PushCreado:
        cuerpo: dict[str, Any] = {
            "amount": monto_cts / 100,
            "phoneNumber": telefono,  # ^[0-9]{10}$ (openapi). No se persiste en nuestra base.
            "concept": concepto,
            "expiration": expiracion_seg,
            "numRef": num_ref,
        }
        if self._bank_account_id:
            cuerpo["bankAccountId"] = self._bank_account_id
        data = self._post("/codi/pn", cuerpo)
        if not data.get("transactionId"):
            raise ErrorPey(f"Respuesta inesperada al crear push: claves={list(data.keys())}")
        return PushCreado(transaction_id=str(data["transactionId"]), codi_id=str(data.get("codiId", "")))

    # ------------------------------------------------------------- Consulta
    @staticmethod
    def _tx(d: dict) -> TransaccionPey:
        return TransaccionPey(
            id=str(d["id"]),
            status=str(d.get("status", "")),
            amount_cts=a_centavos(d.get("amount", 0)),
            date_paid=int(d.get("datePaid") or 0),
        )

    def transacciones_de_qr(self, qr_id: str) -> list[TransaccionPey]:
        resp = self._get(f"/transaction/codi/qr/{qr_id}")
        if resp.status_code == 404:
            return []
        if resp.status_code >= 400:
            raise self._error_de(resp)
        return [self._tx(i) for i in resp.json().get("items", [])]

    def transaccion(self, transaction_id: str) -> Optional[TransaccionPey]:
        resp = self._get(f"/transaction/{transaction_id}")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise self._error_de(resp)
        return self._tx(resp.json())

    # -------------------------------------------------------------- Webhook
    def verificar_webhook(self, raw_body: bytes, headers: dict[str, str]) -> WebhookPago:
        if self._webhook is None:
            raise ErrorFirma("PEY_WEBHOOK_SECRET no está configurado.")
        try:
            data = self._webhook.verify(raw_body, headers)
        except WebhookVerificationError as exc:
            raise ErrorFirma(str(exc)) from exc
        norm = {k.lower(): v for k, v in headers.items()}
        webhook_id = norm.get("webhook-id", "")
        tipo = str(data.get("type", ""))
        if tipo not in ("codi.qr.payment_received", "codi.pn.payment_received"):
            raise ErrorPayload(f"Tipo de evento no soportado: {tipo!r}")
        if data.get("amount") is None or not data.get("transactionId"):
            raise ErrorPayload("Webhook sin amount o transactionId.")
        return WebhookPago(
            webhook_id=webhook_id,
            tipo=tipo,
            transaction_id=str(data["transactionId"]),
            amount_cts=a_centavos(data["amount"]),
            date_paid=int(data.get("datePaid") or 0),
            codi_qr_id=str(data.get("codiQrId", "")),
            num_ref=str(data.get("numRef", "")),
        )
