"""Panel «Mi negocio»: el dueño cambia giro, textos, horario, servicios y lugares; el cliente lo ve al instante."""
import pytest
from sqlalchemy import select

from app.models import Negocio, Servicio
from app.servicios import negocio as svc
from tests.conftest import ADMIN, dia_habil, horario, reservar_api

H = {"X-Admin-Token": ADMIN}


def put(client, **cambios):
    return client.put("/api/admin/negocio", headers=H, json=cambios)


def test_el_cliente_ve_los_valores_iniciales(client, settings):
    n = client.get("/api/negocio").json()
    assert n["nombre"] == settings.negocio_nombre and n["etiqueta_servicio"] == "Servicio" and n["dias_abiertos"] == [0, 1, 2, 3, 4, 5]
    assert n["apertura"] == "10:00" and n["cierre"] == "19:00"


def test_editar_textos_se_refleja_de_inmediato_para_el_cliente(client):
    r = put(client, nombre="Consultorio Dra. Pérez", titulo="Agenda tu consulta", telefono="55 1234 5678", direccion="Calle 1, CDMX")
    assert r.status_code == 200
    n = client.get("/api/negocio").json()
    assert (n["nombre"], n["titulo"], n["telefono"], n["direccion"]) == ("Consultorio Dra. Pérez", "Agenda tu consulta", "55 1234 5678", "Calle 1, CDMX")


def test_plantilla_de_consultorio_cambia_etiquetas_y_agrega_servicios_una_sola_vez(client):
    r = client.post("/api/admin/negocio/plantilla", headers=H, json={"giro": "consultorio", "agregar_servicios": True}).json()
    n = r["negocio"]
    assert (n["giro"], n["etiqueta_servicio"], n["etiqueta_recurso"], n["etiqueta_cliente"]) == ("consultorio", "Consulta", "Consultorio", "Paciente")
    assert r["servicios_agregados"] == 3
    again = client.post("/api/admin/negocio/plantilla", headers=H, json={"giro": "consultorio", "agregar_servicios": True}).json()
    assert again["servicios_agregados"] == 0
    nombres = [s["nombre"] for s in client.get("/api/servicios").json()]
    assert "Consulta general" in nombres and "Corte" in nombres  # no borra lo que ya había
    assert client.post("/api/admin/negocio/plantilla", headers=H, json={"giro": "inexistente"}).status_code == 422


def test_plantilla_sin_servicios_solo_cambia_textos(client):
    r = client.post("/api/admin/negocio/plantilla", headers=H, json={"giro": "spa"}).json()
    assert r["servicios_agregados"] == 0 and r["negocio"]["etiqueta_recurso"] == "Cabina"
    assert len(client.get("/api/servicios").json()) == 4


def test_cambiar_el_horario_cambia_la_disponibilidad(client):
    dia = dia_habil().isoformat()
    antes = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": dia}).json()["horarios"]
    assert "10:00" in antes and "18:30" in antes
    assert put(client, apertura="12:00", cierre="14:00").status_code == 200
    despues = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": dia}).json()["horarios"]
    assert despues == ["12:00", "12:30", "13:00", "13:30"]
    assert reservar_api(client, inicio=horario(hora="16:00")).status_code == 422  # fuera del nuevo horario


def test_cerrar_un_dia_de_la_semana(client):
    dia = dia_habil()
    dias = [d for d in range(6) if d != dia.weekday()]
    assert put(client, dias_abiertos=dias).status_code == 200
    assert client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": dia.isoformat()}).json()["horarios"] == []
    assert reservar_api(client, inicio=horario(dia)).status_code == 422


@pytest.mark.parametrize("cuerpo", [
    {"apertura": "19:00", "cierre": "10:00"}, {"apertura": "25:00"}, {"dias_abiertos": []}, {"dias_abiertos": [9]},
    {"nombre": "x"}, {"giro": "marciano"}, {"min_anticipacion_min": 99999},
])
def test_datos_invalidos_se_rechazan_sin_cambiar_nada(client, cuerpo):
    assert put(client, **cuerpo).status_code == 422
    n = client.get("/api/negocio").json()
    assert n["apertura"] == "10:00" and n["cierre"] == "19:00" and n["dias_abiertos"] == [0, 1, 2, 3, 4, 5] and n["nombre"] != "x"


def test_intervalo_no_se_cambia_con_citas_futuras(client):
    assert reservar_api(client).status_code == 201
    r = put(client, slot_min=15)
    assert r.status_code == 409
    assert client.get("/api/negocio").json()["slot_min"] == 30


