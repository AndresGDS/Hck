"""Pronóstico de ocupación y sugerencias de promoción.

Principio: el sistema SUGIERE y el dueño DECIDE. Una sugerencia no cambia ningún precio hasta que el dueño
la acepta; las reservas nunca esperan a nadie. Las cifras las calcula el código; el LLM (opcional) solo redacta.
"""
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.ia.llm import ErrorLLM, LLMBase, numeros_en, texto_respeta_cifras
from app.models import Cita, Ocupacion, Promocion, Recurso, Servicio, ahora_utc
from app.servicios.agenda import ahora_local, bloques, _hhmm

logger = logging.getLogger(__name__)

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
ESTADOS_DEMANDA = ("CONFIRMADA", "COMPLETADA", "NO_SHOW")


class ErrorPromocion(Exception):
    codigo_http = 400


class PromocionNoEncontrada(ErrorPromocion):
    codigo_http = 404


class PromocionNoDisponible(ErrorPromocion):
    codigo_http = 409


class DescuentoInvalido(ErrorPromocion):
    codigo_http = 422


@dataclass
class Pronostico:
    ocupacion: dict[tuple[int, time], float] = field(default_factory=dict)  # (día de semana, hora) -> 0..1
    n_citas: int = 0
    semanas: int = 0
    pct_sinteticas: float = 0.0
    suficiente: bool = False


def _grilla(settings: Settings) -> list[time]:
    cursor = datetime.combine(date.today(), _hhmm(settings.apertura))
    fin = datetime.combine(date.today(), _hhmm(settings.cierre))
    horas = []
    while cursor < fin:
        horas.append(cursor.time())
        cursor += timedelta(minutes=settings.slot_min)
    return horas


def pronostico_ocupacion(db: Session, settings: Settings, hoy: Optional[date] = None) -> Pronostico:
    """Ocupación esperada por (día de la semana, hora) = promedio de las últimas N semanas.

    Deliberadamente simple y explicable; se puede sustituir por un modelo (XGBoost) comparándolo contra esta línea base."""
    hoy = hoy or ahora_local(settings).date()
    desde = datetime.combine(hoy - timedelta(weeks=settings.promo_semanas_historial), time.min)
    hasta = datetime.combine(hoy, time.min)
    n_recursos = db.scalar(select(func.count()).select_from(Recurso).where(Recurso.activo.is_(True))) or 1

    filas = db.execute(
        select(Cita.inicio, Servicio.duracion_min, Cita.sintetica)
        .join(Servicio, Servicio.id == Cita.servicio_id)
        .where(Cita.estado.in_(ESTADOS_DEMANDA), Cita.inicio >= desde, Cita.inicio < hasta)
    ).all()

    conteo: dict[tuple[int, time], int] = {}
    sinteticas = 0
    for inicio, duracion, sintetica in filas:
        sinteticas += 1 if sintetica else 0
        for b in bloques(inicio, duracion, settings.slot_min):
            k = (b.weekday(), b.time())
            conteo[k] = conteo.get(k, 0) + 1

    semanas = settings.promo_semanas_historial
    ocupacion = {}
    for wd in settings.dias_abiertos_set:
        for t in _grilla(settings):
            ocupacion[(wd, t)] = min(1.0, conteo.get((wd, t), 0) / (n_recursos * semanas))
    return Pronostico(
        ocupacion=ocupacion,
        n_citas=len(filas),
        semanas=semanas,
        pct_sinteticas=(sinteticas / len(filas)) if filas else 0.0,
        suficiente=len(filas) >= settings.promo_min_citas_historial,
    )


def _solapa(a_ini: time, a_fin: time, b_ini: time, b_fin: time) -> bool:
    return a_ini < b_fin and b_ini < a_fin


def _descuento_para(settings: Settings, esperada: float) -> int:
    crudo = settings.promo_descuento_max_pct * (settings.promo_umbral_ocupacion - esperada) / settings.promo_umbral_ocupacion
    return max(5, min(settings.promo_descuento_max_pct, 5 * round(crudo / 5)))


