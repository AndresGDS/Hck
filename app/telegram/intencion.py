"""Interpreta, SIN modelo de lenguaje, las órdenes de cobro escritas por el dueño.

«cobra $45 al 5567485873», «cobra el saldo a María», «cobra 350 a María por el tinte», «cobra 45».
Es determinista a propósito: lo que el dueño ve en la confirmación sale de aquí y de la base de datos, nunca de un modelo.
"""
import re
import unicodedata
from dataclasses import dataclass


def sin_acentos(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


@dataclass
class OrdenCobro:
    monto_cts: int | None = None
    telefono_crudo: str | None = None  # lo que parece un teléfono (puede ser inválido)
    nombre: str | None = None
    concepto: str = ""
    saldo: bool = False
    pide_push: bool = False


_IMPERATIVO = re.compile(
    r"\b(cobra|cobrar|cobrale|cobrarle|cobrame|cobranos|manda(?:le)? (?:un )?cobro|genera(?:le)? (?:un )?cobro|haz(?:le)? (?:un )?cobro|crea(?:le)? (?:un )?cobro|pidele)\b"
)
_TEL = re.compile(r"\+?\d[\d\s\-().]{8,}\d")
_MONTO = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(?:[.,](\d{1,2}))?(?![\d])")
_PUSH = re.compile(r"\b(push|notificacion|celular|cel|movil|telefono|al numero|numero)\b")
_CONFIRMA = re.compile(r"^(confirmar|confirmo|confirmado|si|dale|ok|okay|va|listo|adelante)[.!\s]*$")
_CANCELA = re.compile(r"^(cancelar|cancela|cancelo|no|nel|olvidalo|mejor no)[.!\s]*$")
_HOY = re.compile(r"^(/hoy|que hay hoy|agenda de hoy|citas de hoy|mi agenda|agenda)[?.!\s]*$")
_PAUSA = re.compile(r"^(/pausar|pausa(?:r)?(?: los)? cobros|pausa(?:r)?)[.!\s]*$")


def quitar_llamado(texto: str, nombre: str) -> str:
    """Quita el nombre del asistente al inicio: «Aparta, cobra...», «hola Aparta cobra...»."""
    patron = rf"^\s*(?:(?:hola|oye|ey|hey)[,\s]+)?{re.escape(sin_acentos(nombre).lower())}\b[\s,:;.!-]*"
    base = sin_acentos(texto)
    m = re.match(patron, base, re.IGNORECASE)
    return texto[m.end():].strip() if m else texto.strip()


def clasificar(texto: str) -> str:
    """hoy | pausar | confirmar | cancelar | cobro | pregunta"""
    t = sin_acentos(texto).lower().strip()
    if _HOY.match(t):
        return "hoy"
    if _PAUSA.match(t):
        return "pausar"
    if _CONFIRMA.match(t):
        return "confirmar"
    if _CANCELA.match(t):
        return "cancelar"
    if _IMPERATIVO.search(t):
        return "cobro"
    return "pregunta"


def a_centavos(entero: str, dec: str | None) -> int:
    pesos = int(entero.replace(",", ""))
    cts = int((dec or "0").ljust(2, "0")[:2])
    return pesos * 100 + cts


def interpretar_cobro(texto: str) -> OrdenCobro:
    o = OrdenCobro()
    t = sin_acentos(texto).lower()
    for m in _TEL.finditer(t):
        if len(re.sub(r"\D", "", m.group())) >= 10:
            o.telefono_crudo = m.group().strip()
            t = t[: m.start()] + " " + t[m.end():]
            break
    if _PUSH.search(t):
        o.pide_push = True
    o.saldo = bool(re.search(r"\bsaldo\b|\blo que falta\b|\bresto\b|\brestante\b", t))
    m = _MONTO.search(t)
    if m:
        o.monto_cts = a_centavos(m.group(1), m.group(2))
        t = t[: m.start()] + " " + t[m.end():]
    t = re.sub(r"\b(pesos|mxn|mn)\b", " ", t)
    t = t.replace("$", " ")
    mc = re.search(r"\b(?:por|concepto)\s+(.+)$", t)
    if mc:
        o.concepto = re.sub(r"\b(al )?(push|celular|cel|movil|notificacion)\b", "", mc.group(1)).strip(" .,:;")
        o.concepto = re.sub(r"\s+\b(a|al|para|del|de)\b\s*$", "", o.concepto).strip(" .,:;")
        o.concepto = re.sub(r"\s+", " ", o.concepto)
        t = t[: mc.start()]
    mn = re.search(r"\ba\s+((?!la\b|el\b|los\b|las\b|un\b|una\b)[a-zñ]{2,}(?:\s+[a-zñ]{2,}){0,3})\s*$", t.strip(" .,:;"))
    if mn:
        nombre = re.sub(r"\b(por push|push|celular|saldo|pesos)\b", "", mn.group(1)).strip()
        o.nombre = nombre or None
    else:
        ms = re.search(r"\bsaldo\s+(?:de|a|del)\s+((?!la\b|el\b)[a-zñ]{2,}(?:\s+[a-zñ]{2,}){0,3})", t)
        if ms:
            o.nombre = ms.group(1).strip()
    return o


def formatear_telefono(tel10: str) -> str:
    return f"{tel10[:2]} {tel10[2:6]} {tel10[6:]}"
