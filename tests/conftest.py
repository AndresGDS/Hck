"""Fixtures. El cliente de pey FALSO existe solo aquí (pruebas automáticas), nunca en la aplicación."""
import base64
import json
import math
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from standardwebhooks import Webhook

from app.config import Settings
from app.db import Base, crear_engine, crear_session_factory
from app.main import crear_app
from app.pey import ClientePey, ErrorPey, PushCreado, QrCreado, TransaccionPey
from app.seed import sembrar_demo

SECRETO = "whsec_" + base64.b64encode(b"secreto-de-prueba-0123456789abcdef").decode()
ADMIN = "token-admin-prueba"


class PeyFalso(ClientePey):
    """Reutiliza la verificación REAL de firmas; solo reemplaza las llamadas de red."""

    def __init__(self) -> None:
        super().__init__("https://pey.invalid", "api-key-falsa", SECRETO)
        self.qrs: list[dict] = []
        self.pushes: list[dict] = []
        self.transacciones: dict[str, list[TransaccionPey]] = {}
        self.falla_crear = False
        self.falla_consulta = False
        self._n = 0

    def crear_qr(self, monto_cts, concepto, num_ref, expiracion_seg):
        if self.falla_crear:
            raise ErrorPey("HTTP 503 SERVICE_UNAVAILABLE", 503, "SERVICE_UNAVAILABLE", True)
        self._n += 1
        qr_id = f"IDC{self._n:08d}"
        self.qrs.append({"id": qr_id, "monto_cts": monto_cts, "num_ref": num_ref, "exp": expiracion_seg, "concepto": concepto})
        return QrCreado(id=qr_id, qr_string=json.dumps({"TYP": 1, "v": "01", "ic": 0, "IDC": qr_id}))

    def crear_push(self, monto_cts, telefono, concepto, num_ref, expiracion_seg):
        if self.falla_crear:
            raise ErrorPey("HTTP 503", 503, "SERVICE_UNAVAILABLE", True)
        self._n += 1
        tx = f"01TXPUSH{self._n:018d}"
        self.pushes.append({"tx": tx, "monto_cts": monto_cts, "telefono": telefono, "num_ref": num_ref})
        return PushCreado(transaction_id=tx, codi_id="1" * 20)

    def transacciones_de_qr(self, qr_id):
        if self.falla_consulta:
            raise ErrorPey("HTTP 500", 500, "INTERNAL_SERVER_ERROR", True)
        return list(self.transacciones.get(qr_id, []))

    def transaccion(self, transaction_id):
        if self.falla_consulta:
            raise ErrorPey("HTTP 500", 500, "INTERNAL_SERVER_ERROR", True)
        for lista in self.transacciones.values():
            for t in lista:
                if t.id == transaction_id:
                    return t
        return None


def firmar(cuerpo: dict, webhook_id: str | None = None, edad_seg: int = 0, secreto: str = SECRETO):
    raw = json.dumps(cuerpo).encode()
    wid = webhook_id or f"msg_{uuid.uuid4().hex}"
    ts = datetime.now(timezone.utc) - timedelta(seconds=edad_seg)
    firma = Webhook(secreto).sign(wid, ts, raw)
    headers = {
        "webhook-id": wid,
        "webhook-timestamp": str(math.floor(ts.timestamp())),
        "webhook-signature": firma,
        "content-type": "application/json",
    }
    return raw, headers


def evento_qr(qr_id: str, monto: float, tx: str | None = None) -> dict:
    return {
        "type": "codi.qr.payment_received",
        "amount": monto,
        "apiKeyId": "key1",
        "codiQrId": qr_id,
        "concept": "x",
        "datePaid": int(time.time()),
        "numRef": "0",
        "transactionId": tx or f"01TX{uuid.uuid4().hex[:22].upper()}",
        "metadata": {},
    }


def dia_habil(dias_minimos: int = 2) -> date:
    d = date.today() + timedelta(days=dias_minimos)
    while d.weekday() not in (0, 1, 2, 3, 4, 5):
        d += timedelta(days=1)
    return d


def horario(dia: date | None = None, hora: str = "12:00") -> str:
    dia = dia or dia_habil()
    return f"{dia.isoformat()}T{hora}"


@pytest.fixture()
def settings(tmp_path):
    # TEST_DATABASE_URL permite correr toda la suite contra PostgreSQL real.
    return Settings(
        _env_file=None,
        database_url=os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'prueba.db'}",
        pey_api_key="api-key-falsa",
        pey_webhook_secret=SECRETO,
        admin_token=ADMIN,
        tareas_activas=False,
        sembrar_demo=True,
    )


@pytest.fixture()
def factory(settings):
    engine = crear_engine(settings.database_url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    f = crear_session_factory(engine)
    with f() as db:
        sembrar_demo(db)
    yield f
    engine.dispose()


@pytest.fixture()
def pey():
    return PeyFalso()


@pytest.fixture()
def client(settings, factory, pey):
    app = crear_app(settings=settings, pey=pey, session_factory=factory)
    with TestClient(app) as c:
        yield c


def reservar_api(client, *, servicio_id=1, inicio=None, nombre="Cliente Prueba", contacto="prueba@ejemplo.mx", **extra):
    return client.post(
        "/api/citas",
        json={"servicio_id": servicio_id, "inicio": inicio or horario(), "nombre": nombre, "contacto": contacto, **extra},
    )


# ------------------------------------------------------------------ Telegram simulado (solo pruebas)
from app.telegram.cliente import TelegramBase  # noqa: E402


class TelegramFalso(TelegramBase):
    def __init__(self) -> None:
        self.mensajes: list[dict] = []
        self.fotos: list[dict] = []
        self.sin_botones: list[int] = []
        self.callbacks: list[str] = []
        self.webhook: tuple | None = None
        self.falla = False
        self._n = 0

    def usuario(self):
        return "aparta_prueba_bot"

    def enviar(self, chat_id, texto, botones=None):
        if self.falla:
            from app.telegram.cliente import ErrorTelegram
            raise ErrorTelegram("sin red")
        self._n += 1
        self.mensajes.append({"chat": str(chat_id), "texto": texto, "botones": botones, "id": self._n})
        return self._n

    def enviar_foto(self, chat_id, png, pie=""):
        self._n += 1
        self.fotos.append({"chat": str(chat_id), "png": png, "pie": pie})
        return self._n

    def quitar_botones(self, chat_id, message_id):
        self.sin_botones.append(message_id)

    def responder_callback(self, callback_id, texto=""):
        self.callbacks.append(callback_id)

    def actualizaciones(self, offset, espera_seg=20):
        return []

    def configurar_webhook(self, url, secreto):
        self.webhook = (url, secreto)

    @property
    def ultimo(self) -> str:
        return self.mensajes[-1]["texto"] if self.mensajes else ""


@pytest.fixture()
def tg():
    return TelegramFalso()


@pytest.fixture()
def app_tg(settings, factory, pey, tg):
    settings.asistente_nombre = "Aparta"
    return crear_app(settings=settings, pey=pey, session_factory=factory, telegram=tg)


@pytest.fixture()
def cl(app_tg):
    with TestClient(app_tg) as c:
        yield c