def _plantilla_motivo(settings: Settings, fecha: date, h1: time, h2: time, esperada: float, actual: float, desc: int, pron: Pronostico) -> str:
    texto = (
        f"Los {DIAS[fecha.weekday()]} de {h1:%H:%M} a {h2:%H:%M} suelen ocupar solo {round(esperada * 100)}% de la agenda "
        f"(promedio de las últimas {pron.semanas} semanas) y el {fecha:%d/%m} ya va en {round(actual * 100)}%. "
        f"Un descuento de {desc}% busca llenar esos horarios."
    )
    if pron.pct_sinteticas > 0.5:
        texto += " Basado en historial de ejemplo, no en ventas reales."
    return texto


def _redactar(llm: Optional[LLMBase], plantilla: str) -> tuple[str, str]:
    """Reescribe el motivo en tono natural. Si el LLM falla o introduce cifras nuevas, se queda la plantilla."""
    if llm is None:
        return plantilla, "reglas"
    try:
        texto = llm.generar(
            "Redactas sugerencias breves para el dueño de un negocio de citas. Español de México, tono directo y amable, "
            "máximo 2 frases. Usa EXACTAMENTE las cifras del texto base; no agregues números ni promesas de resultados.",
            f"Texto base:\n{plantilla}\n\nReescríbelo.",
            temperatura=0.4,
        )
    except ErrorLLM as exc:
        logger.warning("No se pudo redactar con el LLM: %s", exc)
        return plantilla, "reglas"
    base = numeros_en(plantilla)
    # Ni cifras nuevas ni cifras omitidas: el texto debe conservar exactamente los datos calculados.
    if texto and 40 <= len(texto) <= 400 and texto_respeta_cifras(texto, base) and base <= numeros_en(texto):
        return texto, "reglas+llm"
    logger.warning("El LLM introdujo cifras no permitidas; se usa la plantilla.")
    return plantilla, "reglas"


def generar_sugerencias(
    db: Session, settings: Settings, llm: Optional[LLMBase] = None, hoy: Optional[date] = None
) -> tuple[list[Promocion], str]:
    """Crea promociones en estado SUGERIDA para franjas flojas. Devuelve (creadas, aviso)."""
    hoy = hoy or ahora_local(settings).date()
    pron = pronostico_ocupacion(db, settings, hoy)
    if not pron.suficiente:
        return [], (
            f"Aún no hay historial suficiente ({pron.n_citas} citas; se necesitan {settings.promo_min_citas_historial} "
            f"en las últimas {settings.promo_semanas_historial} semanas)."
        )

    n_recursos = db.scalar(select(func.count()).select_from(Recurso).where(Recurso.activo.is_(True))) or 1
    horas = _grilla(settings)
    fechas = [hoy + timedelta(days=i) for i in range(1, settings.promo_dias_adelante + 1)]
    fechas = [f for f in fechas if f.weekday() in settings.dias_abiertos_set]

    ocup_actual: dict[tuple[date, time], int] = {}
    if fechas:
        rangos = db.execute(
            select(Ocupacion.slot_inicio).where(
                Ocupacion.slot_inicio >= datetime.combine(fechas[0], time.min),
                Ocupacion.slot_inicio < datetime.combine(fechas[-1] + timedelta(days=1), time.min),
            )
        ).scalars()
        for slot in rangos:
            k = (slot.date(), slot.time())
            ocup_actual[k] = ocup_actual.get(k, 0) + 1

    existentes = list(db.scalars(select(Promocion).where(Promocion.fecha >= hoy, Promocion.estado.in_(("SUGERIDA", "ACTIVA")))))
    rechazadas = list(
        db.scalars(select(Promocion).where(Promocion.estado == "RECHAZADA", Promocion.decidida_en >= ahora_utc() - timedelta(days=21)))
    )

    candidatas: list[dict] = []
    for fecha in fechas:
        run: list[time] = []

        def cerrar():
            if len(run) >= settings.promo_bloques_minimos:
                fin = (datetime.combine(fecha, run[-1]) + timedelta(minutes=settings.slot_min)).time()
                esp = sum(pron.ocupacion[(fecha.weekday(), t)] for t in run) / len(run)
                act = sum(min(1.0, ocup_actual.get((fecha, t), 0) / n_recursos) for t in run) / len(run)
                candidatas.append({"fecha": fecha, "ini": run[0], "fin": fin, "esperada": esp, "actual": act, "n": len(run)})

        for t in horas:
            esp = pron.ocupacion.get((fecha.weekday(), t), 1.0)
            act = min(1.0, ocup_actual.get((fecha, t), 0) / n_recursos)
            if esp <= settings.promo_umbral_ocupacion and act <= settings.promo_max_ocupacion_actual:
                run.append(t)
            else:
                cerrar()
                run = []
        cerrar()

    candidatas.sort(key=lambda c: (c["esperada"], c["fecha"]))
    # Termina la transaccion de lectura ANTES de llamar al LLM: en SQLite cada transaccion toma el candado de escritura
    # y un modelo lento lo dejaria retenido minutos, bloqueando reservas, pagos y las demas tareas.
    db.commit()
    creadas: list[Promocion] = []
    for c in candidatas:
        if len(creadas) >= settings.promo_max_sugerencias:
            break
        if any(e.fecha == c["fecha"] and _solapa(e.hora_inicio, e.hora_fin, c["ini"], c["fin"]) for e in existentes + creadas):
            continue
        if any(r.fecha.weekday() == c["fecha"].weekday() and _solapa(r.hora_inicio, r.hora_fin, c["ini"], c["fin"]) for r in rechazadas):
            continue  # el dueño ya rechazó algo parecido hace poco: no insistir
        desc = _descuento_para(settings, c["esperada"])
        plantilla = _plantilla_motivo(settings, c["fecha"], c["ini"], c["fin"], c["esperada"], c["actual"], desc, pron)
        motivo, origen = _redactar(llm, plantilla)
        promo = Promocion(
            estado="SUGERIDA",
            fecha=c["fecha"],
            hora_inicio=c["ini"],
            hora_fin=c["fin"],
            descuento_pct=desc,
            servicio_id=None,
            ocupacion_esperada_pct=round(c["esperada"] * 100),
            ocupacion_actual_pct=round(c["actual"] * 100),
            datos_sinteticos=pron.pct_sinteticas > 0.5,
            motivo=motivo,
            origen=origen,
        )
        db.add(promo)
        creadas.append(promo)
    db.commit()
    aviso = "" if creadas else "No hay franjas flojas que sugerir por ahora."
    return creadas, aviso


