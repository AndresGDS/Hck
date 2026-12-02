"""Reserva conversacional: la IA propone, el cliente confirma, el código calcula."""
import pytest

from app.ia.llm import ErrorLLM, LLMBase
from tests.conftest import dia_habil


class Guion(LLMBase):
    """LLM falso: reproduce turnos del modelo ya escritos (llamadas a herramientas o texto)."""

    def __init__(self, turnos):
        self.turnos = list(turnos)
        self.vistos = []

    def generar(self, *a, **k):
        raise ErrorLLM("no usado")

    def conversar(self, sistema, contenidos, herramientas, temperatura=0.2):
        self.vistos.append(contenidos)
        t = self.turnos.pop(0)
        if isinstance(t, Exception):
            raise t
        return {"role": "model", "parts": t if isinstance(t, list) else [{"text": t}]}


def llamada(_herr, **args):
    return [{"functionCall": {"name": _herr, "args": args}}]


@pytest.fixture()
def con_llm(client):
    def poner(*turnos):
        client.app.state.llm = Guion(turnos)
        return client.app.state.llm
    return poner


def chat(client, texto, previo=None):
    msgs = (previo or []) + [{"rol": "usuario", "texto": texto}]
    return client.post("/api/chat", json={"mensajes": msgs})


def test_sin_llm_el_chat_avisa_y_el_formulario_sigue(client):
    client.app.state.llm = None
    assert client.get("/api/chat/estado").json() == {"disponible": False}
    r = chat(client, "quiero una cita").json()
    assert r["no_disponible"] is True and r["propuesta"] is None


def test_flujo_completo_propone_sin_cobrar_y_el_boton_reserva(client, con_llm, pey):
    dia = dia_habil().isoformat()
    con_llm(
        llamada("consultar_servicios"),
        llamada("consultar_disponibilidad", servicio_id=1, fecha=dia),
        llamada("preparar_reserva", servicio_id=1, fecha=dia, hora="11:00", nombre="Ana López", contacto="ana@ejemplo.mx"),
        "Listo, ya quedó apartada y cobrada por $1.00",  # el modelo miente: el código lo reemplaza
    )
    r = chat(client, f"Hola, soy Ana López (ana@ejemplo.mx), quiero corte el {dia} a las 11:00").json()
    p = r["propuesta"]
    assert p["precio"] == "20.00" and p["anticipo"] == "10.00" and p["inicio"] == f"{dia}T11:00"
    assert "$20.00" in r["respuesta"] and "$10.00" in r["respuesta"] and "$1.00" not in r["respuesta"]
    assert pey.qrs == []  # hablar con la IA nunca genera cobro

    # El cobro solo ocurre por el endpoint normal, al pulsar el botón
    cita = client.post("/api/citas", json={k: p[k] for k in ("servicio_id", "inicio", "nombre", "contacto")}).json()
    assert cita["estado"] == "PENDIENTE_PAGO" and len(pey.qrs) == 1 and pey.qrs[0]["monto_cts"] == 1000


def test_cifras_inventadas_por_el_modelo_se_descartan(client, con_llm):
    con_llm("¡Tenemos 50% de descuento hoy por $5!")
    r = chat(client, "¿qué ofertas hay?").json()
    assert r["propuesta"] is None and "50" not in r["respuesta"] and "formulario" in r["respuesta"]


def test_texto_normal_sin_cifras_pasa(client, con_llm):
    con_llm("Con gusto. ¿Qué servicio te interesa y para qué día?")
    assert chat(client, "hola").json()["respuesta"].startswith("Con gusto")


def test_horario_ocupado_no_genera_propuesta(client, con_llm):
    dia = dia_habil().isoformat()
    con_llm(
        llamada("preparar_reserva", servicio_id=1, fecha=dia, hora="03:00", nombre="Ana", contacto="a@x.mx"),
        "Ese horario no está disponible. ¿Quieres otro?",
    )
    r = chat(client, f"a las 03:00 el {dia}").json()
    assert r["propuesta"] is None and "otro" in r["respuesta"]


def test_servicio_inexistente_y_argumentos_basura(client, con_llm):
    con_llm(llamada("consultar_disponibilidad", servicio_id=999, fecha="no-es-fecha"), llamada("preparar_reserva", servicio_id="x"), "No encontré ese servicio.")
    assert chat(client, "algo").status_code == 200


def test_llm_caido_degrada_con_gracia(client, con_llm):
    con_llm(ErrorLLM("timeout"))
    r = chat(client, "hola").json()
    assert r["no_disponible"] is True and "formulario" in r["respuesta"]


def test_el_modelo_no_puede_ciclar_para_siempre(client, con_llm):
    con_llm(*[llamada("consultar_servicios")] * 10)
    r = chat(client, "hola").json()
    assert r["propuesta"] is None and "formulario" in r["respuesta"]


def test_validacion_de_entrada(client, con_llm):
    con_llm("ok")
    assert client.post("/api/chat", json={"mensajes": []}).status_code == 422
    assert client.post("/api/chat", json={"mensajes": [{"rol": "sistema", "texto": "x"}]}).status_code == 422
    assert client.post("/api/chat", json={"mensajes": [{"rol": "usuario", "texto": "x" * 501}]}).status_code == 422
    assert client.post("/api/chat", json={"mensajes": [{"rol": "asistente", "texto": "hola"}]}).status_code == 422


def test_limite_por_minuto(client, con_llm, settings):
    con_llm(*["ok"] * 50)
    codigos = [chat(client, "hola").status_code for _ in range(settings.chat_max_por_minuto + 2)]
    assert codigos.count(200) == settings.chat_max_por_minuto and codigos[-1] == 429
