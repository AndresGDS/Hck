"""Asistente del dueño: responde preguntas sobre el negocio.

Solo lectura y con consultas predefinidas: el modelo ELIGE qué consulta correr y redacta la respuesta; todas las cifras
las calcula SQL. Si el texto trae un número que no está en los resultados, se descarta y se muestran solo las tablas.
"""
import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ia.llm import ErrorLLM, LLMBase, numeros_en, texto_respeta_cifras
from app.models import Cita, Cobro, Promocion, Servicio, ahora_utc
from app.servicios import agenda
from app.servicios.promociones import DIAS

logger = logging.getLogger(__name__)
REALES = ("CONFIRMADA", "COMPLETADA", "NO_SHOW")
MAX_PASOS = 3


def _pesos(cts: int) -> str:
    return f"{cts / 100:.2f}"


def _rango(settings: Settings, dias: int) -> tuple[datetime, datetime]:
    dias = max(1, min(int(dias), 365))
    hoy = agenda.ahora_local(settings).replace(hour=0, minute=0, second=0, microsecond=0)
    return hoy - timedelta(days=dias), hoy + timedelta(days=1)


def _citas(db: Session, settings: Settings, dias: int):
    desde, hasta = _rango(settings, dias)
    return list(db.scalars(select(Cita).where(Cita.inicio >= desde, Cita.inicio < hasta, Cita.estado.in_(REALES))))


def _pct_sint(citas) -> int:
    return round(100 * sum(1 for c in citas if c.sintetica) / len(citas)) if citas else 0


def resumen_periodo(db: Session, settings: Settings, dias: int = 30) -> dict:
    citas = _citas(db, settings, dias)
    atendidas = [c for c in citas if c.estado == "COMPLETADA"]
    desde, hasta = _rango(settings, dias)
    proximas = int(
        db.scalar(
            select(func.count())
            .select_from(Cita)
            .where(Cita.inicio >= hasta, Cita.estado == "CONFIRMADA", Cita.sintetica.is_(False))
        )
        or 0
    )
    desde_utc = ahora_utc() - timedelta(days=max(1, min(int(dias), 365)))
    cobrado = db.scalar(
        select(func.coalesce(func.sum(Cobro.monto_cts), 0)).where(
            Cobro.estado == "pagado",
            (Cobro.pagado_en >= desde_utc) | ((Cobro.pagado_en.is_(None)) & (Cobro.creado_en >= desde_utc)),
        )
    ) or 0
    return {
        "titulo": f"Resumen de los últimos {dias} días", "pct_sinteticas": _pct_sint(citas),
        "columnas": ["Concepto", "Valor"],
        "filas": [
            ["Citas totales (periodo)", len(citas)], ["Citas próximas confirmadas", proximas],
            ["Completadas", len(atendidas)],
            ["No llegaron", sum(1 for c in citas if c.estado == "NO_SHOW")],
            ["Ingreso de servicios completados ($)", _pesos(sum(c.precio_cts for c in atendidas))],
            ["Cobrado por CoDi ($)", _pesos(int(cobrado))],
        ],
    }


def no_shows(db: Session, settings: Settings, dias: int = 60) -> dict:
    citas = [c for c in _citas(db, settings, dias) if c.estado in ("COMPLETADA", "NO_SHOW")]
    nombres = {s.id: s.nombre for s in db.scalars(select(Servicio))}
    por: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for c in citas:
        por[nombres.get(c.servicio_id, "?")][0] += 1
        por[nombres.get(c.servicio_id, "?")][1] += c.estado == "NO_SHOW"
    filas = [[n, t, ns, f"{round(100 * ns / t)}%"] for n, (t, ns) in sorted(por.items())]
    total = len(citas)
    if total:
        filas.append(["Todos", total, sum(v[1] for v in por.values()), f"{round(100 * sum(v[1] for v in por.values()) / total)}%"])
    return {"titulo": f"Inasistencias, últimos {dias} días", "pct_sinteticas": _pct_sint(citas),
            "columnas": ["Servicio", "Citas", "No llegaron", "Tasa"], "filas": filas}


def horas_pico(db: Session, settings: Settings, dias: int = 56) -> dict:
    citas = _citas(db, settings, dias)
    conteo: dict[tuple[int, int], int] = defaultdict(int)
    for c in citas:
        conteo[(c.inicio.weekday(), c.inicio.hour)] += 1
    orden = sorted(conteo.items(), key=lambda kv: (-kv[1], kv[0]))
    fmt = lambda k: f"{DIAS[k[0]]} {k[1]:02d}:00"
    filas = [["Más ocupado", fmt(k), n] for k, n in orden[:3]] + [["Más flojo", fmt(k), n] for k, n in orden[-3:][::-1]]
    return {"titulo": f"Horas pico y flojas, últimos {dias} días", "pct_sinteticas": _pct_sint(citas),
            "columnas": ["Tipo", "Día y hora", "Citas"], "filas": filas if orden else []}


def servicios_top(db: Session, settings: Settings, dias: int = 30) -> dict:
    citas = [c for c in _citas(db, settings, dias) if c.estado == "COMPLETADA"]
    nombres = {s.id: s.nombre for s in db.scalars(select(Servicio))}
    por: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for c in citas:
        por[nombres.get(c.servicio_id, "?")][0] += 1
        por[nombres.get(c.servicio_id, "?")][1] += c.precio_cts
    filas = [[n, v[0], _pesos(v[1])] for n, v in sorted(por.items(), key=lambda kv: -kv[1][1])]
    return {"titulo": f"Servicios, últimos {dias} días", "pct_sinteticas": _pct_sint(citas),
            "columnas": ["Servicio", "Citas completadas", "Ingreso ($)"], "filas": filas}


