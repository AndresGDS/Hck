"""Cliente mínimo de la API de bots de Telegram (https://core.telegram.org/bots/api)."""
import logging
from abc import ABC, abstractmethod
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)
Botones = list[list[tuple[str, str]]]  # filas de (texto, callback_data)


class ErrorTelegram(RuntimeError):
    pass


class TelegramBase(ABC):
    @abstractmethod
    def usuario(self) -> str: ...

    @abstractmethod
    def enviar(self, chat_id: str, texto: str, botones: Optional[Botones] = None) -> int: ...

    @abstractmethod
    def enviar_foto(self, chat_id: str, png: bytes, pie: str = "") -> int: ...

    @abstractmethod
    def quitar_botones(self, chat_id: str, message_id: int) -> None: ...

    @abstractmethod
    def responder_callback(self, callback_id: str, texto: str = "") -> None: ...

    @abstractmethod
    def actualizaciones(self, offset: int, espera_seg: int = 20) -> list[dict]: ...

    @abstractmethod
    def configurar_webhook(self, url: str, secreto: str) -> None: ...


class TelegramCliente(TelegramBase):
    def __init__(self, token: str, timeout: float = 15.0) -> None:
        if not token:
            raise ErrorTelegram("TELEGRAM_BOT_TOKEN no está configurado.")
        self._base = f"https://api.telegram.org/bot{token}"
        self._http = httpx.Client(timeout=timeout)
        self._usuario: Optional[str] = None

    def _llamar(self, metodo: str, *, json: Optional[dict] = None, files: Optional[dict] = None, data: Optional[dict] = None, timeout: Optional[float] = None) -> Any:
        try:
            r = self._http.post(f"{self._base}/{metodo}", json=json, files=files, data=data, timeout=timeout)
            cuerpo = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ErrorTelegram(f"No se pudo llamar a Telegram ({metodo}): {type(exc).__name__}") from None  # sin URL: lleva el token
        if not cuerpo.get("ok"):
            raise ErrorTelegram(f"Telegram rechazó {metodo}: {cuerpo.get('description', r.status_code)}")
        return cuerpo["result"]

    @staticmethod
    def _teclado(botones: Optional[Botones]) -> Optional[dict]:
        if not botones:
            return None
        return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in fila] for fila in botones]}

    def usuario(self) -> str:
        if self._usuario is None:
            self._usuario = self._llamar("getMe").get("username", "")
        return self._usuario

    def enviar(self, chat_id, texto, botones=None) -> int:
        cuerpo = {"chat_id": chat_id, "text": texto[:4000]}
        if botones:
            cuerpo["reply_markup"] = self._teclado(botones)
        return int(self._llamar("sendMessage", json=cuerpo)["message_id"])

    def enviar_foto(self, chat_id, png, pie="") -> int:
        return int(self._llamar("sendPhoto", data={"chat_id": chat_id, "caption": pie[:1000]}, files={"photo": ("qr.png", png, "image/png")})["message_id"])

    def quitar_botones(self, chat_id, message_id) -> None:
        try:
            self._llamar("editMessageReplyMarkup", json={"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}})
        except ErrorTelegram:
            logger.debug("No se pudieron quitar los botones del mensaje %s", message_id)

    def responder_callback(self, callback_id, texto="") -> None:
        try:
            self._llamar("answerCallbackQuery", json={"callback_query_id": callback_id, "text": texto[:190]})
        except ErrorTelegram:
            pass

    def actualizaciones(self, offset, espera_seg=20) -> list[dict]:
        return self._llamar(
            "getUpdates", json={"offset": offset, "timeout": espera_seg, "allowed_updates": ["message", "callback_query"]}, timeout=espera_seg + 10
        )

    def configurar_webhook(self, url, secreto) -> None:
        if url:
            self._llamar("setWebhook", json={"url": url, "secret_token": secreto, "allowed_updates": ["message", "callback_query"], "drop_pending_updates": False})
        else:
            self._llamar("deleteWebhook", json={"drop_pending_updates": False})
