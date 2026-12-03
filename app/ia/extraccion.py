"""Extracción DETERMINISTA de los datos de una reserva a partir de lo que escribe el cliente.

Un modelo chico (3B) no es fiable para decidir cuándo llamar a una herramienta. Aquí el código lee el servicio, el
día, la hora, el nombre y el contacto con reglas; si ya están los cinco, arma la propuesta sin depender del modelo.
El modelo queda para la conversación abierta, y recibe lo que ya se sabe y lo que falta.

Todo es conservador: ante la duda no devuelve nada (y entonces decide el modelo). Una propuesta mal interpretada
tampoco cobra nada: el cliente la ve completa en pantalla y debe pulsar un botón.
"""
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

DIAS = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]
MESES = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
    "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dic": 12,
}
_LETRA = "A-Za-zÁÉÍÓÚÜÑáéíóúüñ"
_PARAR_NOMBRE = {
    "y", "mi", "para", "quiero", "quisiera", "el", "la", "un", "una", "con", "de", "correo", "cel", "celular",
    "telefono", "teléfono", "tel", "numero", "número", "email", "e-mail", "necesito", "busco", "me",
}
_NO_NOMBRE = {"yo", "nuevo", "nueva", "cliente", "yo,", "el", "la"}


def _norm(texto: str) -> str:
    """Minúsculas y sin acentos (la ñ también pierde su tilde: solo sirve para comparar)."""
    return "".join(c for c in unicodedata.normalize("NFD", texto.lower()) if unicodedata.category(c) != "Mn")


# ---------------------------------------------------------------- fecha
def fecha_en(texto: str, hoy: date) -> Optional[date]:
    t = _norm(texto)
    m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t)
    if m:
        anio = int(m.group(3)) if m.group(3) else hoy.year
        anio += 2000 if anio < 100 else 0
        return _fecha_valida(anio, int(m.group(2)), int(m.group(1)), hoy, con_anio=bool(m.group(3)))
    m = re.search(r"\b(\d{1,2})\s*(?:de\s+)?(" + "|".join(sorted(MESES, key=len, reverse=True)) + r")\b(?:\s+(?:de|del)\s+(20\d{2}))?", t)
    if m:
        anio = int(m.group(3)) if m.group(3) else hoy.year
        return _fecha_valida(anio, MESES[m.group(2)], int(m.group(1)), hoy, con_anio=bool(m.group(3)))
    if re.search(r"\bpasado manana\b", t):
        return hoy + timedelta(days=2)
    if re.search(r"(?<!la )\bmanana\b", t):  # "de la mañana" es hora, no "mañana"
        return hoy + timedelta(days=1)
    if re.search(r"\bhoy\b", t):
        return hoy
    for i, nombre in enumerate(DIAS):
        if re.search(r"\b" + nombre + r"s?\b", t):
            return hoy + timedelta(days=(i - hoy.weekday()) % 7 or 7)  # "el viernes" = el próximo, nunca hoy
    return None


def _fecha_valida(anio: int, mes: int, dia: int, hoy: date, con_anio: bool) -> Optional[date]:
    try:
        d = date(anio, mes, dia)
    except ValueError:
        return None
    if not con_anio and d < hoy:  # "el 3 de enero" dicho en diciembre
        try:
            d = date(anio + 1, mes, dia)
        except ValueError:
            return None
    return d


# ---------------------------------------------------------------- hora
def _ajustar_hora(h: int, minuto: int, marca: Optional[str], exacta: bool = False) -> Optional[str]:
    if marca in ("pm", "tarde", "noche"):
        h = h + 12 if h < 12 else h
    elif marca in ("am", "manana"):
        h = 0 if h == 12 else h
    elif not exacta and 1 <= h <= 7:  # sin marca, "a las 4" en una agenda de día es la tarde
        h += 12
    if not (0 <= h <= 23 and 0 <= minuto <= 59):
        return None
    return f"{h:02d}:{minuto:02d}"


def _marca_despues(t: str, fin: int) -> Optional[str]:
    m = re.match(r"\s*(?:(am|pm|a\.m\.?|p\.m\.?)|(?:de|por|en)\s+la\s+(manana|tarde|noche))", t[fin:fin + 30])
    if not m:
        return None
    if m.group(1):
        return "am" if m.group(1).startswith("a") else "pm"
    return m.group(2)


def hora_en(texto: str) -> Optional[str]:
    t = _norm(texto)
    m = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", t)
    if m:
        # «03:00» o «16:00» (dos digitos) se respetan tal cual; «4:00» suelto se asume de tarde.
        return _ajustar_hora(int(m.group(1)), int(m.group(2)), _marca_despues(t, m.end()), exacta=len(m.group(1)) == 2)
    m = re.search(r"\ba las? (\d{1,2})(?:\s+y\s+(media|cuarto))?(?:\s+en punto)?", t)
    if m:
        minuto = {"media": 30, "cuarto": 15}.get(m.group(2) or "", 0)
        return _ajustar_hora(int(m.group(1)), minuto, _marca_despues(t, m.end()))
    m = re.search(r"\b(\d{1,2})\s*(am|pm)\b", t)
    if m:
        return _ajustar_hora(int(m.group(1)), 0, m.group(2))
    return None


