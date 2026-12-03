"""Reserva conversacional.

La IA entiende lo que el cliente quiere y arma una PROPUESTA de cita. Nunca cobra: el cobro solo ocurre cuando el
cliente pulsa "Confirmar y pagar", que llama al mismo endpoint de reserva que usa el formulario. Los montos y horarios
salen del código (herramientas); si el texto del modelo trae una cifra que no viene de ahí, se descarta.
"""
import json
import logging
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ia import extraccion
from app.ia.llm import ErrorLLM, LLMBase, numeros_en, texto_respeta_cifras
from app.models import Servicio
from app.servicios import agenda

logger = logging.getLogger(__name__)

MAX_TURNOS = 12
MAX_CARACTERES = 500
MAX_PASOS = 4
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]

HERRAMIENTAS = [
    {"name": "consultar_servicios", "description": "Lista los servicios con duración y precio base.", "parameters": {"type": "OBJECT", "properties": {}}},
    {
        "name": "consultar_disponibilidad",
        "description": "Horarios libres (con precio y anticipo) de un servicio en una fecha.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"servicio_id": {"type": "INTEGER"}, "fecha": {"type": "STRING", "description": "AAAA-MM-DD"}},
            "required": ["servicio_id", "fecha"],
        },
    },
    {
        "name": "preparar_reserva",
        "description": "Valida y arma el resumen de la cita. NO cobra: el cliente debe confirmar con un botón. Úsala cuando ya tengas servicio, fecha, hora, nombre y contacto.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "servicio_id": {"type": "INTEGER"}, "fecha": {"type": "STRING"}, "hora": {"type": "STRING", "description": "HH:MM"},
                "nombre": {"type": "STRING"}, "contacto": {"type": "STRING", "description": "correo o teléfono"},
            },
            "required": ["servicio_id", "fecha", "hora", "nombre", "contacto"],
        },
    },
]


def _catalogo(db: Session) -> list[tuple[int, str, int, int]]:
    """(id, nombre, duracion_min, precio_cts) como datos simples: siguen siendo validos despues de soltar la transaccion."""
    servs = db.scalars(select(Servicio).where(Servicio.activo.is_(True)).order_by(Servicio.id)).all()
    return [(s.id, s.nombre, s.duracion_min, s.precio_cts) for s in servs]


def _contexto(catalogo: list[tuple[int, str, int, int]], hoy: datetime, datos: Optional[extraccion.Datos] = None) -> str:
    """Catalogo, calendario y lo que el codigo ya entendio del cliente: los modelos chicos fallan al adivinar ids y fechas."""
    texto_cat = "; ".join(f"id {i} = {n} ({d} min, ${p / 100:.2f})" for i, n, d, p in catalogo)
    dias = ", ".join(
        f"{DIAS[(hoy + timedelta(days=i)).weekday()]} {(hoy + timedelta(days=i)):%Y-%m-%d}" + (" (hoy)" if i == 0 else "")
        for i in range(8)
    )
    texto = f"Servicios (usa el id numérico en las herramientas): {texto_cat}. Calendario: {dias}. "
    if datos is not None:
        nombres = {i: n for i, n, _, _ in catalogo}
        sabidos = []
        if datos.servicio_id in nombres:
            sabidos.append(f"servicio = {nombres[datos.servicio_id]} (id {datos.servicio_id})")
        if datos.fecha:
            sabidos.append(f"día = {datos.fecha.isoformat()}")
        if datos.hora:
            sabidos.append(f"hora = {datos.hora}")
        if datos.nombre:
            sabidos.append(f"nombre = {datos.nombre}")
        if datos.contacto:
            sabidos.append(f"contacto = {datos.contacto}")
        if sabidos:
            texto += "El cliente ya dio: " + ", ".join(sabidos) + ". "
        if datos.faltan():
            texto += "Falta: " + ", ".join(datos.faltan()) + ". Pide SOLO lo que falta, en una frase corta, sin listar horarios. "
    return texto


