"""Regresion: mientras el modelo piensa NO se debe retener el candado de escritura de SQLite.

Con un modelo local lento, una transaccion abierta durante la llamada al LLM bloqueaba reservas, pagos y las
tareas de fondo ("database is locked"). Aqui el LLM falso intenta tomar el candado desde otra conexion.
"""
import os
import sqlite3

import pytest

from app.ia import asistente_dueno, reserva_chat
from app.ia.llm import LLMBase
from app.servicios import promociones
from scripts.generar_historial import generar
from tests.conftest import dia_habil

pytestmark = pytest.mark.skipif(bool(os.environ.get("TEST_DATABASE_URL")), reason="solo aplica a SQLite")


class Vigilante(LLMBase):
    """En cada llamada intenta BEGIN IMMEDIATE desde otra conexion; si el candado esta retenido, falla."""

    def __init__(self, ruta, turnos=None):
        self.ruta, self.turnos, self.bloqueos, self.llamadas = ruta, list(turnos or []), 0, 0

    def _probar(self):
        self.llamadas += 1
        con = sqlite3.connect(self.ruta, timeout=0.3, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
        except sqlite3.OperationalError:
            self.bloqueos += 1
        finally:
            con.close()

    def generar(self, sistema, prompt, temperatura=0.3):
        self._probar()
        return prompt.split("Texto base:\n", 1)[1].split("\n\nReescríbelo.", 1)[0]

    def conversar(self, sistema, contenidos, herramientas, temperatura=0.2):
        self._probar()
        t = self.turnos.pop(0)
        return {"role": "model", "parts": t if isinstance(t, list) else [{"text": t}]}


def _ruta(settings):
    return settings.database_url.replace("sqlite:///", "")


def test_chat_de_reservas_no_retiene_el_candado(factory, settings):
    dia = dia_habil().isoformat()
    llm = Vigilante(_ruta(settings), [
        [{"functionCall": {"name": "consultar_disponibilidad", "args": {"servicio_id": 1, "fecha": dia}}}],
        "Hay lugar, ¿a qué hora?",
    ])
    with factory() as db:
        r = reserva_chat.responder(db, settings, llm, [{"rol": "usuario", "texto": "quiero un corte"}])
    assert llm.llamadas == 2 and llm.bloqueos == 0
    assert r["respuesta"]


def test_el_prompt_lleva_catalogo_y_calendario(factory, settings):
    visto = {}

    class Espia(Vigilante):
        def conversar(self, sistema, contenidos, herramientas, temperatura=0.2):
            visto["sistema"] = sistema
            return super().conversar(sistema, contenidos, herramientas, temperatura)

    llm = Espia(_ruta(settings), ["ok"])
    with factory() as db:
        reserva_chat.responder(db, settings, llm, [{"rol": "usuario", "texto": "hola"}])
    s = visto["sistema"]
    assert "id 1 = Corte" in s and "viernes" in s and "(hoy)" in s


def test_asistente_del_dueno_no_retiene_el_candado(factory, settings):
    with factory() as db:
        generar(db, settings, semanas=settings.promo_semanas_historial)
    llm = Vigilante(_ruta(settings), [
        [{"functionCall": {"name": "resumen_mes", "args": {}}}],
        "Listo.",
    ])
    nombre = next(iter(asistente_dueno.DESCRIPCIONES))
    llm.turnos[0] = [{"functionCall": {"name": nombre, "args": {}}}]
    with factory() as db:
        asistente_dueno.responder(db, settings, llm, "como voy")
    assert llm.llamadas == 2 and llm.bloqueos == 0


def test_generar_promociones_no_retiene_el_candado_al_redactar(factory, settings):
    with factory() as db:
        generar(db, settings, semanas=settings.promo_semanas_historial)
    llm = Vigilante(_ruta(settings))
    with factory() as db:
        creadas, _ = promociones.generar_sugerencias(db, settings, llm)
    assert creadas and llm.llamadas == len(creadas)
    assert llm.bloqueos == 0
