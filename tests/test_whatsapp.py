"""Pruebas del cliente (Meta y Kapso) y del asistente de WhatsApp del dueño."""
import hashlib
import hmac
import itertools
import json
import struct
import zlib
from datetime import time, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import crear_app

from app.ia.llm import ErrorLLM, LLMBase
from app.models import (
    Cita,
    Cobro,
    Evento,
    Promocion,
    WhatsAppCodigo,
    WhatsAppDueno,
    WhatsAppEstado,
    WhatsAppPropuesta,
    ahora_utc,
)
from app.servicios import agenda
from app.whatsapp.bot import (
    BotWhatsApp,
    _qr_png_rgb,
    asegurar_dueno_preconfigurado,
    desvincular,
    dueno_vinculado,
    extraer_mensajes_webhook,
    generar_codigo,
    ventana_24h_activa,
)
from app.whatsapp.cliente import (
    BotonesWA,
    ErrorFirmaWhatsApp,
    ErrorWhatsApp,
    KapsoWhatsAppCliente,
    MetaWhatsAppCliente,
    WhatsAppBase,
    crear_whatsapp,
)
from tests.conftest import dia_habil, evento_qr, firmar, horario, reservar_api

DUENO_TEL = "5512345678"
DUENO_WA = f"521{DUENO_TEL}"
OTRO_WA = "5215599998888"
_ids = itertools.count(1)


class WhatsAppFalso(WhatsAppBase):
    proveedor = "meta"

    def __init__(self) -> None:
        self.mensajes: list[dict] = []
        self.imagenes: list[dict] = []
        self.plantillas: list[dict] = []
        self.audios: dict[str, tuple[bytes, str]] = {}
        self.falla = False
        self.falla_media = False
        self._n = 0

    def enviar_texto(self, to_wa_id: str, texto: str) -> str:
        if self.falla:
            raise ErrorWhatsApp("sin red")
        self._n += 1
        self.mensajes.append({"to": to_wa_id, "texto": texto, "botones": None, "id": f"wamid.out.{self._n}"})
        return f"wamid.out.{self._n}"

    def enviar_botones(self, to_wa_id: str, texto: str, botones: BotonesWA) -> str:
        if self.falla:
            raise ErrorWhatsApp("sin red")
        self._n += 1
        self.mensajes.append({"to": to_wa_id, "texto": texto, "botones": list(botones), "id": f"wamid.out.{self._n}"})
        return f"wamid.out.{self._n}"

    def enviar_imagen(self, to_wa_id: str, png: bytes, pie: str = "") -> str:
        if self.falla:
            raise ErrorWhatsApp("sin red")
        self._n += 1
        self.imagenes.append({"to": to_wa_id, "png": png, "pie": pie, "id": f"wamid.img.{self._n}"})
        return f"wamid.img.{self._n}"

    def enviar_plantilla(self, to_wa_id: str, nombre: str, parametros: list[str], idioma: str = "es_MX") -> str:
        if self.falla:
            raise ErrorWhatsApp("sin red")
        self._n += 1
        self.plantillas.append({"to": to_wa_id, "nombre": nombre, "parametros": list(parametros), "idioma": idioma})
        return f"wamid.tpl.{self._n}"

    def descargar_media(self, media_id: str) -> tuple[bytes, str]:
        if self.falla_media:
            raise ErrorWhatsApp("no se pudo descargar audio")
        if media_id not in self.audios:
            raise ErrorWhatsApp("media no encontrada")
        return self.audios[media_id]

    def verificar_firma(self, raw_body: bytes, headers: dict[str, str]) -> None:
        return None

    @property
    def ultimo(self) -> str:
        return self.mensajes[-1]["texto"] if self.mensajes else ""


class LLMVozFalso(LLMBase):
    def __init__(self, transcripcion: str = "cobra 45 al 5567485873", falla_audio: bool = False) -> None:
        self.transcripcion = transcripcion
        self.falla_audio = falla_audio
        self.audios_recibidos: list[tuple[bytes, str]] = []

    def generar(self, sistema: str, prompt: str, temperatura: float = 0.3) -> str:
        return "ok"

    def transcribir_audio(self, audio: bytes, mime_type: str = "audio/ogg") -> str:
        self.audios_recibidos.append((audio, mime_type))
        if self.falla_audio:
            raise ErrorLLM("error transcribiendo")
        return self.transcripcion

    def conversar(self, sistema: str, contenidos: list[dict], herramientas: list[dict], temperatura: float = 0.2) -> dict:
        if "functionResponse" in contenidos[-1]["parts"][0]:
            return {"role": "model", "parts": [{"text": "Listo, aquí está el resumen."}]}
        return {"role": "model", "parts": [{"functionCall": {"name": "resumen_periodo", "args": {}}}]}


