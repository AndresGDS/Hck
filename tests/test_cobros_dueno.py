"""El dueño cobra el saldo o un extra sobre una cita ya confirmada."""
from datetime import timedelta

from sqlalchemy import select

from app.models import Cobro, Evento, ahora_utc
from app.servicios import pagos
from tests.conftest import ADMIN, evento_qr, firmar, reservar_api

H = {"x-admin-token": ADMIN}


def _webhook(client, qr_id, monto):
    raw, headers = firmar(evento_qr(qr_id, monto))
    return client.post("/webhooks/pey", content=raw, headers=headers)


def _cita_confirmada(client, pey, **extra):
    c = reservar_api(client, **extra).json()
    _webhook(client, pey.qrs[-1]["id"], float(c["cobrado_ahora"]))
    return client.get(f"/api/citas/{c['codigo']}").json()


def _cobrar(client, codigo, **cuerpo):
    return client.post(f"/api/admin/citas/{codigo}/cobros", json=cuerpo, headers=H)


def test_requiere_token_de_administrador(client, pey):
    c = _cita_confirmada(client, pey)
    r = client.post(f"/api/admin/citas/{c['codigo']}/cobros", json={"tipo": "saldo"})
    assert r.status_code == 401 and len(pey.qrs) == 1


def test_saldo_cobra_lo_que_falta_y_cierra_la_cuenta(client, pey):
    c = _cita_confirmada(client, pey)  # precio 20.00, anticipo 10.00
    r = _cobrar(client, c["codigo"], tipo="saldo")
    assert r.status_code == 201, r.text
    cobro = r.json()
    assert cobro["monto"] == "10.00" and cobro["estado"] == "pendiente" and cobro["qr_url"]
    assert pey.qrs[-1]["monto_cts"] == 1000 and pey.qrs[-1]["exp"] >= 360
    assert _webhook(client, pey.qrs[-1]["id"], 10.0).json()["resultado"] == "saldo_pagado"
    adm = next(x for x in client.get("/api/admin/citas", headers=H).json() if x["codigo"] == c["codigo"])
    assert adm["estado"] == "CONFIRMADA" and adm["saldo_pendiente"] == "0.00" and adm["pagado"] == "20.00"
    assert adm["cobros_dueno"][0]["estado"] == "pagado"


def test_no_se_puede_cobrar_mas_que_el_saldo(client, pey):
    c = _cita_confirmada(client, pey)
    r = _cobrar(client, c["codigo"], tipo="saldo", monto=15)
    assert r.status_code == 422 and len(pey.qrs) == 1


def test_saldo_parcial_deja_el_resto_pendiente(client, pey):
    c = _cita_confirmada(client, pey)
    _cobrar(client, c["codigo"], tipo="saldo", monto=4)
    _webhook(client, pey.qrs[-1]["id"], 4.0)
    adm = next(x for x in client.get("/api/admin/citas", headers=H).json() if x["codigo"] == c["codigo"])
    assert adm["saldo_pendiente"] == "6.00"


def test_cita_pagada_por_completo_no_tiene_saldo(client, pey):
    c = _cita_confirmada(client, pey, pago="total")
    r = _cobrar(client, c["codigo"], tipo="saldo")
    assert r.status_code == 409 and len(pey.qrs) == 1


def test_extra_exige_monto_y_concepto(client, pey):
    c = _cita_confirmada(client, pey)
    assert _cobrar(client, c["codigo"], tipo="extra", concepto="tinte adicional").status_code == 422
    assert _cobrar(client, c["codigo"], tipo="extra", monto=35).status_code == 422
    r = _cobrar(client, c["codigo"], tipo="extra", monto=35, concepto="tinte adicional")
    assert r.status_code == 201 and pey.qrs[-1]["monto_cts"] == 3500 and "tinte adicional" in pey.qrs[-1]["concepto"]


def test_extra_no_reduce_el_saldo(client, pey):
    c = _cita_confirmada(client, pey)
    _cobrar(client, c["codigo"], tipo="extra", monto=35, concepto="tinte adicional")
    assert _webhook(client, pey.qrs[-1]["id"], 35.0).json()["resultado"] == "extra_pagado"
    adm = next(x for x in client.get("/api/admin/citas", headers=H).json() if x["codigo"] == c["codigo"])
    assert adm["saldo_pendiente"] == "10.00"


def test_solo_un_cobro_pendiente_por_cita(client, pey):
    c = _cita_confirmada(client, pey)
    assert _cobrar(client, c["codigo"], tipo="saldo").status_code == 201
    r = _cobrar(client, c["codigo"], tipo="extra", monto=5, concepto="producto")
    assert r.status_code == 409 and len(pey.qrs) == 2


def test_cita_sin_confirmar_no_se_cobra(client, pey):
    c = reservar_api(client).json()  # sigue pendiente de pago
    assert _cobrar(client, c["codigo"], tipo="saldo").status_code == 409


