"""Promociones sugeridas: el sistema sugiere, el dueño decide, y las reservas nunca esperan."""
from datetime import datetime

import pytest
from sqlalchemy import func, select

from app.ia.llm import LLMBase
from app.models import Cita, Cobro, Promocion
from app.servicios import promociones
from scripts.generar_historial import generar
from tests.conftest import ADMIN, reservar_api

H = {"X-Admin-Token": ADMIN}


class LLMFalso(LLMBase):
    def __init__(self, fn):
        self.fn = fn
        self.llamadas = 0

    def generar(self, sistema, prompt, temperatura=0.3):
        self.llamadas += 1
        base = prompt.split("Texto base:\n", 1)[1].split("\n\nReescríbelo.", 1)[0]
        return self.fn(base)


@pytest.fixture()
def historial(factory, settings):
    with factory() as db:
        assert generar(db, settings, semanas=settings.promo_semanas_historial) > 100


def _sugerir(client):
    r = client.post("/api/admin/promociones/generar", headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def test_sin_historial_no_se_sugiere_nada(client):
    r = _sugerir(client)
    assert r["creadas"] == [] and "historial" in r["aviso"].lower()


def test_con_historial_se_sugieren_franjas_flojas_con_topes(client, historial, settings):
    r = _sugerir(client)
    promos = r["creadas"]
    assert 1 <= len(promos) <= settings.promo_max_sugerencias
    for p in promos:
        assert p["estado"] == "SUGERIDA"
        assert 5 <= p["descuento_pct"] <= settings.promo_descuento_max_pct
        assert p["ocupacion_esperada_pct"] <= settings.promo_umbral_ocupacion * 100
        assert p["hora_fin"] > p["hora_inicio"] and "10:00" <= p["hora_inicio"] and p["hora_fin"] <= "19:00"
        assert "ejemplo" in p["motivo"].lower()  # el historial es sintético y se declara
        assert p["datos_sinteticos"] is True
    # La curva ficticia es floja martes y miércoles por la mañana: ahí deben caer las sugerencias
    assert any(p["dia"] in ("martes", "miércoles") for p in promos)


def test_una_sugerencia_no_cambia_precios_ni_frena_reservas(client, historial, factory):
    p = _sugerir(client)["creadas"][0]
    disp = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": p["fecha"]}).json()
    en_ventana = [d for d in disp["detalle"] if p["hora_inicio"] <= d["hora"] < p["hora_fin"]]
    assert en_ventana and all(d["descuento_pct"] == 0 and d["precio"] == "20.00" for d in en_ventana)
    r = reservar_api(client, inicio=f"{p['fecha']}T{p['hora_inicio']}")
    assert r.status_code == 201 and r.json()["precio"] == "20.00" and r.json()["descuento"] is None


def test_al_aceptar_se_aplica_el_descuento_y_el_cobro_lo_refleja(client, historial, factory, pey):
    p = _sugerir(client)["creadas"][0]
    r = client.post(f"/api/admin/promociones/{p['id']}/aceptar", headers=H, json={"descuento_pct": 10})
    assert r.status_code == 200 and r.json()["estado"] == "ACTIVA" and r.json()["descuento_pct"] == 10
    disp = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": p["fecha"]}).json()
    d = next(x for x in disp["detalle"] if x["hora"] == p["hora_inicio"])
    assert d["descuento_pct"] == 10 and d["precio"] == "18.00" and d["anticipo"] == "9.00"
    fuera = [x for x in disp["detalle"] if x["hora"] >= p["hora_fin"]]
    assert fuera and all(x["descuento_pct"] == 0 for x in fuera)

    cita = reservar_api(client, inicio=f"{p['fecha']}T{p['hora_inicio']}").json()
    assert cita["precio"] == "18.00" and cita["anticipo"] == "9.00" and cita["descuento"] == "2.00"
    assert pey.qrs[-1]["monto_cts"] == 900  # el QR se genera con el monto ya descontado
    with factory() as db:
        c = db.scalar(select(Cita).where(Cita.codigo == cita["codigo"]))
        assert c.promo_id == p["id"] and c.descuento_cts == 200
        assert db.scalar(select(Cobro.monto_cts).where(Cobro.cita_id == c.id)) == 900


def test_descuento_editado_no_puede_pasar_el_tope(client, historial, settings):
    p = _sugerir(client)["creadas"][0]
    r = client.post(f"/api/admin/promociones/{p['id']}/aceptar", headers=H, json={"descuento_pct": settings.promo_descuento_max_pct + 1})
    assert r.status_code == 422
    assert client.post(f"/api/admin/promociones/{p['id']}/aceptar", headers=H, json={"descuento_pct": 0}).status_code == 422
    # sigue pendiente y se puede aceptar bien
    assert client.post(f"/api/admin/promociones/{p['id']}/aceptar", headers=H).json()["estado"] == "ACTIVA"
    # y no se puede decidir dos veces
    assert client.post(f"/api/admin/promociones/{p['id']}/aceptar", headers=H).status_code == 409
    assert client.post(f"/api/admin/promociones/{p['id']}/rechazar", headers=H).status_code == 409


def test_rechazada_no_aplica_y_no_se_vuelve_a_sugerir(client, historial):
    primeras = _sugerir(client)["creadas"]
    p = primeras[0]
    assert client.post(f"/api/admin/promociones/{p['id']}/rechazar", headers=H).json()["estado"] == "RECHAZADA"
    disp = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": p["fecha"]}).json()
    assert all(d["descuento_pct"] == 0 for d in disp["detalle"])
    nuevas = _sugerir(client)["creadas"]
    for n in nuevas:
        assert not (n["dia"] == p["dia"] and n["hora_inicio"] < p["hora_fin"] and p["hora_inicio"] < n["hora_fin"])


def test_generar_dos_veces_no_duplica_franjas(client, historial, factory):
    _sugerir(client)
    segunda = _sugerir(client)
    with factory() as db:
        todas = list(db.scalars(select(Promocion)))
    for i, a in enumerate(todas):
        for b in todas[i + 1:]:
            assert not (a.fecha == b.fecha and a.hora_inicio < b.hora_fin and b.hora_inicio < a.hora_fin)
    assert isinstance(segunda["creadas"], list)


def test_desactivar_conserva_el_precio_de_las_citas_ya_hechas(client, historial):
    p = _sugerir(client)["creadas"][0]
    client.post(f"/api/admin/promociones/{p['id']}/aceptar", headers=H)
    cita = reservar_api(client, inicio=f"{p['fecha']}T{p['hora_inicio']}", contacto="a@x.mx").json()
    assert client.post(f"/api/admin/promociones/{p['id']}/desactivar", headers=H).json()["estado"] == "RECHAZADA"
    assert client.get(f"/api/citas/{cita['codigo']}").json()["descuento"] is not None
    nueva = reservar_api(client, inicio=f"{p['fecha']}T{p['hora_inicio']}", contacto="b@x.mx").json()
    assert nueva["precio"] == "20.00"


def test_llm_redacta_pero_no_puede_inventar_cifras(factory, settings, historial):
    ok = LLMFalso(lambda base: base + " Buena oportunidad.")
    with factory() as db:
        creadas, _ = promociones.generar_sugerencias(db, settings, ok)
    assert creadas and all(p.origen == "reglas+llm" for p in creadas) and ok.llamadas == len(creadas)

    with factory() as db:
        db.query(Promocion).delete()
        db.commit()
        malo = LLMFalso(lambda base: base + " Podrías ganar 5000 pesos más.")
        creadas, _ = promociones.generar_sugerencias(db, settings, malo)
    assert creadas and all(p.origen == "reglas" and "5000" not in p.motivo for p in creadas)


def test_llm_caido_no_impide_sugerir(factory, settings, historial):
    from app.ia.llm import ErrorLLM

    class Caido(LLMBase):
        def generar(self, *a, **k):
            raise ErrorLLM("sin red")

    with factory() as db:
        creadas, _ = promociones.generar_sugerencias(db, settings, Caido())
    assert creadas and all(p.origen == "reglas" for p in creadas)


def test_endpoints_de_promociones_exigen_token(client):
    for metodo, ruta in [("get", "/api/admin/promociones"), ("post", "/api/admin/promociones/generar"),
                         ("post", "/api/admin/promociones/1/aceptar"), ("get", "/api/admin/pronostico")]:
        assert getattr(client, metodo)(ruta).status_code == 401


def test_pronostico_para_el_mapa_de_calor(client, historial, settings):
    r = client.get("/api/admin/pronostico", headers=H).json()
    assert r["suficiente"] is True and r["pct_sinteticas"] == 100
    assert len(r["dias"]) == 6 and len(r["horas"]) == 18 and len(r["valores"]) == 18 and len(r["valores"][0]) == 6
    manana_martes = r["valores"][r["horas"].index("11:00")][r["dias"].index("martes")]
    tarde_viernes = r["valores"][r["horas"].index("16:00")][r["dias"].index("viernes")]
    assert manana_martes < 35 < 60 < tarde_viernes


def test_llm_que_omite_las_cifras_tambien_se_descarta(factory, settings, historial):
    vago = LLMFalso(lambda base: "Conviene hacer una promoción en ese horario, vale la pena intentarlo.")
    with factory() as db:
        creadas, _ = promociones.generar_sugerencias(db, settings, vago)
    assert creadas and all(p.origen == "reglas" and "%" in p.motivo for p in creadas)


def test_el_historial_sintetico_no_ensucia_los_kpis_del_panel(client, historial):
    r = client.get("/api/admin/resumen", headers=H).json()
    assert r["por_estado"] == {} and r["anticipos_cobrados"] == "0.00"
    assert client.get("/api/admin/citas", headers=H).json() == []