def _meta_webhook(msg: dict) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "1", "changes": [{"field": "messages", "value": {"messages": [msg]}}]}],
    }


def _wh_texto(remitente: str, cuerpo: str, mid: str | None = None) -> dict:
    return _meta_webhook({"id": mid or f"wamid.{next(_ids)}", "from": remitente, "type": "text", "text": {"body": cuerpo}})


def _wh_boton(remitente: str, boton_id: str, titulo: str = "Confirmar", mid: str | None = None) -> dict:
    return _meta_webhook(
        {
            "id": mid or f"wamid.{next(_ids)}",
            "from": remitente,
            "type": "interactive",
            "interactive": {"type": "button_reply", "button_reply": {"id": boton_id, "title": titulo}},
        }
    )


def _wh_audio(remitente: str, media_id: str, mime: str = "audio/ogg; codecs=opus", mid: str | None = None) -> dict:
    return _meta_webhook(
        {"id": mid or f"wamid.{next(_ids)}", "from": remitente, "type": "audio", "audio": {"id": media_id, "mime_type": mime}}
    )


@pytest.fixture()
def wa():
    return WhatsAppFalso()


@pytest.fixture()
def bot_wa(settings, pey, wa, factory):
    settings.asistente_nombre = "Aparta"
    settings.public_base_url = "https://aparta.mx"
    return BotWhatsApp(settings, pey, wa, factory)


def _vincular(bot_wa: BotWhatsApp, factory, wa_id: str = DUENO_WA) -> str:
    with factory() as db:
        codigo, _ = generar_codigo(db)
    bot_wa.manejar_webhook(_wh_texto(wa_id, f"/vincular {codigo}"))
    return codigo


def _cita_confirmada(client, pey, nombre="María López", contacto="5512345678", hora="12:00"):
    c = reservar_api(client, nombre=nombre, contacto=contacto, inicio=horario(hora=hora)).json()
    raw, h = firmar(evento_qr(pey.qrs[-1]["id"], float(c["cobrado_ahora"])))
    client.post("/webhooks/pey", content=raw, headers=h)
    return c


def _cerca(settings, factory):
    with factory() as db:
        for c in db.scalars(select(Cita)):
            c.inicio = agenda.ahora_local(settings).replace(hour=15, minute=0, second=0, microsecond=0)
            c.fin = c.inicio + timedelta(minutes=30)
        db.commit()


# ================================================================== 1. Firmas HMAC (Meta y Kapso)
def test_meta_verificar_firma_valida_e_invalidas():
    secreto = "meta-app-secret-123"
    cl = MetaWhatsAppCliente(token="tok-secret", phone_number_id="1001", app_secret=secreto)
    body = b'{"object":"whatsapp_business_account"}'
    sig = "sha256=" + hmac.new(secreto.encode(), body, hashlib.sha256).hexdigest()

    cl.verificar_firma(body, {"X-Hub-Signature-256": sig})
    cl.verificar_firma(body, {"x-hub-signature-256": sig.upper()})

    with pytest.raises(ErrorFirmaWhatsApp):
        cl.verificar_firma(body + b" ", {"X-Hub-Signature-256": sig})
    with pytest.raises(ErrorFirmaWhatsApp):
        cl.verificar_firma(body, {})
    with pytest.raises(ErrorFirmaWhatsApp):
        cl.verificar_firma(body, {"X-Hub-Signature-256": "sha256=0000"})

    cl_sin_secreto = MetaWhatsAppCliente(token="tok-secret", phone_number_id="1001", app_secret="")
    with pytest.raises(ErrorFirmaWhatsApp):
        cl_sin_secreto.verificar_firma(body, {"X-Hub-Signature-256": sig})


def test_kapso_verificar_firma_raw_y_prefijo():
    secreto = "kapso-wh-secret-456"
    cl = KapsoWhatsAppCliente(token="kapso-key", phone_number_id="2002", webhook_secret=secreto)
    body = b'{"event":"whatsapp.message.received"}'
    digest = hmac.new(secreto.encode(), body, hashlib.sha256).hexdigest()

    cl.verificar_firma(body, {"X-Webhook-Signature": digest})
    cl.verificar_firma(body, {"x-webhook-signature": f"sha256={digest}"})
    cl.verificar_firma(body, {"X-Hub-Signature-256": f"sha256={digest}"})

    with pytest.raises(ErrorFirmaWhatsApp):
        cl.verificar_firma(body + b"x", {"X-Webhook-Signature": digest})
    with pytest.raises(ErrorFirmaWhatsApp):
        cl.verificar_firma(body, {})

    cl_sin = KapsoWhatsAppCliente(token="kapso-key", phone_number_id="2002", webhook_secret="")
    with pytest.raises(ErrorFirmaWhatsApp):
        cl_sin.verificar_firma(body, {"X-Webhook-Signature": digest})


