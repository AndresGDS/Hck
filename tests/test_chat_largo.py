"""El historial del chat debe sobrevivir a respuestas largas del asistente, y los recortes no parten palabras."""
from app.ia import reserva_chat
from tests.test_chat import chat, con_llm  # noqa: F401


def test_respuesta_larga_del_asistente_no_rompe_el_siguiente_mensaje(client, con_llm):
    con_llm("Claro, ¿qué día?")
    largo = "Horarios disponibles: " + ", ".join(f"{h:02d}:00" for h in range(10, 19)) * 8  # > 500 car.
    assert len(largo) > reserva_chat.MAX_CARACTERES
    previo = [{"rol": "usuario", "texto": "hola"}, {"rol": "asistente", "texto": largo}]
    r = chat(client, "el viernes", previo=previo)
    assert r.status_code == 200


def test_el_cliente_si_tiene_limite_estricto(client, con_llm):
    con_llm("ok")
    assert chat(client, "x" * (reserva_chat.MAX_CARACTERES + 1)).status_code == 422


def test_recorte_en_fin_de_frase_y_sin_partir_palabras():
    frase = "Tengo varias opciones para ti. "
    texto = frase * 40
    corto = reserva_chat._recortar(texto, 100)
    assert len(corto) <= 100 and corto.endswith(".")
    assert reserva_chat._recortar("hola", 100) == "hola"
    sin_cortes = reserva_chat._recortar("a" * 300, 100)
    assert sin_cortes.endswith("…") and len(sin_cortes) <= 101


def test_el_prompt_pide_preparar_la_reserva_sin_listar(factory, settings):
    from app.ia.llm import LLMBase

    visto = {}

    class Espia(LLMBase):
        def generar(self, *a, **k):
            raise NotImplementedError

        def conversar(self, sistema, contenidos, herramientas, temperatura=0.2):
            visto["s"] = sistema
            return {"role": "model", "parts": [{"text": "ok"}]}

    with factory() as db:
        reserva_chat.responder(db, settings, Espia(), [{"rol": "usuario", "texto": "hola"}])
    assert "NO listes horarios" in visto["s"] and "16:00" in visto["s"]