def efecto_promociones(db: Session, settings: Settings, dias: int = 90) -> dict:
    promos = list(db.scalars(select(Promocion).where(Promocion.estado == "ACTIVA").order_by(Promocion.fecha)))
    filas = []
    for p in promos:
        citas = list(db.scalars(select(Cita).where(Cita.promo_id == p.id, Cita.estado.in_(REALES + ("PENDIENTE_PAGO",)))))
        filas.append([f"{DIAS[p.fecha.weekday()]} {p.fecha:%d/%m} {p.hora_inicio:%H:%M}-{p.hora_fin:%H:%M}", f"{p.descuento_pct}%", len(citas), _pesos(sum(c.descuento_cts for c in citas))])
    return {"titulo": "Promociones activas y su uso", "pct_sinteticas": 0,
            "columnas": ["Promoción", "Descuento", "Citas reservadas", "Descuento otorgado ($)"], "filas": filas}


CONSULTAS: dict[str, Callable[..., dict]] = {
    "resumen_periodo": resumen_periodo, "no_shows": no_shows, "horas_pico": horas_pico,
    "servicios_top": servicios_top, "efecto_promociones": efecto_promociones,
}
DESCRIPCIONES = {
    "resumen_periodo": "Citas, ingresos y cobros por CoDi de los últimos N días.",
    "no_shows": "Tasa de inasistencias por servicio en los últimos N días.",
    "horas_pico": "Días y horas con más y con menos citas.",
    "servicios_top": "Servicios que más ingreso generan en los últimos N días.",
    "efecto_promociones": "Promociones activas, cuántas citas se reservaron con ellas y cuánto descuento se otorgó.",
}
HERRAMIENTAS = [
    {"name": n, "description": d, "parameters": {"type": "OBJECT", "properties": {"dias": {"type": "INTEGER", "description": "Ventana en días (1-365)"}}} if n != "efecto_promociones" else {"type": "OBJECT", "properties": {}}}
    for n, d in DESCRIPCIONES.items()
]


def ejecutar(db: Session, settings: Settings, nombre: str, dias: int | None = None) -> dict:
    fn = CONSULTAS.get(nombre)
    if fn is None:
        raise KeyError(nombre)
    return fn(db, settings, dias) if (dias is not None and nombre != "efecto_promociones") else fn(db, settings)


def _numeros_de(res: dict) -> set[str]:
    out = numeros_en(json.dumps(res, ensure_ascii=False))
    return out


def responder(db: Session, settings: Settings, llm: LLMBase, pregunta: str) -> dict:
    r = _responder(db, settings, llm, pregunta)
    if any(t.get("pct_sinteticas", 0) > 50 for t in r.get("tablas", [])):
        r["respuesta"] += " (Basado en historial de ejemplo, no en ventas reales.)"
    return r


def _responder(db: Session, settings: Settings, llm: LLMBase, pregunta: str) -> dict:
    """Devuelve {"respuesta": texto, "tablas": [...]} . Nunca modifica datos."""
    sistema = (
        f"Eres el asistente del dueño de {settings.negocio_nombre}. Respondes en español de México, breve y directo. "
        "Para cualquier dato del negocio debes llamar a una herramienta; no inventes ni calcules cifras. "
        "Usa solo los números que devuelven las herramientas. Si no hay herramienta para la pregunta, dilo. "
        "No puedes cambiar precios, cancelar citas ni aceptar promociones: eso lo hace el dueño en el panel."
    )
    contenidos = [{"role": "user", "parts": [{"text": pregunta[:500]}]}]
    permitidas = numeros_en(pregunta)
    tablas: list[dict] = []
    try:
        for _ in range(MAX_PASOS):
            turno = llm.conversar(sistema, contenidos, HERRAMIENTAS)
            llamadas = [p["functionCall"] for p in turno["parts"] if "functionCall" in p]
            if not llamadas:
                texto = "".join(p.get("text", "") for p in turno["parts"]).strip()
                if tablas and texto and texto_respeta_cifras(texto, permitidas):
                    return {"respuesta": texto[:900], "tablas": tablas}
                if not tablas and texto and texto_respeta_cifras(texto, permitidas):
                    return {"respuesta": texto[:900], "tablas": []}
                return {"respuesta": "Estos son los datos de la consulta." if tablas else "No pude responder eso con datos del sistema.", "tablas": tablas}
            contenidos.append(turno)
            partes = []
            for ll in llamadas:
                nombre = ll.get("name", "")
                try:
                    dias = (ll.get("args") or {}).get("dias")
                    res = ejecutar(db, settings, nombre, int(dias) if dias is not None else None)
                except (KeyError, TypeError, ValueError):
                    res = {"error": "Consulta no disponible."}
                else:
                    tablas.append(res)
                permitidas |= _numeros_de(res)
                partes.append({"functionResponse": {"name": nombre, "response": res}})
            contenidos.append({"role": "user", "parts": partes})
            db.rollback()  # consultas de solo lectura: suelta el candado de SQLite mientras el modelo piensa
    except ErrorLLM as exc:
        logger.warning("Asistente del dueño no disponible: %s", exc)
        return {"respuesta": "El asistente no está disponible ahora. Usa las consultas rápidas.", "tablas": [], "no_disponible": True}
    return {"respuesta": "Estos son los datos de la consulta." if tablas else "No pude responder eso.", "tablas": tablas}
