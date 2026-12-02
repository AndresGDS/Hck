from tests.conftest import ADMIN, evento_qr, firmar, reservar_api

H = {"X-Admin-Token": ADMIN}


def test_panel_exige_token(client, settings):
    assert client.get("/api/admin/citas").status_code == 401
    assert client.get("/api/admin/citas", headers={"X-Admin-Token": "mal"}).status_code == 401
    assert client.get("/api/admin/citas", headers=H).status_code == 200
    settings.admin_token = ""
    assert client.get("/api/admin/citas", headers=H).status_code == 503  # sin token configurado, cerrado


def test_acciones_del_dueno_respetan_la_maquina_de_estados(client, pey):
    cita = reservar_api(client).json()
    cod = cita["codigo"]
    assert client.post(f"/api/admin/citas/{cod}/completar", headers=H).status_code == 409  # aún sin pagar
    raw, headers = firmar(evento_qr(pey.qrs[0]["id"], 10.0))
    client.post("/webhooks/pey", content=raw, headers=headers)
    assert client.post(f"/api/admin/citas/{cod}/completar", headers=H).json()["estado"] == "COMPLETADA"
    assert client.post(f"/api/admin/citas/{cod}/cancelar", headers=H).status_code == 409
    eventos = client.get(f"/api/admin/citas/{cod}/eventos", headers=H).json()
    tipos = [e["tipo"] for e in eventos]
    assert "CITA_CREADA" in tipos and "ESTADO_CONFIRMADA" in tipos and "TRANSICION_INVALIDA" in tipos


def test_cancelar_libera_el_horario(client, pey):
    cod = reservar_api(client).json()["codigo"]
    reservar_api(client, contacto="b@x.mx")
    assert reservar_api(client, contacto="c@x.mx").status_code == 409
    assert client.post(f"/api/admin/citas/{cod}/cancelar", headers=H).json()["estado"] == "CANCELADA"
    assert reservar_api(client, contacto="c@x.mx").status_code == 201


def test_resumen_cuenta_anticipos_cobrados(client, pey):
    reservar_api(client)
    raw, headers = firmar(evento_qr(pey.qrs[0]["id"], 10.0))
    client.post("/webhooks/pey", content=raw, headers=headers)
    r = client.get("/api/admin/resumen", headers=H).json()
    assert r["anticipos_cobrados"] == "10.00" and r["por_estado"]["CONFIRMADA"] == 1