# ================================================================== 2. Clientes HTTP con MockTransport
def test_meta_cliente_http_texto_botones_imagen_plantilla_media():
    llamadas: list[httpx.Request] = []
    secret_token = "EAAG-super-secreto-token-999"

    def handler(req: httpx.Request) -> httpx.Response:
        llamadas.append(req)
        assert req.headers.get("authorization") == f"Bearer {secret_token}"
        if req.url.path.endswith("/1001/messages"):
            return httpx.Response(200, json={"messages": [{"id": "wamid.ok.1"}]})
        if req.url.path.endswith("/1001/media"):
            return httpx.Response(200, json={"id": "media-img-77"})
        if req.url.path.endswith("/v21.0/aud123"):
            return httpx.Response(200, json={"url": "https://cdn.fbsbx.com/audio.ogg", "mime_type": "audio/ogg; codecs=opus"})
        if str(req.url) == "https://cdn.fbsbx.com/audio.ogg":
            return httpx.Response(200, content=b"OggS-fake-audio", headers={"content-type": "audio/ogg"})
        if req.url.path.endswith("/v21.0/aud_http"):
            return httpx.Response(200, json={"url": "http://inseguro.example/audio.ogg", "mime_type": "audio/ogg"})
        if req.url.path.endswith("/v21.0/aud_big"):
            return httpx.Response(200, json={"url": "https://cdn.fbsbx.com/big.ogg", "mime_type": "audio/ogg"})
        if str(req.url) == "https://cdn.fbsbx.com/big.ogg":
            return httpx.Response(200, content=b"x" * (5 * 1024 * 1024 + 10))
        return httpx.Response(404, json={"error": {"message": f"No encontrado {secret_token}"}})

    cl = MetaWhatsAppCliente(
        token=secret_token, phone_number_id="1001", app_secret="sec", transporte=httpx.MockTransport(handler)
    )

    # Texto
    assert cl.enviar_texto("5215512345678", "Hola mundo") == "wamid.ok.1"
    body_txt = json.loads(llamadas[-1].content)
    assert body_txt["type"] == "text" and body_txt["text"]["body"] == "Hola mundo"

    # Botones: máximo 3 y título recortado a 20 chars
    cl.enviar_botones(
        "5215512345678",
        "¿Confirmas?",
        [
            ("Título exageradamente largo para Meta", "b1"),
            ("Opción 2", "b2"),
            ("Opción 3", "b3"),
            ("Cuarto ignorado", "b4"),
        ],
    )
    body_btn = json.loads(llamadas[-1].content)
    assert body_btn["type"] == "interactive" and body_btn["interactive"]["type"] == "button"
    btns = body_btn["interactive"]["action"]["buttons"]
    assert len(btns) == 3
    assert len(btns[0]["reply"]["title"]) == 20
    assert [b["reply"]["id"] for b in btns] == ["b1", "b2", "b3"]

    # Imagen: sube media y envía message type=image
    n_antes = len(llamadas)
    cl.enviar_imagen("5215512345678", b"\x89PNG\r\n\x1a\n123", pie="Tu QR")
    assert len(llamadas) == n_antes + 2
    assert llamadas[-2].url.path.endswith("/1001/media")
    body_img = json.loads(llamadas[-1].content)
    assert body_img["type"] == "image" and body_img["image"]["id"] == "media-img-77" and body_img["image"]["caption"] == "Tu QR"

    # Plantilla Utility (sanea saltos de línea)
    cl.enviar_plantilla("5215512345678", "aviso_aparta", ["Línea 1\nLínea 2"])
    body_tpl = json.loads(llamadas[-1].content)
    assert body_tpl["type"] == "template" and body_tpl["template"]["name"] == "aviso_aparta"
    assert body_tpl["template"]["components"][0]["parameters"][0]["text"] == "Línea 1 Línea 2"

    # Descargar media OK
    raw_audio, mime = cl.descargar_media("aud123")
    assert raw_audio == b"OggS-fake-audio" and mime == "audio/ogg"

    # Rechaza URL HTTP no segura
    with pytest.raises(ErrorWhatsApp, match="HTTPS"):
        cl.descargar_media("aud_http")

    # Rechaza archivo > 5 MB
    with pytest.raises(ErrorWhatsApp, match="5 MB"):
        cl.descargar_media("aud_big")

    # El token NUNCA se filtra en excepciones
    with pytest.raises(ErrorWhatsApp) as exc_info:
        cl.descargar_media("aud_inexistente")
    assert secret_token not in str(exc_info.value)


