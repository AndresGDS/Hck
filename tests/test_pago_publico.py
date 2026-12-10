"""Pruebas de integración omnicanal: pago público /p/{codigo}, reconciliación de cobros libres,
webhooks de WhatsApp y endpoints administrativos de WhatsApp y SMS."""
import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.main import crear_app
from app.models import Cobro, WhatsAppDueno
from app.pey import TransaccionPey
from app.servicios import pagos, sms as sms_svc
from app.servicios.sms import SMSBase
from app.whatsapp.cliente import BotonesWA, ErrorFirmaWhatsApp, WhatsAppBase
from tests.conftest import ADMIN, PeyFalso, evento_qr, firmar, reservar_api

ADMIN_HEADERS = {"X-Admin-Token": ADMIN}


class _SmsFalso(SMSBase):
    proveedor = "falso"

    def __init__(self) -> None:
        self.envios: list[tuple[str, str]] = []

    def enviar(self, telefono10: str, mensaje: str) -> str:
        self.envios.append((telefono10, mensaje))
        return f"SMS-{len(self.envios)}"


class _WaFalso(WhatsAppBase):
    proveedor = "meta"

    def __init__(self, app_secret: str = "sec_wa_test") -> None:
        self._secret = app_secret
        self.textos: list[tuple[str, str]] = []
        self.botones: list[tuple[str, str, BotonesWA]] = []
        self.imagenes: list[tuple[str, bytes, str]] = []

    def enviar_texto(self, to_wa_id: str, texto: str) -> str:
        self.textos.append((to_wa_id, texto))
        return f"wamid.t.{len(self.textos)}"

    def enviar_botones(self, to_wa_id: str, texto: str, botones: BotonesWA) -> str:
        self.botones.append((to_wa_id, texto, botones))
        return f"wamid.b.{len(self.botones)}"

    def enviar_imagen(self, to_wa_id: str, png: bytes, pie: str = "") -> str:
        self.imagenes.append((to_wa_id, png, pie))
        return f"wamid.i.{len(self.imagenes)}"

    def enviar_plantilla(self, to_wa_id: str, nombre: str, parametros: list[str], idioma: str = "es_MX") -> str:
        self.textos.append((to_wa_id, f"[tpl:{nombre}] " + " ".join(parametros)))
        return "wamid.tpl"

    def descargar_media(self, media_id: str) -> tuple[bytes, str]:
        return b"audio-falso", "audio/ogg"

    def verificar_firma(self, raw_body: bytes, headers: dict[str, str]) -> None:
        norm = {k.lower(): v for k, v in headers.items()}
        sig = norm.get("x-hub-signature-256", "")
        esperado = "sha256=" + hmac.new(self._secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(sig, esperado):
            raise ErrorFirmaWhatsApp("Firma inválida.")


def _firmar_wa(body: bytes, secret: str = "sec_wa_test") -> dict[str, str]:
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-Hub-Signature-256": sig}


def _crear_cita_y_pagar(client: TestClient, pey: PeyFalso, contacto: str = "5512345678") -> dict:
    r = reservar_api(client, contacto=contacto)
    assert r.status_code == 201
    cita = r.json()
    qr = pey.qrs[-1]
    raw, headers = firmar(evento_qr(qr["id"], qr["monto_cts"] / 100))
    assert client.post("/webhooks/pey", content=raw, headers=headers).status_code == 200
    return cita


def test_pago_publico_sin_pii_y_qr_desaparece_al_pagar(settings, factory, pey):
    sms = _SmsFalso()
    settings.public_base_url = "https://aparta.ejemplo.mx"
    app = crear_app(settings=settings, pey=pey, session_factory=factory, sms=sms)
    with TestClient(app) as client:
        cita = _crear_cita_y_pagar(client, pey, contacto="5512345678")
        r = client.post(
            f"/api/admin/citas/{cita['codigo']}/cobros",
            headers=ADMIN_HEADERS,
            json={"tipo": "saldo", "canal": "qr"},
        )
        assert r.status_code == 201
        cobro = r.json()
        assert cobro["codigo"]
        assert cobro["pago_url"] == f"/p/{cobro['codigo']}"

        # Se disparó el SMS automático con el link corto
        assert len(sms.envios) == 1
        assert f"https://aparta.ejemplo.mx/p/{cobro['codigo']}" in sms.envios[0][1]
        assert len(sms.envios[0][1]) <= 160

        # Página HTML pública y endpoint JSON público sin PII
        html = client.get(f"/p/{cobro['codigo']}")
        assert html.status_code == 200
        assert "text/html" in html.headers["content-type"]

        pub = client.get(f"/api/pagos/{cobro['codigo']}")
        assert pub.status_code == 200
        assert pub.headers.get("cache-control") == "no-store"
        data = pub.json()
        assert data["estado"] == "pendiente"
        assert data["monto"] == cobro["monto"]
        assert data["qr_url"] == f"/api/pagos/{cobro['codigo']}/qr.svg"
        for campo_privado in ("cliente", "contacto", "telefono", "cliente_nombre", "cliente_contacto"):
            assert campo_privado not in data
        assert "5512345678" not in pub.text

        # QR SVG público disponible mientras esté pendiente
        qr = client.get(data["qr_url"])
        assert qr.status_code == 200
        assert "image/svg+xml" in qr.headers["content-type"]
        assert qr.headers.get("cache-control") == "no-store"

        # Pagar vía webhook firmado de pey
        with factory() as db:
            c_db = db.get(Cobro, cobro["id"])
            qr_id = c_db.qr_id
        cuerpo, headers = firmar(evento_qr(qr_id, float(cobro["monto"]), tx="TX_SALDO_PUB_1"))
        assert client.post("/webhooks/pey", content=cuerpo, headers=headers).status_code == 200

        # Tras pagarse: estado = pagado, qr_url = None, QR devuelve 404
        pub2 = client.get(f"/api/pagos/{cobro['codigo']}").json()
        assert pub2["estado"] == "pagado"
        assert pub2["qr_url"] is None
        assert client.get(f"/api/pagos/{cobro['codigo']}/qr.svg").status_code == 404
        assert client.get("/api/pagos/codigo-inexistente").status_code == 404


def test_reconciliar_pendientes_incluye_cobros_libres(settings, factory):
    """Regresión: cobros libres (cita_id=None) deben reconciliarse con outerjoin."""
    pey = PeyFalso()
    app = crear_app(settings=settings, pey=pey, session_factory=factory)
    with TestClient(app) as client:
        r = client.post(
            "/api/admin/cobros-libres",
            headers=ADMIN_HEADERS,
            json={"monto": 45.0, "concepto": "Shampoo", "canal": "qr"},
        )
        assert r.status_code == 201
        cobro_id = r.json()["id"]

        with factory() as db:
            c = db.get(Cobro, cobro_id)
            assert c.cita_id is None
            pey.transacciones[c.qr_id] = [
                TransaccionPey(id="TX_LIBRE_REC_1", status="PAID", amount_cts=4500, date_paid=1700000000)
            ]
            aplicados = pagos.reconciliar_pendientes(db, settings, pey)
            assert aplicados == 1
            db.refresh(c)
            assert c.estado == "pagado"


def test_webhooks_y_admin_whatsapp_y_sms_integrados(settings, factory, pey):
    settings.whatsapp_verify_token = "tok_verify_123"
    settings.public_base_url = "https://aparta.ejemplo.mx"
    wa = _WaFalso(app_secret="sec_wa_test")
    sms = _SmsFalso()
    app = crear_app(settings=settings, pey=pey, session_factory=factory, whatsapp=wa, sms=sms)
    with TestClient(app) as client:
        # 1) Verificación GET del webhook de Meta
        ok = client.get(
            "/webhooks/whatsapp",
            params={"hub.mode": "subscribe", "hub.verify_token": "tok_verify_123", "hub.challenge": "998877"},
        )
        assert ok.status_code == 200
        assert ok.text == "998877"

        bad = client.get(
            "/webhooks/whatsapp",
            params={"hub.mode": "subscribe", "hub.verify_token": "malo", "hub.challenge": "998877"},
        )
        assert bad.status_code == 403

        # 2) Admin genera código de vinculación y estado inicial
        st0 = client.get("/api/admin/whatsapp", headers=ADMIN_HEADERS).json()
        assert st0["disponible"] is True
        assert st0["vinculado"] is False

        cod = client.post("/api/admin/whatsapp/codigo", headers=ADMIN_HEADERS).json()["codigo"]

        # 3) POST webhook con firma inválida rechazado (401) y cuerpo no-objeto rechazado (400)
        payload_vincular = json.dumps(
            {"entry": [{"changes": [{"value": {"messages": [
                {"id": "wamid.1", "from": "5215599887766", "type": "text", "text": {"body": f"/vincular {cod}"}}
            ]}}]}]}
        ).encode()
        assert client.post("/webhooks/whatsapp", content=payload_vincular, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 401
        raw_lista = b"[]"
        assert client.post("/webhooks/whatsapp", content=raw_lista, headers=_firmar_wa(raw_lista)).status_code == 400

        # 4) POST webhook firmado vincula al dueño
        r_vinc = client.post("/webhooks/whatsapp", content=payload_vincular, headers=_firmar_wa(payload_vincular))
        assert r_vinc.status_code == 200

        st1 = client.get("/api/admin/whatsapp", headers=ADMIN_HEADERS).json()
        assert st1["vinculado"] is True
        assert st1["telefono_enmascarado"] == "55****7766"
        assert st1["ventana_24h_activa"] is True

        # 5) Flujo completo omnicanal: cita -> pago -> SMS confirmación + aviso WA
        cita = _crear_cita_y_pagar(client, pey, contacto="5511223344")
        assert sms_svc.despachar_eventos(factory, settings, sms) >= 1
        assert any("5511223344" == tel and cita["codigo"] in msg for tel, msg in sms.envios)
        assert app.state.bot_wa.avisar() >= 1
        assert any("Cita confirmada" in txt for _, txt in wa.textos)

        # 6) Admin SMS muestra envíos recientes con teléfono enmascarado
        st_sms = client.get("/api/admin/sms", headers=ADMIN_HEADERS).json()
        assert st_sms["disponible"] is True
        assert len(st_sms["recientes"]) >= 1
        assert st_sms["recientes"][0]["telefono"] == "55****3344"

        # 7) Desvincular WhatsApp
        assert client.delete("/api/admin/whatsapp", headers=ADMIN_HEADERS).json() == {"vinculado": False}
        with factory() as db:
            assert db.query(WhatsAppDueno).count() == 0
