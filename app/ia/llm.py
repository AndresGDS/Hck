"""Cliente de LLM (Gemini por REST). La IA redacta e interpreta; NUNCA calcula montos ni decide cobros."""
import base64
import json
import logging
import re
from abc import ABC, abstractmethod

import httpx

logger = logging.getLogger(__name__)


class ErrorLLM(RuntimeError):
    pass


class LLMBase(ABC):
    @abstractmethod
    def generar(self, sistema: str, prompt: str, temperatura: float = 0.3) -> str: ...


    def conversar(self, sistema: str, contenidos: list[dict], herramientas: list[dict], temperatura: float = 0.2) -> dict:
        """Un turno con herramientas. `contenidos` y el resultado usan el formato de Gemini: {"role", "parts": [...]}."""
        raise ErrorLLM("Este LLM no soporta herramientas.")

    def transcribir_audio(self, audio: bytes, mime_type: str = "audio/ogg") -> str:
        """Transcribe una nota de voz a texto literal. NUNCA ejecuta acciones ni cobra."""
        raise ErrorLLM("Este LLM no soporta transcripción de audio.")


class GeminiLLM(LLMBase):
    def __init__(self, api_key: str, modelo: str = "gemini-2.5-flash", timeout: float = 25.0) -> None:
        self._key = api_key
        self._modelo = modelo
        self._http = httpx.Client(timeout=timeout)

    def _url(self) -> str:
        return f"https://generativelanguage.googleapis.com/v1beta/models/{self._modelo}:generateContent"

    def _llamar(self, cuerpo: dict) -> dict:
        if not self._key:
            raise ErrorLLM("GEMINI_API_KEY no configurada.")
        try:
            r = self._http.post(self._url(), json=cuerpo, headers={"x-goog-api-key": self._key})
        except httpx.HTTPError as exc:
            raise ErrorLLM(f"Error de red con el LLM: {type(exc).__name__}") from exc
        if r.status_code >= 400:
            raise ErrorLLM(f"LLM respondió HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    def generar(self, sistema: str, prompt: str, temperatura: float = 0.3) -> str:
        data = self._llamar(
            {
                "systemInstruction": {"parts": [{"text": sistema}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": temperatura, "maxOutputTokens": 400},
            }
        )
        try:
            return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"]).strip()
        except (KeyError, IndexError) as exc:
            raise ErrorLLM("Respuesta vacía del LLM.") from exc

    def conversar(self, sistema: str, contenidos: list[dict], herramientas: list[dict], temperatura: float = 0.2) -> dict:
        data = self._llamar(
            {
                "systemInstruction": {"parts": [{"text": sistema}]},
                "contents": contenidos,
                "tools": [{"functionDeclarations": herramientas}],
                "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
                "generationConfig": {"temperature": temperatura, "maxOutputTokens": 500},
            }
        )
        try:
            contenido = data["candidates"][0]["content"]
            return {"role": "model", "parts": contenido["parts"]}
        except (KeyError, IndexError) as exc:
            raise ErrorLLM("Respuesta vacía del LLM.") from exc

    def transcribir_audio(self, audio: bytes, mime_type: str = "audio/ogg") -> str:
        if not audio or len(audio) > 5 * 1024 * 1024:
            raise ErrorLLM("Audio vacío o demasiado grande (máximo 5 MB).")
        data = self._llamar(
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    "Transcribe literalmente en español de México lo que dice este audio. "
                                    "Conserva números y teléfonos exactamente como se escuchan. "
                                    "Devuelve SOLO el texto transcrito, sin explicaciones ni comillas."
                                )
                            },
                            {"inlineData": {"mimeType": mime_type, "data": base64.b64encode(audio).decode("ascii")}},
                        ],
                    }
                ],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 250},
            }
        )
        try:
            texto = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"]).strip()
        except (KeyError, IndexError) as exc:
            raise ErrorLLM("Respuesta vacía del LLM al transcribir audio.") from exc
        if not texto:
            raise ErrorLLM("No se detectó voz en el audio.")
        return texto[:500]


def _minusculas(esquema):
    """Gemini usa tipos en mayúsculas ("OBJECT"); Ollama/JSON Schema los quiere en minúsculas."""
    if isinstance(esquema, dict):
        return {k: (v.lower() if k == "type" and isinstance(v, str) else _minusculas(v)) for k, v in esquema.items()}
    if isinstance(esquema, list):
        return [_minusculas(x) for x in esquema]
    return esquema