def test_kapso_cliente_http_y_fabrica(settings):
    llamadas: list[httpx.Request] = []
    api_key = "kapso-secreto-xyz"

    def handler(req: httpx.Request) -> httpx.Response:
        llamadas.append(req)
        assert req.headers.get("x-api-key") == api_key
        assert "authorization" not in req.headers
        return httpx.Response(200, json={"messages": [{"id": "wamid.kapso.1"}]})

    cl = KapsoWhatsAppCliente(
        token=api_key,
        phone_number_id="9988",
        webhook_secret="whs",
        kapso_url="https://api.kapso.ai/",
        api_version="v21.0",
        transporte=httpx.MockTransport(handler),
    )
    assert cl.proveedor == "kapso"
    assert cl.enviar_texto("5215512345678", "Hola Kapso") == "wamid.kapso.1"
    assert str(llamadas[-1].url) == "https://api.kapso.ai/meta/whatsapp/v21.0/9988/messages"

    # Fábrica crear_whatsapp
    settings.whatsapp_proveedor = "ninguno"
    assert crear_whatsapp(settings) is None

    settings.whatsapp_proveedor = "meta"
    settings.whatsapp_token = ""
    assert crear_whatsapp(settings) is None

    settings.whatsapp_token = "tok"
    settings.whatsapp_phone_number_id = "1001"
    inst = crear_whatsapp(settings)
    assert isinstance(inst, MetaWhatsAppCliente) and inst.proveedor == "meta"

    settings.whatsapp_proveedor = "kapso"
    inst_k = crear_whatsapp(settings)
    assert isinstance(inst_k, KapsoWhatsAppCliente) and inst_k.proveedor == "kapso"


# ================================================================== 3. Parser de webhooks (Meta y Kapso)
def test_extraer_mensajes_webhook_meta_y_kapso():
    # Meta texto, botón y audio
    m_txt = extraer_mensajes_webhook(_wh_texto(DUENO_WA, "hola", mid="m1"))
    assert m_txt == [{"id": "m1", "from": DUENO_WA, "tipo": "text", "texto": "hola", "boton_id": "", "media_id": "", "mime_type": ""}]

    m_btn = extraer_mensajes_webhook(_wh_boton(DUENO_WA, "ok:5", "Confirmar", mid="m2"))
    assert m_btn[0]["tipo"] == "interactive" and m_btn[0]["boton_id"] == "ok:5"

    m_aud = extraer_mensajes_webhook(_wh_audio(DUENO_WA, "aud9", "audio/ogg; codecs=opus", mid="m3"))
    assert m_aud[0]["tipo"] == "audio" and m_aud[0]["media_id"] == "aud9" and m_aud[0]["mime_type"] == "audio/ogg"

    # Kapso envuelto en data.message + conversation
    kapso_payload = {
        "event": "whatsapp.message.received",
        "data": {
            "conversation": {"phone_number": "5215512345678"},
            "message": {"id": "k1", "direction": "inbound", "type": "text", "text": {"body": "qué hay hoy"}},
        },
    }
    m_k = extraer_mensajes_webhook(kapso_payload)
    assert len(m_k) == 1 and m_k[0]["id"] == "k1" and m_k[0]["from"] == "5215512345678" and m_k[0]["texto"] == "qué hay hoy"

    # Kapso outbound se ignora
    kapso_out = {"data": {"conversation": {"phone_number": "5215512345678"}, "message": {"id": "k2", "direction": "outbound", "type": "text", "text": "eco"}}}
    assert extraer_mensajes_webhook(kapso_out) == []


# ================================================================== 4. Vinculación, seguridad y normalización MX
def test_vincular_valido_y_vencido_y_reuso(bot_wa, wa, factory):
    codigo = _vincular(bot_wa, factory)
    assert "vinculados" in wa.ultimo
    with factory() as db:
        d = dueno_vinculado(db)
        assert d is not None and d.telefono == DUENO_TEL and d.wa_id == DUENO_WA

    # Reutilizar código falla
    bot_wa.manejar_webhook(_wh_texto(OTRO_WA, f"/vincular {codigo}"))
    assert "no es válido" in wa.ultimo

    # Código vencido falla
    with factory() as db:
        cod2, _ = generar_codigo(db)
        db.get(WhatsAppCodigo, cod2).expira_en = ahora_utc() - timedelta(minutes=1)
        db.commit()
    bot_wa.manejar_webhook(_wh_texto(OTRO_WA, f"/vincular {cod2}"))
    assert "no es válido" in wa.ultimo

    # Desvincular y asegurar_dueno_preconfigurado
    with factory() as db:
        desvincular(db)
        assert dueno_vinculado(db) is None
        bot_wa.settings.whatsapp_dueno_telefono = "+52 55 1234 5678"
        asegurar_dueno_preconfigurado(db, bot_wa.settings)
        d2 = dueno_vinculado(db)
        assert d2 is not None and d2.telefono == DUENO_TEL and d2.wa_id == f"52{DUENO_TEL}"


