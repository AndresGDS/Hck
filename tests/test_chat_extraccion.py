"""El chat arma la propuesta con codigo cuando el cliente ya dio todo, aunque el modelo sea torpe."""
from app.ia.llm import LLMBase
from tests.conftest import dia_habil
from tests.test_chat import chat, con_llm  # noqa: F401


def test_mensaje_completo_propone_sin_llamar_al_modelo(client, con_llm, pey):
    dia = dia_habil().isoformat()
    llm = con_llm()  # sin turnos: si el modelo se llamara, la prueba fallaria
    r = chat(client, f"Quiero un corte el {dia} a las 11:00, soy Pedrito, mi cel es 5512345678").json()
    p = r["propuesta"]
    assert p["inicio"] == f"{dia}T11:00" and p["nombre"] == "Pedrito" and p["contacto"] == "5512345678"
    assert p["precio"] == "20.00" and p["anticipo"] == "10.00"
    assert "$20.00" in r["respuesta"] and llm.vistos == [] and pey.qrs == []


def test_datos_en_varios_mensajes_tambien(client, con_llm):
    dia = dia_habil().isoformat()
    con_llm("¿A qué hora y a nombre de quién?")
    r1 = chat(client, f"quiero un corte el {dia}").json()
    assert r1["propuesta"] is None and "nombre" in r1["respuesta"]
    previo = [{"rol": "usuario", "texto": f"quiero un corte el {dia}"}, {"rol": "asistente", "texto": r1["respuesta"]}]
    r2 = chat(client, "a las 12:00, soy Ana, ana@ejemplo.mx", previo=previo).json()
    assert r2["propuesta"]["inicio"] == f"{dia}T12:00" and r2["propuesta"]["contacto"] == "ana@ejemplo.mx"


def test_horario_imposible_responde_con_horas_libres_sin_modelo(client, con_llm):
    dia = dia_habil().isoformat()
    con_llm()
    r = chat(client, f"corte el {dia} a las 03:00, soy Ana, ana@x.mx").json()
    assert r["propuesta"] is None and "no hay lugar" in r["respuesta"] and "10:00" in r["respuesta"]


def test_el_modelo_recibe_lo_que_ya_se_sabe_y_lo_que_falta(client):
    visto = {}

    class Espia(LLMBase):
        def generar(self, *a, **k):
            raise NotImplementedError

        def conversar(self, sistema, contenidos, herramientas, temperatura=0.2):
            visto["s"] = sistema
            return {"role": "model", "parts": [{"text": "¿Cómo te llamas?"}]}

    client.app.state.llm = Espia()
    dia = dia_habil().isoformat()
    chat(client, f"quiero un corte el {dia} a las 11:00")
    assert "El cliente ya dio: servicio = Corte (id 1)" in visto["s"] and f"día = {dia}" in visto["s"]
    assert "Falta: el nombre, el correo o celular" in visto["s"]
