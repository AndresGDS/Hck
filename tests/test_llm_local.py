"""LLM local (Ollama): traducción de formato y selección de proveedor, sin red real."""
import json

import httpx

from app.config import Settings
from app.ia.llm import ErrorLLM, GeminiLLM, OllamaLLM, crear_llm
from app.ia.reserva_chat import HERRAMIENTAS
import pytest


def llm_con(respuesta, capturar=None, status=200):
    def manejador(req: httpx.Request):
        if capturar is not None:
            capturar.append(json.loads(req.content))
        return httpx.Response(status, json=respuesta)
    return OllamaLLM("http://ollama.local:11434", "m", transporte=httpx.MockTransport(manejador))


def test_herramientas_y_mensajes_se_traducen_al_formato_de_ollama():
    vistos = []
    llm = llm_con({"message": {"content": "", "tool_calls": [{"function": {"name": "consultar_servicios", "arguments": {}}}]}}, vistos)
    contenidos = [
        {"role": "user", "parts": [{"text": "hola"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "consultar_servicios", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "consultar_servicios", "response": {"servicios": [{"id": 1}]}}}]},
    ]
    turno = llm.conversar("sistema", contenidos, HERRAMIENTAS)
    assert turno == {"role": "model", "parts": [{"functionCall": {"name": "consultar_servicios", "args": {}}}]}
    cuerpo = vistos[0]
    assert cuerpo["stream"] is False and cuerpo["messages"][0] == {"role": "system", "content": "sistema"}
    assert cuerpo["messages"][2]["tool_calls"][0]["function"]["name"] == "consultar_servicios"
    assert cuerpo["messages"][3]["role"] == "tool" and json.loads(cuerpo["messages"][3]["content"]) == {"servicios": [{"id": 1}]}
    t = cuerpo["tools"][1]["function"]["parameters"]
    assert t["type"] == "object" and t["properties"]["servicio_id"]["type"] == "integer"


def test_texto_y_argumentos_como_cadena():
    llm = llm_con({"message": {"content": "listo", "tool_calls": [{"function": {"name": "x", "arguments": "{\"a\": 1}"}}]}})
    partes = llm.conversar("s", [{"role": "user", "parts": [{"text": "h"}]}], [])["parts"]
    assert partes[0] == {"text": "listo"} and partes[1]["functionCall"]["args"] == {"a": 1}


def test_generar_y_errores():
    assert llm_con({"message": {"content": " hola "}}).generar("s", "p") == "hola"
    with pytest.raises(ErrorLLM):
        llm_con({"message": {"content": ""}}).generar("s", "p")
    with pytest.raises(ErrorLLM):
        llm_con({"error": "model not found"}, status=404).generar("s", "p")

    def caido(req):
        raise httpx.ConnectError("sin servidor")
    with pytest.raises(ErrorLLM):
        OllamaLLM(transporte=httpx.MockTransport(caido)).generar("s", "p")


def test_proveedor_segun_configuracion():
    base = dict(pey_webhook_secret="x", pey_api_key="x", admin_token="x", _env_file=None)  # sin leer el .env local
    assert crear_llm(Settings(**base)) is None
    assert isinstance(crear_llm(Settings(**base, gemini_api_key="k")), GeminiLLM)
    assert isinstance(crear_llm(Settings(**base, llm_proveedor="ollama")), OllamaLLM)
    assert crear_llm(Settings(**base, llm_proveedor="ninguno", gemini_api_key="k")) is None
    assert crear_llm(Settings(**base, llm_proveedor="gemini")) is None  # sin clave no hay proveedor