def test_desconocido_ignorado_en_silencio(bot_wa, wa, pey, factory):
    _vincular(bot_wa, factory)
    n = len(wa.mensajes)
    bot_wa.manejar_webhook(_wh_texto(OTRO_WA, "cobra $45 al 5567485873"))
    bot_wa.manejar_webhook(_wh_boton(OTRO_WA, "ok:1"))
    assert len(wa.mensajes) == n and not pey.pushes and not pey.qrs


def test_deduplicacion_por_message_id(bot_wa, wa, factory):
    _vincular(bot_wa, factory)
    payload = _wh_texto(DUENO_WA, "cobra $45 al 5567485873", mid="wamid.dup.1")
    assert bot_wa.manejar_webhook(payload) == 1
    assert bot_wa.manejar_webhook(payload) == 0
    assert sum("¿Confirmas?" in m["texto"] for m in wa.mensajes) == 1


def test_normalizacion_mexico_521_vs_52(bot_wa, wa, factory):
    # Preconfigurado como 525512345678; el dueño escribe desde 5215512345678
    with factory() as db:
        bot_wa.settings.whatsapp_dueno_telefono = DUENO_TEL
        asegurar_dueno_preconfigurado(db, bot_wa.settings)
        assert dueno_vinculado(db).wa_id == f"52{DUENO_TEL}"

    bot_wa.manejar_webhook(_wh_texto(f"521{DUENO_TEL}", "qué hay hoy"))
    assert wa.mensajes[-1]["to"] == f"521{DUENO_TEL}"
    assert "no tienes citas" in wa.ultimo
    with factory() as db:
        d = dueno_vinculado(db)
        assert d.wa_id == f"521{DUENO_TEL}"
        assert ventana_24h_activa(d) is True


# ================================================================== 5. Cobros, atomicidad, TTL, QR/Push y callback
def test_cobro_libre_push_atomico_y_callback(bot_wa, wa, pey, factory):
    creados: list[tuple[int, str | None]] = []
    bot_wa.on_cobro_creado = lambda db, cobro, tel: creados.append((cobro.id, tel))
    _vincular(bot_wa, factory)

    bot_wa.manejar_webhook(_wh_texto(DUENO_WA, "Aparta, cobra $45 al 5567485873"))
    prop_msg = wa.mensajes[-1]
    assert "$45.00" in prop_msg["texto"] and "55 6748 5873" in prop_msg["texto"]
    assert [b[0] for b in prop_msg["botones"]] == ["Confirmar", "Cancelar"]
    assert not pey.pushes

    # Doble toque: solo cobra una vez
    btn_ok = prop_msg["botones"][0][1]
    bot_wa.manejar_webhook(_wh_boton(DUENO_WA, btn_ok))
    bot_wa.manejar_webhook(_wh_boton(DUENO_WA, btn_ok))
    assert len(pey.pushes) == 1
    assert pey.pushes[0]["monto_cts"] == 4500 and pey.pushes[0]["telefono"] == "5567485873"
    assert "ya no está vigente" in wa.ultimo
    assert len(creados) == 1 and creados[0][1] == "5567485873"

    with factory() as db:
        c = db.get(Cobro, creados[0][0])
        assert c is not None and c.origen == "whatsapp"


def test_cobro_libre_qr_manda_imagen_con_link_corto(bot_wa, wa, pey, factory):
    _vincular(bot_wa, factory)
    bot_wa.manejar_webhook(_wh_texto(DUENO_WA, "cobra 45 por shampoo"))
    btn_ok = wa.mensajes[-1]["botones"][0][1]
    bot_wa.manejar_webhook(_wh_boton(DUENO_WA, btn_ok))
    assert len(pey.qrs) == 1 and pey.qrs[0]["monto_cts"] == 4500
    assert len(wa.imagenes) == 1
    assert wa.imagenes[0]["png"][:8] == b"\x89PNG\r\n\x1a\n"
    assert "https://aparta.mx/p/" in wa.imagenes[0]["pie"]


def test_propuesta_expirada_no_cobra(bot_wa, wa, pey, factory):
    _vincular(bot_wa, factory)
    bot_wa.manejar_webhook(_wh_texto(DUENO_WA, "cobra $45 al 5567485873"))
    btn_ok = wa.mensajes[-1]["botones"][0][1]
    with factory() as db:
        p = db.scalar(select(WhatsAppPropuesta))
        p.creada_en = ahora_utc() - timedelta(minutes=10)
        db.commit()
    bot_wa.manejar_webhook(_wh_boton(DUENO_WA, btn_ok))
    assert not pey.pushes and "otra vez" in wa.ultimo


