"""Extraccion determinista de datos de reserva: lo que el codigo entiende sin depender del modelo."""
from datetime import date

import pytest

from app.ia import extraccion as ex

HOY = date(2026, 12, 2)  # miercoles
CAT = [(1, "Corte"), (2, "Barba"), (3, "Corte y barba"), (4, "Color")]


@pytest.mark.parametrize("texto,esperado", [
    ("el viernes", date(2026, 12, 4)),
    ("para el VIERNES por favor", date(2026, 12, 4)),
    ("mañana", date(2026, 12, 3)),
    ("pasado mañana", date(2026, 12, 4)),
    ("hoy", date(2026, 12, 2)),
    ("el miércoles", date(2026, 12, 9)),          # mismo dia de la semana = el proximo, no hoy
    ("el 4 de diciembre", date(2026, 12, 4)),
    ("el 3 de enero", date(2027, 1, 3)),          # ya paso este año: es el siguiente
    ("05/12", date(2026, 12, 5)),
    ("2026-12-09", date(2026, 12, 9)),
    ("a las 10 de la mañana", None),               # «de la mañana» es hora, no «mañana»
    ("31 de febrero", None),
    ("hola", None),
])
def test_fecha(texto, esperado):
    assert ex.fecha_en(texto, HOY) == esperado


@pytest.mark.parametrize("texto,esperado", [
    ("a las 4 de la tarde", "16:00"),
    ("A LAS 4 EN PUNTO", "16:00"),
    ("a las 10 de la mañana", "10:00"),
    ("a las 4 y media", "16:30"),
    ("16:00", "16:00"),
    ("10:30 am", "10:30"),
    ("4 pm", "16:00"),
    ("a las 12", "12:00"),
    ("a las 7 de la noche", "19:00"),
    ("mi cel es 5512345678", None),
    ("quiero un corte", None),
])
def test_hora(texto, esperado):
    assert ex.hora_en(texto) == esperado


@pytest.mark.parametrize("texto,esperado", [
    ("mi correo es example@gmail.com", "example@gmail.com"),
    ("mi cel es 5512345678", "5512345678"),
    ("55 1234 5678", "5512345678"),
    ("+52 55 1234 5678", "5512345678"),
    ("(55) 1234-5678", "5512345678"),
    ("55123456789", None),                          # 11 digitos: no se adivina
    ("son las 16:00", None),
])
def test_contacto(texto, esperado):
    assert ex.contacto_en(texto) == esperado


@pytest.mark.parametrize("texto,esperado", [
    ("soy pedrito, mi cel es 5512345678", "Pedrito"),
    ("Hola, soy Ana López (ana@x.mx), quiero corte", "Ana López"),
    ("me llamo juan pérez y mi correo es a@b.mx", "Juan Pérez"),
    ("mi nombre es María", "María"),
    ("soy yo", None),
    ("quiero un corte", None),
])
def test_nombre(texto, esperado):
    assert ex.nombre_en(texto) == esperado


@pytest.mark.parametrize("texto,esperado", [
    ("quiero un corte", 1),
    ("una barba por favor", 2),
    ("corte y barba", 3),
    ("la barba y el corte", 3),
    ("quiero color", 4),
    ("un masaje", None),
])
def test_servicio(texto, esperado):
    assert ex.servicio_en(texto, CAT) == esperado


def test_tu_conversacion_exacta_queda_completa_en_el_primer_mensaje():
    msgs = [{"rol": "usuario", "texto": "Quiero un corte el viernes a las 4 de la tarde, soy Pedrito, mi cel es 5512345678"}]
    d = ex.extraer(msgs, CAT, HOY)
    assert d.completo
    assert (d.servicio_id, d.fecha, d.hora, d.nombre, d.contacto) == (1, date(2026, 12, 4), "16:00", "Pedrito", "5512345678")


def test_lo_mas_reciente_reemplaza_y_los_datos_se_acumulan():
    msgs = [
        {"rol": "usuario", "texto": "quiero un corte el viernes"},
        {"rol": "asistente", "texto": "¿A qué hora?"},
        {"rol": "usuario", "texto": "mejor el sábado a las 11:00"},
    ]
    d = ex.extraer(msgs, CAT, HOY)
    assert d.fecha == date(2026, 12, 5) and d.hora == "11:00" and d.servicio_id == 1
    assert d.faltan() == ["el nombre", "el correo o celular"]


def test_nombre_suelto_solo_si_el_asistente_lo_acaba_de_pedir():
    base = {"rol": "usuario", "texto": "corte el viernes 4 pm, mi cel 5512345678"}
    pidio = [base, {"rol": "asistente", "texto": "¿Cuál es tu nombre?"}, {"rol": "usuario", "texto": "pedro"}]
    assert ex.extraer(pidio, CAT, HOY).nombre == "Pedro"
    no_pidio = [base, {"rol": "asistente", "texto": "Tengo listo tu corte."}, {"rol": "usuario", "texto": "precio"}]
    assert ex.extraer(no_pidio, CAT, HOY).nombre is None
    sin_sentido = [base, {"rol": "asistente", "texto": "¿Cómo te llamas?"}, {"rol": "usuario", "texto": "si"}]
    assert ex.extraer(sin_sentido, CAT, HOY).nombre is None


@pytest.mark.parametrize("texto,esperado", [("03:00", "03:00"), ("a las 03:00", "03:00"), ("4:00", "16:00"), ("09:30", "09:30")])
def test_hora_de_dos_digitos_se_respeta(texto, esperado):
    assert ex.hora_en(texto) == esperado