# ---------------------------------------------------------------- contacto y nombre
def contacto_en(texto: str) -> Optional[str]:
    m = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", texto)
    if m:
        return m.group(0)
    for cand in re.finditer(r"\d[\d\s().+-]{8,20}\d", texto):
        d = re.sub(r"\D", "", cand.group(0))
        if len(d) == 12 and d.startswith("52"):
            d = d[2:]
        elif len(d) == 13 and d.startswith("521"):
            d = d[3:]
        if len(d) == 10:
            return d
    return None


def nombre_en(texto: str) -> Optional[str]:
    m = re.search(
        r"(?:\bsoy\b|\bme llamo\b|\bmi nombre es\b|\ba nombre de\b)\s+([" + _LETRA + r"]+(?:\s+[" + _LETRA + r"]+){0,3})",
        texto, re.IGNORECASE,
    )
    if not m:
        return None
    palabras = []
    for w in m.group(1).split():
        if w.lower() in _PARAR_NOMBRE:
            break
        palabras.append(w)
    palabras = palabras[:3]
    if not palabras or palabras[0].lower() in _NO_NOMBRE or len(" ".join(palabras)) < 2:
        return None
    nombre = " ".join(palabras)
    return nombre.title() if nombre.islower() or nombre.isupper() else nombre


def _solo_nombre(texto: str) -> Optional[str]:
    """Respuesta de una a tres palabras con solo letras (el cliente contesta «¿cómo te llamas?» con su nombre)."""
    t = texto.strip().rstrip(".!")
    if re.fullmatch(r"[" + _LETRA + r"]{2,}(?:\s+[" + _LETRA + r"]{2,}){0,2}", t) and _norm(t) not in _NO_ES_NOMBRE:
        return t.title() if t.islower() or t.isupper() else t
    return None


_NO_ES_NOMBRE = {
    "si", "no", "ok", "vale", "listo", "confirmar", "confirmo", "gracias", "hola", "buenas", "claro", "cancelar",
    "adios", "perfecto", "bien", "de acuerdo", "esta bien", "por favor",
}


# ---------------------------------------------------------------- servicio
def servicio_en(texto: str, servicios: list[tuple[int, str]]) -> Optional[int]:
    t = _norm(texto)
    candidatos = []
    for sid, nombre in servicios:
        n = _norm(nombre).strip()
        partes = [p.strip() for p in n.split(" y ") if p.strip()]
        if re.search(r"\b" + re.escape(n) + r"s?\b", t):
            candidatos.append((len(partes), len(n), sid))
        elif len(partes) > 1 and all(re.search(r"\b" + re.escape(p) + r"s?\b", t) for p in partes):
            candidatos.append((len(partes), len(n), sid))
    return max(candidatos)[2] if candidatos else None


# ---------------------------------------------------------------- conjunto
@dataclass
class Datos:
    servicio_id: Optional[int] = None
    fecha: Optional[date] = None
    hora: Optional[str] = None
    nombre: Optional[str] = None
    contacto: Optional[str] = None

    @property
    def completo(self) -> bool:
        return not self.faltan()

    def faltan(self) -> list[str]:
        pares = [
            (self.servicio_id, "el servicio"), (self.fecha, "el día"), (self.hora, "la hora"),
            (self.nombre, "el nombre"), (self.contacto, "el correo o celular"),
        ]
        return [etiqueta for valor, etiqueta in pares if valor is None]


def extraer(mensajes: list[dict], servicios: list[tuple[int, str]], hoy: date) -> Datos:
    """Lee lo que escribió el CLIENTE (rol «usuario»), en orden: lo más reciente reemplaza a lo anterior."""
    d = Datos()
    previos = [m for m in mensajes if m.get("rol") == "usuario"]
    for m in previos:
        texto = str(m.get("texto", ""))
        d.servicio_id = servicio_en(texto, servicios) or d.servicio_id
        d.fecha = fecha_en(texto, hoy) or d.fecha
        d.hora = hora_en(texto) or d.hora
        d.nombre = nombre_en(texto) or d.nombre
        d.contacto = contacto_en(texto) or d.contacto
    # Solo falta el nombre, el asistente acaba de preguntarlo y el cliente contestó con una o dos palabras.
    if previos and d.nombre is None and d.faltan() == ["el nombre"] and mensajes and mensajes[-1].get("rol") == "usuario":
        anteriores = [m for m in mensajes[:-1] if m.get("rol") == "asistente"]
        if anteriores and re.search(r"nombre|llam", _norm(str(anteriores[-1].get("texto", "")))):
            solo = _solo_nombre(str(mensajes[-1].get("texto", "")))
            if solo:
                d.nombre = solo
    return d