# ------------------------------------------------------------------ decisiones del dueño
def _obtener(db: Session, promo_id: int) -> Promocion:
    promo = db.get(Promocion, promo_id)
    if promo is None:
        raise PromocionNoEncontrada("Promoción no encontrada.")
    return promo


def aceptar_promocion(db: Session, settings: Settings, promo_id: int, descuento_pct: Optional[int] = None) -> Promocion:
    promo = _obtener(db, promo_id)
    if promo.estado != "SUGERIDA":
        raise PromocionNoDisponible(f"La promoción ya está {promo.estado}.")
    if promo.fecha < ahora_local(settings).date():
        raise PromocionNoDisponible("La fecha de esa promoción ya pasó.")
    if descuento_pct is not None:
        if not 1 <= descuento_pct <= settings.promo_descuento_max_pct:
            raise DescuentoInvalido(f"El descuento debe estar entre 1% y {settings.promo_descuento_max_pct}%.")
        promo.descuento_pct = descuento_pct
    promo.estado = "ACTIVA"
    promo.decidida_en = ahora_utc()
    db.commit()
    return promo


def rechazar_promocion(db: Session, promo_id: int) -> Promocion:
    promo = _obtener(db, promo_id)
    if promo.estado != "SUGERIDA":
        raise PromocionNoDisponible(f"La promoción ya está {promo.estado}.")
    promo.estado = "RECHAZADA"
    promo.decidida_en = ahora_utc()
    db.commit()
    return promo


def desactivar_promocion(db: Session, promo_id: int) -> Promocion:
    """El dueño puede apagar una promoción activa; las citas ya reservadas conservan su precio."""
    promo = _obtener(db, promo_id)
    if promo.estado != "ACTIVA":
        raise PromocionNoDisponible(f"La promoción está {promo.estado}.")
    promo.estado = "RECHAZADA"
    promo.decidida_en = ahora_utc()
    db.commit()
    return promo


def listar_vigentes(db: Session, settings: Settings) -> list[Promocion]:
    hoy = ahora_local(settings).date()
    return list(
        db.scalars(
            select(Promocion)
            .where(Promocion.fecha >= hoy, Promocion.estado.in_(("SUGERIDA", "ACTIVA")))
            .order_by(Promocion.fecha, Promocion.hora_inicio)
        )
    )