def test_cobro_saldo_cita_ofrece_botones_qr_y_push(client, settings, factory, pey, wa):
    settings.public_base_url = "https://aparta.mx"
    bot = BotWhatsApp(settings, pey, wa, factory)
    _vincular(bot, factory)
    _cita_confirmada(client, pey, nombre="María López", contacto="5588776655")
    _cerca(settings, factory)

    # María tiene teléfono -> 3 botones (Confirmar QR, Enviar Push, Cancelar)
    bot.manejar_webhook(_wh_texto(DUENO_WA, "cobra el saldo a María"))
    btns = wa.mensajes[-1]["botones"]
    assert [b[0] for b in btns] == ["Confirmar QR", "Enviar Push", "Cancelar"]
    assert btns[0][1].startswith("ok:") and btns[1][1].startswith("okp:") and btns[2][1].startswith("no:")

    # Tocar Enviar Push (okp:) crea push al celular de María
    bot.manejar_webhook(_wh_boton(DUENO_WA, btns[1][1], "Enviar Push"))
    assert len(pey.pushes) == 1
    assert pey.pushes[0]["telefono"] == "5588776655"
    assert pey.pushes[0]["monto_cts"] == 1000
    assert "55 8877 6655" in wa.ultimo

    # Cobro extra a cliente con correo solo ofrece 2 botones (Confirmar, Cancelar)
    _cita_confirmada(client, pey, nombre="Carlos Ruiz", contacto="carlos@ejemplo.mx", hora="13:00")
    _cerca(settings, factory)
    bot.manejar_webhook(_wh_texto(DUENO_WA, "cobra 350 a Carlos por tinte"))
    btns2 = wa.mensajes[-1]["botones"]
    assert [b[0] for b in btns2] == ["Confirmar", "Cancelar"]
    bot.manejar_webhook(_wh_boton(DUENO_WA, btns2[0][1]))
    assert pey.qrs[-1]["monto_cts"] == 35000 and len(wa.imagenes) == 1


# ================================================================== 6. Notas de voz (transcripción -> determinista -> botón)
def test_nota_de_voz_transcribe_y_exige_confirmacion_por_boton(settings, pey, wa, factory):
    llm = LLMVozFalso(transcripcion="cobra 45 al 5567485873")
    bot = BotWhatsApp(settings, pey, wa, factory, llm=llm)
    _vincular(bot, factory)
    wa.audios["aud-1"] = (b"OggS-audio-bytes", "audio/ogg")

    bot.manejar_webhook(_wh_audio(DUENO_WA, "aud-1"))
    # Transcribió, mostró "Escuché: «...»", propuso con botones, y NUNCA cobró solo
    assert llm.audios_recibidos == [(b"OggS-audio-bytes", "audio/ogg")]
    assert any("Escuché: «cobra 45 al 5567485873»" in m["texto"] for m in wa.mensajes)
    assert wa.mensajes[-1]["botones"] is not None
    assert not pey.pushes and not pey.qrs

    # Una nota de voz diciendo "confirmar" NO debe confirmar el cobro automáticamente
    llm.transcripcion = "confirmar"
    wa.audios["aud-2"] = (b"OggS-si", "audio/ogg")
    bot.manejar_webhook(_wh_audio(DUENO_WA, "aud-2"))
    assert not pey.pushes and "botón Confirmar" in wa.ultimo

    # Solo el botón explícito confirma y ejecuta el cobro
    prop_msg = next(m for m in reversed(wa.mensajes) if m["botones"])
    bot.manejar_webhook(_wh_boton(DUENO_WA, prop_msg["botones"][0][1]))
    assert len(pey.pushes) == 1 and pey.pushes[0]["monto_cts"] == 4500


def test_nota_de_voz_sin_llm_o_con_error_pide_texto(settings, pey, wa, factory):
    bot_sin_llm = BotWhatsApp(settings, pey, wa, factory, llm=None)
    _vincular(bot_sin_llm, factory)
    bot_sin_llm.manejar_webhook(_wh_audio(DUENO_WA, "aud-1"))
    assert "texto" in wa.ultimo.lower()

    bot_err = BotWhatsApp(settings, pey, wa, factory, llm=LLMVozFalso(falla_audio=True))
    wa.audios["aud-1"] = (b"OggS", "audio/ogg")
    bot_err.manejar_webhook(_wh_audio(DUENO_WA, "aud-1"))
    assert "texto" in wa.ultimo.lower()


def test_pregunta_analitica_y_ordenes_varias(settings, pey, wa, factory):
    bot = BotWhatsApp(settings, pey, wa, factory, llm=LLMVozFalso())
    _vincular(bot, factory)

    bot.manejar_webhook(_wh_texto(DUENO_WA, "/ayuda"))
    assert "notas de voz" in wa.ultimo

    bot.manejar_webhook(_wh_texto(DUENO_WA, "cuánto gané este mes"))
    assert "resumen" in wa.ultimo.lower() and "Citas totales" in wa.ultimo

    bot.manejar_webhook(_wh_texto(DUENO_WA, "pausar cobros"))
    assert "pausados" in wa.ultimo.lower()