def test_tope_por_cobro(client, pey, settings):
    c = _cita_confirmada(client, pey)
    r = _cobrar(client, c["codigo"], tipo="extra", monto=settings.cobro_dueno_max_pesos + 1, concepto="algo grande")
    assert r.status_code == 422 and "tope" in r.json()["detail"].lower() and len(pey.qrs) == 1


def test_interruptor_pausa_cobros_y_reservas(client, pey):
    c = _cita_confirmada(client, pey)
    assert client.put("/api/admin/negocio", json={"cobros_pausados": True}, headers=H).status_code == 200
    assert _cobrar(client, c["codigo"], tipo="saldo").status_code == 503
    assert reservar_api(client, nombre="Otra Persona", contacto="otra@ejemplo.mx").status_code == 503
    assert client.get("/api/negocio").json()["cobros_pausados"] is True
    client.put("/api/admin/negocio", json={"cobros_pausados": False}, headers=H)
    assert _cobrar(client, c["codigo"], tipo="saldo").status_code == 201


def test_pagos_en_camino_se_concilian_aunque_los_cobros_esten_pausados(client, pey):
    c = _cita_confirmada(client, pey)
    _cobrar(client, c["codigo"], tipo="saldo")
    client.put("/api/admin/negocio", json={"cobros_pausados": True}, headers=H)
    assert _webhook(client, pey.qrs[-1]["id"], 10.0).json()["resultado"] == "saldo_pagado"


def test_monto_distinto_va_a_revision_y_no_salda(client, pey):
    c = _cita_confirmada(client, pey)
    _cobrar(client, c["codigo"], tipo="saldo")
    assert _webhook(client, pey.qrs[-1]["id"], 5.0).json()["resultado"] == "revision_manual"
    adm = next(x for x in client.get("/api/admin/citas", headers=H).json() if x["codigo"] == c["codigo"])
    assert adm["saldo_pendiente"] == "10.00" and adm["cobros_dueno"][0]["estado"] == "monto_distinto"


def test_segundo_pago_sobre_el_mismo_cobro_es_duplicado(client, pey, factory):
    c = _cita_confirmada(client, pey)
    _cobrar(client, c["codigo"], tipo="saldo")
    qr = pey.qrs[-1]["id"]
    _webhook(client, qr, 10.0)
    assert _webhook(client, qr, 10.0).json()["resultado"] == "pago_duplicado"
    with factory() as db:
        assert db.scalar(select(Evento.tipo).where(Evento.tipo == "PAGO_DUPLICADO")) == "PAGO_DUPLICADO"


def test_cancelar_libera_el_turno_y_un_pago_tardio_igual_se_registra(client, pey):
    c = _cita_confirmada(client, pey)
    cobro = _cobrar(client, c["codigo"], tipo="saldo").json()
    r = client.post(f"/api/admin/cobros/{cobro['id']}/cancelar", headers=H)
    assert r.json()["estado"] == "cancelado"
    assert _cobrar(client, c["codigo"], tipo="extra", monto=5, concepto="producto").status_code == 201
    # el cliente pagó el QR cancelado: el dinero llegó, se refleja
    assert _webhook(client, pey.qrs[1]["id"], 10.0).json()["resultado"] == "saldo_pagado"


def test_cobro_vencido_expira_y_libera_la_cita(client, pey, factory, settings):
    c = _cita_confirmada(client, pey)
    cobro = _cobrar(client, c["codigo"], tipo="saldo").json()
    with factory() as db:
        db.get(Cobro, cobro["id"]).expira_en = ahora_utc() - timedelta(seconds=settings.grace_seconds + 5)
        db.commit()
        assert pagos.expirar_cobros_dueno(db, settings, pey) == 1
    assert client.get(f"/api/admin/cobros/{cobro['id']}", headers=H).json()["estado"] == "expirado"
    assert _cobrar(client, c["codigo"], tipo="saldo").status_code == 201


def test_pago_en_camino_se_encuentra_antes_de_vencer(client, pey, factory, settings):
    from app.pey import TransaccionPey
    c = _cita_confirmada(client, pey)
    cobro = _cobrar(client, c["codigo"], tipo="saldo").json()
    pey.transacciones[pey.qrs[-1]["id"]] = [TransaccionPey("TX1", "PAID", 1000, 1_700_000_000)]
    with factory() as db:
        db.get(Cobro, cobro["id"]).expira_en = ahora_utc() - timedelta(minutes=5)
        db.commit()
        assert pagos.expirar_cobros_dueno(db, settings, pey) == 0
    assert client.get(f"/api/admin/cobros/{cobro['id']}", headers=H).json()["estado"] == "pagado"


def test_si_pey_falla_no_queda_un_cobro_fantasma(client, pey):
    c = _cita_confirmada(client, pey)
    pey.falla_crear = True
    assert _cobrar(client, c["codigo"], tipo="saldo").status_code == 502
    pey.falla_crear = False
    assert _cobrar(client, c["codigo"], tipo="saldo").status_code == 201