def _sistema(settings: Settings, hoy: datetime, contexto: str = "") -> str:
    return (
        f"Eres el asistente de reservas de {settings.negocio_nombre}. Al servicio le llamamos «{settings.etiqueta_servicio}» y a quien reserva «{settings.etiqueta_cliente}». Hoy es {DIAS[hoy.weekday()]} {hoy:%Y-%m-%d}. "
        f"{contexto}"
        "Si el cliente dice un día de la semana, usa la fecha exacta del calendario; si no dice servicio, pregúntalo. "
        "Ayudas al cliente a apartar una cita en español de México, con frases cortas y amables. "
        "Usa las herramientas para conocer servicios, horarios y precios: nunca inventes ni calcules precios u horarios. "
        "Cuando tengas servicio, fecha, hora, nombre y contacto del cliente, llama a preparar_reserva de inmediato: si el cliente ya dio día y hora exactos, NO listes horarios. "
        "Convierte la hora a formato 24 h (4 de la tarde = 16:00; 10 de la mañana = 10:00). "
        "Si preguntan qué horarios hay, menciona como máximo 4 horas libres, nunca la lista completa. Si falta el nombre o el contacto, pídelo. "
        "No digas que la cita está apartada ni que ya se cobró: solo se aparta cuando el cliente elige en pantalla si paga el anticipo o el total y completa el pago por CoDi. "
        "Si te piden algo fuera de reservar citas, responde brevemente que solo puedes ayudar con eso."
    )


def _recortar(texto: str, limite: int = 700) -> str:
    """Recorta en un fin de frase o de linea, no a media palabra."""
    if len(texto) <= limite:
        return texto
    corte = texto[:limite]
    fin = max(corte.rfind("\n"), corte.rfind(". "), corte.rfind("? "), corte.rfind("! "))
    return corte[: fin + 1].rstrip() if fin > limite // 2 else corte.rstrip() + "…"


def _fecha(valor: str) -> date:
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError as exc:
        raise agenda.DatoInvalido("Fecha inválida; usa AAAA-MM-DD.") from exc


def _ejecutar(db: Session, settings: Settings, nombre: str, args: dict) -> tuple[dict, Optional[dict]]:
    """Devuelve (resultado para el modelo, propuesta o None). Los errores de negocio vuelven como dato, no como excepción."""
    try:
        if nombre == "consultar_servicios":
            servs = db.scalars(select(Servicio).where(Servicio.activo.is_(True)).order_by(Servicio.id))
            return {"servicios": [{"id": s.id, "nombre": s.nombre, "duracion_min": s.duracion_min, "precio": f"{s.precio_cts / 100:.2f}"} for s in servs]}, None
        servicio = db.get(Servicio, int(args.get("servicio_id", 0)))
        if servicio is None or not servicio.activo:
            return {"error": "Ese servicio no existe."}, None
        if nombre == "consultar_disponibilidad":
            dia = _fecha(args.get("fecha", ""))
            det = agenda.disponibilidad_detalle(db, settings, servicio, dia)
            return {"servicio": servicio.nombre, "fecha": dia.isoformat(), "horarios": det[:24], "total_libres": len(det)}, None
        if nombre == "preparar_reserva":
            dia = _fecha(args.get("fecha", ""))
            hora = str(args.get("hora", ""))[:5]
            nom, contacto = str(args.get("nombre", "")).strip(), str(args.get("contacto", "")).strip()
            if len(nom) < 2 or len(contacto) < 3:
                return {"error": "Faltan el nombre o el contacto del cliente."}, None
            det = agenda.disponibilidad_detalle(db, settings, servicio, dia)
            slot = next((d for d in det if d["hora"] == hora), None)
            if slot is None:
                return {"error": f"A las {hora} no hay lugar ese día.", "horarios_libres": [d["hora"] for d in det][:12]}, None
            prop = {
                "servicio_id": servicio.id, "servicio": servicio.nombre, "inicio": f"{dia.isoformat()}T{hora}",
                "nombre": nom, "contacto": contacto, "precio": slot["precio"], "anticipo": slot["anticipo"], "descuento_pct": slot["descuento_pct"],
            }
            return {"propuesta": prop, "nota": "Aún no está apartada; el cliente debe elegir en pantalla pagar solo el anticipo o el total por CoDi."}, prop
    except agenda.ErrorReserva as exc:
        return {"error": str(exc)}, None
    except (TypeError, ValueError):
        return {"error": "Argumentos inválidos."}, None
    return {"error": "Herramienta desconocida."}, None


def _responder_con_datos(db: Session, settings: Settings, datos: extraccion.Datos) -> dict:
    """Los cinco datos ya estan claros: el CODIGO valida y arma la propuesta, sin depender del modelo."""
    res, prop = _ejecutar(db, settings, "preparar_reserva", {
        "servicio_id": datos.servicio_id, "fecha": datos.fecha.isoformat(), "hora": datos.hora,
        "nombre": datos.nombre, "contacto": datos.contacto,
    })
    if prop:
        return {"respuesta": _texto_propuesta(prop), "propuesta": prop}
    libres = res.get("horarios_libres") or []
    if libres:
        texto = f"{res.get('error', 'Ese horario no está disponible.')} Horarios libres ese día: {', '.join(libres[:8])}. ¿Cuál prefieres?"
    elif "no hay lugar" in str(res.get("error", "")):
        texto = "Ese día no hay horarios libres. ¿Quieres probar con otro día?"
    else:
        texto = f"{res.get('error', 'No pude preparar esa cita.')} ¿Quieres probar con otro día u hora?"
    return {"respuesta": texto, "propuesta": None}