# ================================================================== 7. Avisos, ventana 24h y promociones
def test_avisar_dentro_de_ventana_24h_y_promos(client, settings, factory, pey, wa):
    settings.telegram_resumen_hora = "00:00"
    bot = BotWhatsApp(settings, pey, wa, factory)
    _vincular(bot, factory)

    _cita_confirmada(client, pey, nombre="Ana Ruiz")
    with factory() as db:
        p1 = Promocion(
            estado="SUGERIDA", fecha=dia_habil(), hora_inicio=time(10, 0), hora_fin=time(12, 0),
            descuento_pct=15, ocupacion_esperada_pct=20, ocupacion_actual_pct=0,
            datos_sinteticos=False, motivo="Horario flojo.", origen="reglas",
        )
        p2 = Promocion(
            estado="SUGERIDA", fecha=dia_habil(4), hora_inicio=time(14, 0), hora_fin=time(16, 0),
            descuento_pct=10, ocupacion_esperada_pct=20, ocupacion_actual_pct=0,
            datos_sinteticos=False, motivo="Tarde tranquila.", origen="reglas",
        )
        db.add_all([p1, p2])
        db.commit()
        p1_id, p2_id = p1.id, p2.id

    enviados = bot.avisar()
    assert enviados >= 3  # cita confirmada + resumen + 2 promos
    assert any("Cita confirmada: Ana Ruiz" in m["texto"] for m in wa.mensajes)
    assert sum(m["texto"].startswith("Buenos días") for m in wa.mensajes) == 1

    promo_msg = next(m for m in wa.mensajes if "15%" in m["texto"])
    assert promo_msg["botones"] == [("Aceptar", f"pa:{p1_id}"), ("Rechazar", f"pr:{p1_id}")]

    # Aceptar p1 y rechazar p2
    bot.manejar_webhook(_wh_boton(DUENO_WA, f"pa:{p1_id}", "Aceptar"))
    assert "Promoción activa" in wa.ultimo
    bot.manejar_webhook(_wh_boton(DUENO_WA, f"pr:{p2_id}", "Rechazar"))
    assert "rechazada" in wa.ultimo.lower()

    # Segunda pasada no repite nada
    assert bot.avisar() == 0


def test_avisar_fuera_de_ventana_24h_con_y_sin_plantilla(client, settings, factory, pey, wa):
    settings.telegram_resumen_hora = "23:59"
    bot = BotWhatsApp(settings, pey, wa, factory)
    _vincular(bot, factory)

    # Cierra ventana 24h (hace 25 horas)
    with factory() as db:
        d = dueno_vinculado(db)
        d.ultima_interaccion_en = ahora_utc() - timedelta(hours=25)
        db.commit()
        assert ventana_24h_activa(d) is False

    # 1) Sin plantilla configurada: omite sin fallar y SÍ avanza el puntero ultimo_evento_id
    settings.whatsapp_template_aviso = ""
    _cita_confirmada(client, pey, nombre="Luis Sin Plantilla")
    n_msgs = len(wa.mensajes)
    assert bot.avisar() == 0
    assert len(wa.mensajes) == n_msgs and not wa.plantillas
    with factory() as db:
        max_ev = db.scalar(select(Evento.id).order_by(Evento.id.desc()).limit(1))
        assert db.get(WhatsAppEstado, 1).ultimo_evento_id == max_ev

    # 2) Con plantilla configurada: usa enviar_plantilla
    settings.whatsapp_template_aviso = "aviso_aparta_utility"
    _cita_confirmada(client, pey, nombre="Elena Con Plantilla", hora="13:00")
    assert bot.avisar() == 1
    assert len(wa.plantillas) == 1
    assert wa.plantillas[0]["nombre"] == "aviso_aparta_utility"
    assert "Elena Con Plantilla" in wa.plantillas[0]["parametros"][0]


# ================================================================== 8. Fixes de producción (Kapso, ecos, QR RGB, media)
def test_webhook_whatsapp_ignora_eventos_kapso_no_received(settings, factory, pey, wa):
    settings.asistente_nombre = "Aparta"
    settings.whatsapp_dueno_telefono = DUENO_TEL
    app = crear_app(settings=settings, pey=pey, session_factory=factory, whatsapp=wa)
    payload = {
        "data": {
            "conversation": {"phone_number": DUENO_WA},
            "message": {"id": "k-evt-1", "type": "text", "text": {"body": "qué hay hoy"}},
        }
    }
    with TestClient(app) as c:
        r_sent = c.post(
            "/webhooks/whatsapp",
            json=payload,
            headers={"X-Webhook-Event": "whatsapp.message.sent"},
        )
        assert r_sent.status_code == 200 and r_sent.json() == {"ok": True}
        assert len(wa.mensajes) == 0

        r_recv = c.post(
            "/webhooks/whatsapp",
            json=payload,
            headers={"X-Webhook-Event": "whatsapp.message.received"},
        )
        assert r_recv.status_code == 200 and r_recv.json() == {"ok": True}
        assert len(wa.mensajes) == 1
        assert "no tienes citas" in wa.ultimo