def test_push_usa_el_telefono_de_la_cita_o_el_indicado(client, pey):
    c = _cita_confirmada(client, pey, contacto="5512345678")
    r = _cobrar(client, c["codigo"], tipo="saldo", canal="push")
    assert r.status_code == 201 and pey.pushes[-1]["telefono"] == "5512345678" and r.json()["qr_url"] is None
    c2 = _cita_confirmada(client, pey, inicio=None or __import__("tests.conftest", fromlist=["horario"]).horario(hora="15:00"))
    assert _cobrar(client, c2["codigo"], tipo="saldo", canal="push").status_code == 422  # contacto es un correo
    assert _cobrar(client, c2["codigo"], tipo="saldo", canal="push", telefono="5599887766").status_code == 201


def test_qr_del_cobro_es_solo_para_el_dueno(client, pey):
    c = _cita_confirmada(client, pey)
    cobro = _cobrar(client, c["codigo"], tipo="saldo").json()
    assert client.get(cobro["qr_url"]).status_code == 401
    r = client.get(cobro["qr_url"], headers=H)
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg")


def test_el_anticipo_sigue_funcionando_y_la_vista_publica_no_se_mezcla(client, pey):
    c = _cita_confirmada(client, pey)
    _cobrar(client, c["codigo"], tipo="saldo")
    pub = client.get(f"/api/citas/{c['codigo']}").json()
    assert pub["estado"] == "CONFIRMADA" and pub["cobrado_ahora"] == "10.00" and "cobros_dueno" not in pub
    resumen = client.get("/api/admin/resumen", headers=H).json()
    assert resumen["anticipos_cobrados"] == "10.00" and resumen["saldos_y_extras_cobrados"] == "0.00"


# ------------------------------------------------------------------ cobros libres (sin cita)
def _libre(client, **cuerpo):
    return client.post("/api/admin/cobros-libres", json=cuerpo, headers=H)


def test_cobro_libre_por_qr_sin_cita(client, pey):
    r = _libre(client, monto=45, concepto="Shampoo")
    assert r.status_code == 201, r.text
    assert pey.qrs[-1]["monto_cts"] == 4500 and "Shampoo" in pey.qrs[-1]["concepto"]
    assert r.json()["tipo"] == "libre" and r.json()["qr_url"]
    assert _webhook(client, pey.qrs[-1]["id"], 45.0).json()["resultado"] == "libre_pagado"
    assert client.get(f"/api/admin/cobros/{r.json()['id']}", headers=H).json()["estado"] == "pagado"
    assert client.get("/api/admin/resumen", headers=H).json()["saldos_y_extras_cobrados"] == "45.00"


def test_cobro_libre_por_push_normaliza_el_telefono(client, pey):
    r = _libre(client, monto=45, canal="push", telefono="+52 (55) 6748-5873")
    assert r.status_code == 201 and pey.pushes[-1]["telefono"] == "5567485873" and r.json()["telefono"] == "5567485873"


def test_telefono_de_11_digitos_se_rechaza_y_no_se_adivina(client, pey):
    r = _libre(client, monto=45, canal="push", telefono="55674858738")
    assert r.status_code == 422 and not pey.pushes
    assert _libre(client, monto=45, canal="push").status_code == 422


def test_un_solo_cobro_libre_pendiente_por_telefono(client, pey):
    assert _libre(client, monto=45, canal="push", telefono="5567485873").status_code == 201
    assert _libre(client, monto=20, canal="push", telefono="55 6748 5873").status_code == 409 and len(pey.pushes) == 1
    assert _libre(client, monto=20, canal="push", telefono="5511111111").status_code == 201


def test_cobro_libre_respeta_tope_y_pausa(client, pey, settings):
    assert _libre(client, monto=settings.cobro_dueno_max_pesos + 1).status_code == 422
    client.put("/api/admin/negocio", json={"cobros_pausados": True}, headers=H)
    assert _libre(client, monto=10).status_code == 503 and not pey.qrs


def test_cobro_libre_vence_y_se_puede_anular(client, pey, factory, settings):
    k = _libre(client, monto=45, canal="push", telefono="5567485873").json()
    with factory() as db:
        db.get(Cobro, k["id"]).expira_en = ahora_utc() - timedelta(seconds=settings.grace_seconds + 5)
        db.commit()
        assert pagos.expirar_cobros_dueno(db, settings, pey) == 1
    k2 = _libre(client, monto=45).json()
    assert client.post(f"/api/admin/cobros/{k2['id']}/cancelar", headers=H).json()["estado"] == "cancelado"


def test_lista_de_cobros_libres_recientes(client, pey):
    _libre(client, monto=10, concepto="A"); _libre(client, monto=20, concepto="B")
    lista = client.get("/api/admin/cobros-libres", headers=H).json()
    assert [x["concepto"] for x in lista] == ["B", "A"]