def _texto_propuesta(p: dict) -> str:
    desc = f" (con {p['descuento_pct']}% de descuento)" if p["descuento_pct"] else ""
    return (
        f"Tengo listo: {p['servicio']} el {p['inicio'][:10]} a las {p['inicio'][11:16]}, total ${p['precio']}{desc}. "
        f"Puedes apartarlo con un anticipo de ${p['anticipo']} (el resto en el local) o pagar todo ahora. Elige una opción abajo para continuar."
    )


def responder(
    db: Session, settings: Settings, llm: LLMBase, mensajes: list[dict], hoy: Optional[datetime] = None
) -> dict:
    """`mensajes`: [{"rol": "usuario"|"asistente", "texto": str}, ...]. Devuelve {"respuesta", "propuesta"}."""
    hoy = hoy or agenda.ahora_local(settings)
    mensajes = mensajes[-MAX_TURNOS:]
    contenidos = [
        {"role": "user" if m["rol"] == "usuario" else "model", "parts": [{"text": m["texto"][:MAX_CARACTERES]}]} for m in mensajes
    ]
    permitidas = numeros_en(f"{hoy:%Y-%m-%d} {hoy.year} {(hoy + timedelta(days=7)):%Y-%m-%d}")
    for m in mensajes:
        if m["rol"] == "usuario":
            permitidas |= numeros_en(m["texto"])
    catalogo = _catalogo(db)
    db.rollback()  # solo lectura: no retener el candado de SQLite mientras el modelo responde
    lista = [(i, n) for i, n, _, _ in catalogo]
    datos = extraccion.extraer(mensajes, lista, hoy.date())
    if datos.completo and datos != extraccion.extraer(mensajes[:-1], lista, hoy.date()):
        # Lo ultimo que escribio el cliente completo la reserva: se arma la propuesta con codigo, sin esperar al modelo.
        respuesta = _responder_con_datos(db, settings, datos)
        db.rollback()
        return respuesta
    contexto = _contexto(catalogo, hoy, datos)
    permitidas |= numeros_en(contexto)
    propuesta: Optional[dict] = None
    try:
        for _ in range(MAX_PASOS):
            turno = llm.conversar(_sistema(settings, hoy, contexto), contenidos, HERRAMIENTAS)
            llamadas = [p["functionCall"] for p in turno["parts"] if "functionCall" in p]
            if not llamadas:
                texto = "".join(p.get("text", "") for p in turno["parts"]).strip()
                if propuesta is not None:
                    # Con propuesta lista, el texto de confirmación lo fija el código: el modelo no puede alterar montos.
                    return {"respuesta": _texto_propuesta(propuesta), "propuesta": propuesta}
                if not texto or not texto_respeta_cifras(texto, permitidas):
                    return {"respuesta": "Perdón, no pude responder eso con certeza. Dime qué servicio quieres y para qué día, o usa el formulario.", "propuesta": None}
                return {"respuesta": _recortar(texto), "propuesta": None}
            contenidos.append(turno)
            resp_partes = []
            for ll in llamadas:
                res, prop = _ejecutar(db, settings, ll.get("name", ""), ll.get("args") or {})
                permitidas |= numeros_en(json.dumps(res, ensure_ascii=False))
                propuesta = prop  # cualquier otra consulta o un intento fallido invalida la propuesta anterior
                resp_partes.append({"functionResponse": {"name": ll.get("name", ""), "response": res}})
            contenidos.append({"role": "user", "parts": resp_partes})
            db.rollback()  # las herramientas solo leen; libera el candado antes del siguiente turno del modelo
    except ErrorLLM as exc:
        logger.warning("Chat de reservas no disponible: %s", exc)
        return {"respuesta": "El asistente no está disponible ahora. Puedes reservar con el formulario.", "propuesta": None, "no_disponible": True}
    if propuesta is not None:
        return {"respuesta": _texto_propuesta(propuesta), "propuesta": propuesta}
    return {"respuesta": "No logré completar la solicitud. Intenta con el formulario.", "propuesta": None}