def test_filtro_salientes_bloquea_ecos_del_propio_bot(bot_wa, wa, pey, factory):
    _vincular(bot_wa, factory)
    # 1) Eco de un mensaje saliente de texto/botones
    bot_wa.manejar_webhook(_wh_texto(DUENO_WA, "cobra 45 por shampoo"))
    id_saliente_texto = wa.mensajes[-1]["id"]
    assert id_saliente_texto in bot_wa._salientes

    n_antes = len(wa.mensajes)
    assert bot_wa.manejar_webhook(_wh_texto(DUENO_WA, "cobra 45 por shampoo", mid=id_saliente_texto)) == 0
    assert len(wa.mensajes) == n_antes

    # 2) Eco de un mensaje saliente de imagen (QR)
    btn_ok = wa.mensajes[-1]["botones"][0][1]
    bot_wa.manejar_webhook(_wh_boton(DUENO_WA, btn_ok))
    id_saliente_img = wa.imagenes[-1]["id"]
    assert id_saliente_img in bot_wa._salientes

    n_antes2 = len(wa.mensajes)
    assert bot_wa.manejar_webhook(_wh_texto(DUENO_WA, "qué hay hoy", mid=id_saliente_img)) == 0
    assert len(wa.mensajes) == n_antes2 and len(pey.qrs) == 1


def test_qr_png_rgb_genera_png_8bit_rgb_valido():
    png = _qr_png_rgb('{"TYP":1,"IDC":"IDC00000001"}', scale=4, border=2)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"

    # Recorre todos los chunks PNG verificando CRC32 y estructura IHDR/IDAT/IEND
    pos = 8
    chunks: dict[bytes, bytes] = {}
    while pos < len(png):
        length = struct.unpack(">I", png[pos : pos + 4])[0]
        ctype = png[pos + 4 : pos + 8]
        data = png[pos + 8 : pos + 8 + length]
        crc = struct.unpack(">I", png[pos + 8 + length : pos + 12 + length])[0]
        assert (zlib.crc32(ctype + data) & 0xFFFFFFFF) == crc
        chunks[ctype] = data
        pos += 12 + length
    assert pos == len(png)
    assert set(chunks.keys()) == {b"IHDR", b"IDAT", b"IEND"}

    ancho, alto, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    assert ancho > 0 and alto > 0
    assert bit_depth == 8
    assert color_type == 2  # Truecolor RGB
    assert (comp, filt, interlace) == (0, 0, 0)
    raw = zlib.decompress(chunks[b"IDAT"])
    assert len(raw) == alto * (1 + ancho * 3)


def test_kapso_descargar_media_envia_phone_number_id_y_prefiere_download_url():
    llamadas: list[httpx.Request] = []
    api_key = "kapso-key-media-123"

    def handler(req: httpx.Request) -> httpx.Response:
        llamadas.append(req)
        assert req.headers.get("x-api-key") == api_key
        if req.url.path == "/meta/whatsapp/v21.0/aud_kapso_1":
            return httpx.Response(
                200,
                json={
                    "download_url": "https://cdn.kapso.ai/media/aud_kapso_1.ogg",
                    "url": "https://cdn.meta.invalid/media/no_usar.ogg",
                    "mime_type": "audio/ogg; codecs=opus",
                },
            )
        if str(req.url) == "https://cdn.kapso.ai/media/aud_kapso_1.ogg":
            return httpx.Response(200, content=b"OggS-kapso-audio", headers={"content-type": "audio/ogg"})
        return httpx.Response(404)

    cl = KapsoWhatsAppCliente(
        token=api_key,
        phone_number_id="9988",
        webhook_secret="whs",
        kapso_url="https://api.kapso.ai",
        api_version="v21.0",
        transporte=httpx.MockTransport(handler),
    )
    raw, mime = cl.descargar_media("aud_kapso_1")
    assert raw == b"OggS-kapso-audio" and mime == "audio/ogg"
    assert len(llamadas) == 2
    assert llamadas[0].url.params.get("phone_number_id") == "9988"
    assert str(llamadas[1].url) == "https://cdn.kapso.ai/media/aud_kapso_1.ogg"
