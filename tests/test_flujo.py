"""Flujo principal: reserva -> cobro -> webhook -> cita confirmada, sin intervención humana."""
from sqlalchemy import func, select

from app.models import Cita, Cobro, Evento, Ocupacion, Pago
from tests.conftest import evento_qr, firmar, horario, reservar_api


def _webhook(client, qr_id, monto, **kw):
    raw, headers = firmar(evento_qr(qr_id, monto, kw.pop("tx", None)), **kw)
    return client.post("/webhooks/pey", content=raw, headers=headers)


def test_reserva_crea_cobro_con_datos_correctos(client, pey, factory):
    r = reservar_api(client)
    assert r.status_code == 201, r.text
    cita = r.json()
    assert cita["estado"] == "PENDIENTE_PAGO" and cita["canal"] == "qr"
    assert cita["anticipo"] == "10.00" and cita["precio"] == "20.00"
    assert len(pey.qrs) == 1
    qr = pey.qrs[0]
    assert qr["monto_cts"] == 1000 and qr["exp"] == 600 and qr["num_ref"].isdigit() and len(qr["num_ref"]) <= 7
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Ocupacion)) == 1
        cobro = db.scalar(select(Cobro))
        assert cobro.qr_id == qr["id"] and cobro.estado == "pendiente"


def test_webhook_confirma_la_cita(client, pey, factory):
    cita = reservar_api(client).json()
    qr_id = pey.qrs[0]["id"]
    r = _webhook(client, qr_id, 10.0)
    assert r.status_code == 200 and r.json()["resultado"] == "confirmada"
    assert client.get(f"/api/citas/{cita['codigo']}").json()["estado"] == "CONFIRMADA"
    with factory() as db:
        assert db.scalar(select(Cobro.estado)) == "pagado"
        assert db.scalar(select(func.count()).select_from(Pago)) == 1
    # el QR ya no se muestra una vez pagado
    assert client.get(f"/api/citas/{cita['codigo']}/qr.svg").status_code == 404


def test_qr_svg_disponible_mientras_espera_pago(client):
    cita = reservar_api(client).json()
    r = client.get(cita["qr_url"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml") and b"<svg" in r.content


def test_mismo_webhook_dos_veces_no_duplica(client, pey, factory):
    reservar_api(client)
    qr_id = pey.qrs[0]["id"]
    raw, headers = firmar(evento_qr(qr_id, 10.0, "TX-UNICA"), webhook_id="msg_repetido")
    r1 = client.post("/webhooks/pey", content=raw, headers=headers)
    r2 = client.post("/webhooks/pey", content=raw, headers=headers)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["resultado"] == "confirmada" and r2.json()["resultado"] == "duplicado"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Pago)) == 1
        assert db.scalar(select(func.count()).select_from(Evento).where(Evento.tipo == "ESTADO_CONFIRMADA")) == 1


def test_misma_transaccion_con_otro_webhook_id_es_idempotente(client, pey, factory):
    reservar_api(client)
    qr_id = pey.qrs[0]["id"]
    assert _webhook(client, qr_id, 10.0, tx="TX-X", webhook_id="msg_a").json()["resultado"] == "confirmada"
    assert _webhook(client, qr_id, 10.0, tx="TX-X", webhook_id="msg_b").json()["resultado"] == "ya_registrado"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Pago)) == 1


def test_segundo_pago_sobre_el_mismo_qr_se_marca_como_duplicado(client, pey, factory):
    cita = reservar_api(client).json()
    qr_id = pey.qrs[0]["id"]
    _webhook(client, qr_id, 10.0, tx="TX-1")
    r = _webhook(client, qr_id, 10.0, tx="TX-2")
    assert r.json()["resultado"] == "pago_duplicado"
    assert client.get(f"/api/citas/{cita['codigo']}").json()["estado"] == "CONFIRMADA"
    with factory() as db:
        assert db.scalar(select(Pago.anomalia).where(Pago.transaction_id == "TX-2")) == "pago_duplicado"
        assert db.scalar(select(func.count()).select_from(Evento).where(Evento.tipo == "PAGO_DUPLICADO")) == 1


def test_monto_distinto_manda_la_cita_a_revision_manual(client, pey, factory):
    cita = reservar_api(client).json()
    r = _webhook(client, pey.qrs[0]["id"], 7.5)
    assert r.status_code == 200 and r.json()["resultado"] == "revision_manual"
    assert client.get(f"/api/citas/{cita['codigo']}").json()["estado"] == "REVISION_MANUAL"
    with factory() as db:
        assert db.scalar(select(Cobro.estado)) == "monto_distinto"
        assert db.scalar(select(func.count()).select_from(Evento).where(Evento.tipo == "MONTO_DISTINTO")) == 1


def test_webhook_de_cobro_desconocido_responde_200_y_se_registra(client, factory):
    r = _webhook(client, "IDC-NO-EXISTE", 10.0)
    assert r.status_code == 200 and r.json()["resultado"] == "sin_cobro"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Evento).where(Evento.tipo == "WEBHOOK_SIN_COBRO")) == 1


def test_firma_invalida_o_vieja_se_rechaza(client, pey):
    reservar_api(client)
    cuerpo = evento_qr(pey.qrs[0]["id"], 10.0)
    raw, headers = firmar(cuerpo)
    headers["webhook-signature"] = "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    assert client.post("/webhooks/pey", content=raw, headers=headers).status_code == 401
    raw, headers = firmar(cuerpo, edad_seg=3600)
    assert client.post("/webhooks/pey", content=raw, headers=headers).status_code == 401
    assert client.post("/webhooks/pey", content=raw, headers={}).status_code == 401
    assert client.get(f"/api/citas/zzz").status_code == 404


def test_cuerpo_alterado_rompe_la_firma(client, pey):
    reservar_api(client)
    raw, headers = firmar(evento_qr(pey.qrs[0]["id"], 10.0))
    assert client.post("/webhooks/pey", content=raw.replace(b"10.0", b"1.0"), headers=headers).status_code == 401


def test_pago_por_push_se_concilia_por_transaction_id(client, pey, factory, settings):
    settings.push_habilitado = True
    r = reservar_api(client, canal="push", telefono="5512345678")
    assert r.status_code == 201, r.text
    tx = pey.pushes[0]["tx"]
    cuerpo = {
        "type": "codi.pn.payment_received", "amount": 10.0, "apiKeyId": "k", "concept": "x",
        "datePaid": 1, "numRef": "5", "transactionId": tx, "metadata": {},
    }
    raw, headers = firmar(cuerpo)
    res = client.post("/webhooks/pey", content=raw, headers=headers)
    assert res.json()["resultado"] == "confirmada"
    with factory() as db:
        assert db.scalar(select(Cita.estado)) == "CONFIRMADA"
        # el teléfono se envía a pey pero no se guarda en nuestra base
        assert "5512345678" not in " ".join(str(v) for v in db.execute(select(Cita.cliente_contacto, Cita.cliente_nombre)).first())


def test_push_deshabilitado_por_defecto(client):
    r = reservar_api(client, canal="push", telefono="5512345678")
    assert r.status_code == 422