class OllamaLLM(LLMBase):
    """Modelo LOCAL vía Ollama (https://ollama.com): sin claves, sin enviar datos a terceros."""

    def __init__(self, url: str = "http://localhost:11434", modelo: str = "qwen2.5:7b-instruct", timeout: float = 90.0, transporte=None) -> None:
        self._url = url.rstrip("/")
        self._modelo = modelo
        self._http = httpx.Client(timeout=timeout, transport=transporte)

    def _chat(self, mensajes: list[dict], herramientas: list[dict] | None, temperatura: float) -> dict:
        cuerpo = {"model": self._modelo, "messages": mensajes, "stream": False, "options": {"temperature": temperatura, "num_predict": 500}}
        if herramientas:
            cuerpo["tools"] = [{"type": "function", "function": {"name": h["name"], "description": h["description"], "parameters": _minusculas(h["parameters"])}} for h in herramientas]
        try:
            r = self._http.post(f"{self._url}/api/chat", json=cuerpo)
        except httpx.HTTPError as exc:
            raise ErrorLLM(f"No se pudo contactar a Ollama en {self._url}: {type(exc).__name__}") from exc
        if r.status_code >= 400:
            raise ErrorLLM(f"Ollama respondió HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json()["message"]
        except (KeyError, ValueError) as exc:
            raise ErrorLLM("Respuesta inválida de Ollama.") from exc

    @staticmethod
    def _a_mensajes(sistema: str, contenidos: list[dict]) -> list[dict]:
        msgs = [{"role": "system", "content": sistema}]
        for c in contenidos:
            for parte in c["parts"]:
                if "text" in parte:
                    msgs.append({"role": "assistant" if c["role"] == "model" else "user", "content": parte["text"]})
                elif "functionCall" in parte:
                    fc = parte["functionCall"]
                    msgs.append({"role": "assistant", "content": "", "tool_calls": [{"function": {"name": fc["name"], "arguments": fc.get("args") or {}}}]})
                elif "functionResponse" in parte:
                    fr = parte["functionResponse"]
                    msgs.append({"role": "tool", "tool_name": fr["name"], "content": json.dumps(fr["response"], ensure_ascii=False)})
        return msgs

    def generar(self, sistema: str, prompt: str, temperatura: float = 0.3) -> str:
        texto = (self._chat([{"role": "system", "content": sistema}, {"role": "user", "content": prompt}], None, temperatura).get("content") or "").strip()
        if not texto:
            raise ErrorLLM("Respuesta vacía del LLM.")
        return texto

    def conversar(self, sistema: str, contenidos: list[dict], herramientas: list[dict], temperatura: float = 0.2) -> dict:
        msg = self._chat(self._a_mensajes(sistema, contenidos), herramientas, temperatura)
        partes = []
        if (msg.get("content") or "").strip():
            partes.append({"text": msg["content"]})
        for tc in msg.get("tool_calls") or []:
            f = tc.get("function", {})
            args = f.get("arguments") or {}
            if isinstance(args, str):  # algunos modelos devuelven el JSON como texto
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            partes.append({"functionCall": {"name": f.get("name", ""), "args": args}})
        if not partes:
            raise ErrorLLM("Respuesta vacía del LLM.")
        return {"role": "model", "parts": partes}


def crear_llm(settings) -> "LLMBase | None":
    """llm_proveedor: 'ollama' (local), 'gemini' (nube), 'ninguno', o 'auto' (Gemini si hay clave; si no, nada)."""
    prov = settings.llm_proveedor
    if prov == "ollama":
        return OllamaLLM(settings.ollama_url, settings.ollama_model, settings.ollama_timeout)
    if prov == "gemini" or (prov == "auto" and settings.gemini_api_key):
        return GeminiLLM(settings.gemini_api_key, settings.gemini_model, settings.llm_timeout) if settings.gemini_api_key else None
    return None


_NUM = re.compile(r"\d+(?:[.,]\d+)?")


def numeros_en(texto: str) -> set[str]:
    return {n.replace(",", ".") for n in _NUM.findall(texto)}


def texto_respeta_cifras(texto: str, permitidos: set[str]) -> bool:
    """Guardia anti-invención: todo número del texto generado debe venir de las cifras calculadas por el código."""
    return numeros_en(texto) <= {p.replace(",", ".") for p in permitidos}
