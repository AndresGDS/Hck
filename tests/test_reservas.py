"""Agenda: validaciones, doble reserva, límites y fallos del proveedor de pagos."""
import threading
from datetime import datetime

from sqlalchemy import func, select

from app.models import Cita, Cobro, Ocupacion
from app.servicios import agenda
from tests.conftest import dia_habil, horario, reservar_api


def test_doble_reserva_misma_hora_ocupa_las_dos_sillas_y_luego_conflicto(client):
    assert reservar_api(client, contacto="a@x.mx").status_code == 201
    assert reservar_api(client, contacto="b@x.mx").status_code == 201
    r = reservar_api(client, contacto="c@x.mx")
    assert r.status_code == 409


def test_servicio_largo_bloquea_los_bloques_que_cruza(client):
    assert reservar_api(client, servicio_id=4, inicio=horario(hora="12:00"), contacto="a@x.mx").status_code == 201  # 90 min
    assert reservar_api(client, servicio_id=4, inicio=horario(hora="12:00"), contacto="b@x.mx").status_code == 201
    # 13:00 cae dentro de las dos reservas de 12:00-13:30
    assert reservar_api(client, servicio_id=1, inicio=horario(hora="13:00"), contacto="c@x.mx").status_code == 409
    assert reservar_api(client, servicio_id=1, inicio=horario(hora="13:30"), contacto="c@x.mx").status_code == 201


def test_reservas_simultaneas_solo_ganan_tantas_como_sillas(settings, factory, pey):
    resultados: list[str] = []
    lock = threading.Lock()
    inicio = datetime.fromisoformat(horario(hora="15:00"))

    def intento(i: int):
        with factory() as db:
            try:
                agenda.reservar(db, pey, settings, servicio_id=1, inicio=inicio, nombre="Concurrente", contacto=f"c{i}@x.mx")
                r = "ok"
            except agenda.ConflictoHorario:
                r = "conflicto"
            except Exception as exc:  # cualquier otro resultado es un fallo de la prueba
                r = f"error:{exc!r}"
        with lock:
            resultados.append(r)

    hilos = [threading.Thread(target=intento, args=(i,)) for i in range(8)]
    [h.start() for h in hilos]
    [h.join() for h in hilos]
    assert resultados.count("ok") == 2, resultados
    assert resultados.count("conflicto") == 6, resultados
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Ocupacion)) == 2
        assert db.scalar(select(func.count()).select_from(Cobro)) == 2


def test_validaciones_de_horario(client):
    assert reservar_api(client, inicio="2020-01-06T12:00").status_code == 422  # pasado
    assert reservar_api(client, inicio=horario(hora="12:10")).status_code == 422  # fuera de cuadrícula
    assert reservar_api(client, inicio=horario(hora="08:00")).status_code == 422  # antes de abrir
    assert reservar_api(client, inicio=horario(hora="18:30"), servicio_id=3).status_code == 422  # termina después del cierre
    d = dia_habil()
    while d.weekday() != 6:
        d = d.replace(day=d.day) if False else d.fromordinal(d.toordinal() + 1)
    assert reservar_api(client, inicio=f"{d.isoformat()}T12:00").status_code == 422  # domingo
    assert reservar_api(client, servicio_id=999).status_code == 422


def test_limite_de_reservas_pendientes_por_contacto(client):
    assert reservar_api(client, inicio=horario(hora="10:00")).status_code == 201
    assert reservar_api(client, inicio=horario(hora="11:00")).status_code == 201
    assert reservar_api(client, inicio=horario(hora="12:00")).status_code == 429


def test_si_pey_falla_no_queda_el_horario_apartado(client, pey, factory):
    pey.falla_crear = True
    r = reservar_api(client)
    assert r.status_code == 502
    assert "pey" not in r.json()["detail"].lower()
    with factory() as db:
        assert db.scalar(select(Cita.estado)) == "FALLIDA"
        assert db.scalar(select(func.count()).select_from(Ocupacion)) == 0
        assert db.scalar(select(func.count()).select_from(Cobro)) == 0
    pey.falla_crear = False
    assert reservar_api(client).status_code == 201  # el mismo horario sigue disponible


def test_disponibilidad_refleja_las_reservas(client):
    dia = dia_habil().isoformat()
    antes = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": dia}).json()["horarios"]
    assert "12:00" in antes and "10:00" in antes and "18:30" in antes and "19:00" not in antes
    reservar_api(client, contacto="a@x.mx")
    reservar_api(client, contacto="b@x.mx")
    despues = client.get("/api/disponibilidad", params={"servicio_id": 1, "fecha": dia}).json()["horarios"]
    assert "12:00" not in despues and "11:30" in despues


def test_anticipo_nunca_es_cero_ni_mayor_que_el_precio():
    from app.models import Servicio

    s = Servicio(nombre="x", duracion_min=30, precio_cts=50, anticipo_pct=10)
    assert agenda.calcular_precio(s, datetime.now()) == (50, 50)
    s = Servicio(nombre="x", duracion_min=30, precio_cts=10000, anticipo_pct=1)
    assert agenda.calcular_precio(s, datetime.now()) == (10000, 100)
    s = Servicio(nombre="x", duracion_min=30, precio_cts=2000, anticipo_pct=50)
    assert agenda.calcular_precio(s, datetime.now()) == (2000, 1000)
