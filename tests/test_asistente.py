"""Asistente del dueño: solo lectura, cifras del código, tablas como fuente."""
import pytest
from sqlalchemy import func, select

from app.ia.llm import ErrorLLM
from app.models import Cita, Promocion
from scripts.generar_historial import generar
from tests.conftest import ADMIN, reservar_api
from tests.test_chat import Guion, llamada

H = {"X-Admin-Token": ADMIN}


@pytest.fixture()
def historial(factory, settings):
    with factory() as db:
        generar(db, settings, semanas=8)


def preguntar(client, texto):
    return client.post("/api/admin/asistente", headers=H, json={"pregunta": texto})


def test_consultas_rapidas_funcionan_sin_ia(client, historial):
    cat = client.get("/api/admin/consultas", headers=H).json()
    assert {c["nombre"] for c in cat["consultas"]} == {"resumen_periodo", "no_shows", "horas_pico", "servicios_top", "efecto_promociones"}
    for c in cat["consultas"]:
        r = client.get(f"/api/admin/consultas/{c['nombre']}", headers=H)
        assert r.status_code == 200 and r.json()["columnas"], c
    assert client.get("/api/admin/consultas/borrar_todo", headers=H).status_code == 404


def test_horas_pico_refleja_la_curva(client, historial):
    t = client.get("/api/admin/consultas/horas_pico", headers=H).json()
    pico = [f[1] for f in t["filas"] if f[0] == "Más ocupado"]
    flojo = [f[1] for f in t["filas"] if f[0] == "Más flojo"]
    assert all(x.startswith(("viernes", "sábado")) for x in pico)
    assert any(x.startswith(("martes", "miércoles")) for x in flojo)
    assert t["pct_sinteticas"] == 100


def test_no_shows_calcula_tasa_con_sql(client, historial, factory):
    t = client.get("/api/admin/consultas/no_shows?dias=56", headers=H).json()
    total = t["filas"][-1]
    with factory() as db:
        ns = db.scalar(select(func.count()).select_from(Cita).where(Cita.estado == "NO_SHOW"))
        todas = db.scalar(select(func.count()).select_from(Cita).where(Cita.estado.in_(("NO_SHOW", "COMPLETADA"))))
    assert 0 < total[2] <= ns and total[1] <= todas and total[3] == f"{round(100 * total[2] / total[1])}%"


def test_la_ia_elige_la_consulta_y_redacta_con_cifras_reales(client, historial):
    tabla = client.get("/api/admin/consultas/no_shows?dias=60", headers=H).json()
    tasa = tabla["filas"][-1][3].rstrip("%")
    client.app.state.llm = Guion([llamada("no_shows", dias=60), f"La tasa de inasistencia es de {tasa}% en los últimos 60 días."])
    r = preguntar(client, "¿cuántos no llegan?").json()
    assert f"{tasa}%" in r["respuesta"] and r["tablas"][0]["titulo"].startswith("Inasistencias")
    assert "historial de ejemplo" in r["respuesta"]  # los datos sintéticos se declaran siempre


def test_cifra_inventada_se_descarta_y_quedan_las_tablas(client, historial):
    client.app.state.llm = Guion([llamada("resumen_periodo", dias=30), "Ganaste 987654 pesos este mes."])
    r = preguntar(client, "¿cuánto gané?").json()
    assert "987654" not in r["respuesta"] and r["tablas"] and r["respuesta"].startswith("Estos son los datos de la consulta.")


def test_es_solo_lectura_aunque_el_modelo_lo_intente(client, historial, factory):
    antes = _huella(factory)
    client.app.state.llm = Guion([llamada("cancelar_todas_las_citas"), llamada("rechazar_promocion", id=1), "Eso lo haces tú desde el panel."])
    r = preguntar(client, "cancela todo").json()
    assert r["tablas"] == [] and _huella(factory) == antes


def _huella(factory):
    with factory() as db:
        return (db.scalar(select(func.count()).select_from(Cita)), db.scalar(select(func.count()).select_from(Promocion)),
                tuple(db.scalars(select(Cita.estado).order_by(Cita.id)).all())[:50])


def test_sin_ia_o_con_ia_caida_degrada(client, historial):
    client.app.state.llm = None
    assert preguntar(client, "hola").json()["no_disponible"] is True
    client.app.state.llm = Guion([ErrorLLM("timeout")])
    assert preguntar(client, "hola").json()["no_disponible"] is True


def test_exige_token(client):
    assert client.post("/api/admin/asistente", json={"pregunta": "hola"}).status_code == 401
    assert client.get("/api/admin/consultas").status_code == 401


def test_efecto_de_promociones_cuenta_citas_con_descuento(client, historial):
    p = client.post("/api/admin/promociones/generar", headers=H).json()["creadas"][0]
    client.post(f"/api/admin/promociones/{p['id']}/aceptar", headers=H, json={"descuento_pct": 10})
    reservar_api(client, inicio=f"{p['fecha']}T{p['hora_inicio']}")
    f = client.get("/api/admin/consultas/efecto_promociones", headers=H).json()["filas"]
    assert f[0][1] == "10%" and f[0][2] == 1 and f[0][3] == "2.00"


def test_resumen_cuenta_citas_proximas_y_cobros_libres_pagados(client, pey):
    from tests.conftest import evento_qr, firmar

    # 1) Cita futura pagada hoy
    r = reservar_api(client, contacto="5512345678")
    assert r.status_code == 201
    qr1 = pey.qrs[-1]
    raw1, hdr1 = firmar(evento_qr(qr1["id"], qr1["monto_cts"] / 100))
    assert client.post("/webhooks/pey", content=raw1, headers=hdr1).status_code == 200

    # 2) Cobro libre pagado hoy
    r2 = client.post("/api/admin/cobros-libres", headers=H, json={"monto": 15.0, "concepto": "Shampoo", "canal": "qr"})
    assert r2.status_code == 201
    qr2 = pey.qrs[-1]
    raw2, hdr2 = firmar(evento_qr(qr2["id"], 15.0))
    assert client.post("/webhooks/pey", content=raw2, headers=hdr2).status_code == 200

    res = client.get("/api/admin/consultas/resumen_periodo", headers=H).json()
    mapa = dict(res["filas"])
    assert mapa["Citas próximas confirmadas"] == 1
    assert float(mapa["Cobrado por CoDi ($)"]) == pytest.approx((qr1["monto_cts"] / 100) + 15.0)