def test_intervalo_si_se_cambia_sin_citas_y_valida_valores(client):
    assert put(client, slot_min=17).status_code == 422
    assert put(client, slot_min=15).status_code == 200
    dia = dia_habil().isoformat()
    horas = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": dia}).json()["horarios"]
    assert "10:15" in horas


def test_servicios_crear_editar_y_precio_futuro(client):
    nuevo = client.post("/api/admin/servicios", headers=H, json={"nombre": "Consulta general", "duracion_min": 30, "precio": 500, "anticipo_pct": 30})
    assert nuevo.status_code == 201 and nuevo.json()["precio"] == "500.00"
    sid = nuevo.json()["id"]
    cita = reservar_api(client, servicio_id=sid, inicio=horario(hora="11:00")).json()
    assert cita["precio"] == "500.00" and cita["anticipo"] == "150.00"
    assert client.put(f"/api/admin/servicios/{sid}", headers=H, json={"precio": 600}).status_code == 200
    assert client.get(f"/api/citas/{cita['codigo']}").json()["precio"] == "500.00"  # la cita ya hecha conserva su precio
    otra = reservar_api(client, servicio_id=sid, inicio=horario(hora="12:00"), contacto="otro@x.mx").json()
    assert otra["precio"] == "600.00"


def test_servicios_validaciones_y_desactivar(client):
    base = {"nombre": "Algo", "duracion_min": 30, "precio": 100, "anticipo_pct": 50}
    for malo in ({"precio": 0.5}, {"anticipo_pct": 0}, {"duracion_min": 1}, {"nombre": "x"}):
        assert client.post("/api/admin/servicios", headers=H, json=base | malo).status_code == 422, malo
    assert client.post("/api/admin/servicios", headers=H, json={"nombre": "Incompleto"}).status_code == 422
    assert client.put("/api/admin/servicios/999", headers=H, json={"precio": 10}).status_code == 404
    assert client.put("/api/admin/servicios/1", headers=H, json={"activo": False}).status_code == 200
    assert "Corte" not in [s["nombre"] for s in client.get("/api/servicios").json()]
    for sid in (2, 3):
        client.put(f"/api/admin/servicios/{sid}", headers=H, json={"activo": False})
    assert client.put("/api/admin/servicios/4", headers=H, json={"activo": False}).status_code == 409  # debe quedar uno
    assert len(client.get("/api/admin/servicios", headers=H).json()) == 4  # el panel sí ve los inactivos


def test_un_lugar_mas_permite_otra_cita_al_mismo_horario(client):
    mismo = horario(hora="11:00")
    assert reservar_api(client, inicio=mismo, contacto="a@x.mx").status_code == 201
    assert reservar_api(client, inicio=mismo, contacto="b@x.mx").status_code == 201  # 2 sillas de la demo
    assert reservar_api(client, inicio=mismo, contacto="c@x.mx").status_code == 409
    r = client.post("/api/admin/recursos", headers=H, json={"nombre": "Silla 3"})
    assert r.status_code == 201
    assert reservar_api(client, inicio=mismo, contacto="c@x.mx").status_code == 201


def test_recursos_no_se_pueden_dejar_en_cero(client):
    assert client.put("/api/admin/recursos/1", headers=H, json={"activo": False}).status_code == 200
    assert client.put("/api/admin/recursos/2", headers=H, json={"activo": False}).status_code == 409
    assert client.put("/api/admin/recursos/2", headers=H, json={"nombre": "Consultorio A"}).json()["nombre"] == "Consultorio A"
    assert client.post("/api/admin/recursos", headers=H, json={"nombre": " "}).status_code == 422


def test_la_configuracion_la_ven_todas_las_instancias(client, factory, monkeypatch):
    """Otra instancia (u otra conexión) cambia la fila: esta debe enterarse tras la caché corta."""
    monkeypatch.setattr(svc, "_TTL", 0.0)
    client.get("/api/negocio")  # crea la fila
    with factory() as db:
        n = db.get(Negocio, 1)
        n.nombre = "Cambiado por otra instancia"
        db.commit()
    assert client.get("/api/negocio").json()["nombre"] == "Cambiado por otra instancia"


def test_exige_token_de_administrador(client):
    for m, ruta in [("get", "/api/admin/negocio"), ("put", "/api/admin/negocio"), ("post", "/api/admin/negocio/plantilla"),
                    ("get", "/api/admin/servicios"), ("post", "/api/admin/servicios"), ("get", "/api/admin/recursos"), ("post", "/api/admin/recursos")]:
        assert getattr(client, m)(ruta).status_code == 401, ruta
