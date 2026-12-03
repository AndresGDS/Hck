"""Disponibilidad y reserva. La doble reserva se evita con la restricción única de `ocupaciones`."""
import logging
import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.estados import Disparador, EstadoCita, avanzar_estado, registrar_evento
from app.models import Cita, Cobro, Ocupacion, Promocion, Recurso, Servicio, ahora_utc
from app.pey import ClientePeyBase, ErrorPey

logger = logging.getLogger(__name__)


class ErrorReserva(Exception):
    codigo_http = 400


class ConflictoHorario(ErrorReserva):
    codigo_http = 409


class DatoInvalido(ErrorReserva):
    codigo_http = 422


class LimitePendientes(ErrorReserva):
    codigo_http = 429


class ReservasPausadas(ErrorReserva):
    codigo_http = 503


@dataclass
class ResultadoReserva:
    cita: Cita
    cobro: Cobro


def ahora_local(settings: Settings) -> datetime:
    return datetime.now(ZoneInfo(settings.zona_horaria)).replace(tzinfo=None)


def _hhmm(valor: str) -> time:
    h, m = valor.split(":")
    return time(int(h), int(m))


def bloques(inicio: datetime, duracion_min: int, slot_min: int) -> list[datetime]:
    n = -(-duracion_min // slot_min)  # techo
    return [inicio + timedelta(minutes=slot_min * i) for i in range(n)]


@dataclass
class PrecioCalculado:
    precio_base_cts: int
    descuento_cts: int
    precio_cts: int
    anticipo_cts: int
    promo: Promocion | None = None


def promo_aplicable(promos: list[Promocion] | None, servicio: Servicio, inicio: datetime) -> Promocion | None:
    """La promoción ACTIVA de mayor descuento que cubre ese horario. Nunca se acumulan."""
    mejores = [
        p for p in (promos or [])
        if p.estado == "ACTIVA"
        and p.fecha == inicio.date()
        and p.hora_inicio <= inicio.time() < p.hora_fin
        and p.servicio_id in (None, servicio.id)
    ]
    return max(mejores, key=lambda p: p.descuento_pct, default=None)


def calcular_precio_detallado(servicio: Servicio, inicio: datetime, promos: list[Promocion] | None = None) -> PrecioCalculado:
    """Punto único de cálculo de precio y anticipo (aquí se aplican las promociones aceptadas por el dueño).

    El anticipo nunca es 0 (un QR con monto 0 deja que el pagador escriba el importe)."""
    base = servicio.precio_cts
    promo = promo_aplicable(promos, servicio, inicio)
    precio = base
    if promo is not None:
        precio = max(round(base * (100 - promo.descuento_pct) / 100), min(base, 100))
    anticipo = round(precio * servicio.anticipo_pct / 100)
    anticipo = min(max(anticipo, min(precio, 100)), precio)
    return PrecioCalculado(base, base - precio, precio, anticipo, promo)


def calcular_precio(servicio: Servicio, inicio: datetime, promos: list[Promocion] | None = None) -> tuple[int, int]:
    """(precio_cts, anticipo_cts)"""
    c = calcular_precio_detallado(servicio, inicio, promos)
    return c.precio_cts, c.anticipo_cts


def promos_activas_del_dia(db: Session, dia: date) -> list[Promocion]:
    return list(db.scalars(select(Promocion).where(Promocion.estado == "ACTIVA", Promocion.fecha == dia)))


def validar_horario(settings: Settings, servicio: Servicio, inicio: datetime) -> None:
    if inicio.second or inicio.microsecond or inicio.minute % settings.slot_min:
        raise DatoInvalido(f"El horario debe caer en bloques de {settings.slot_min} minutos.")
    if inicio.weekday() not in settings.dias_abiertos_set:
        raise DatoInvalido("El negocio no abre ese día.")
    apertura, cierre = _hhmm(settings.apertura), _hhmm(settings.cierre)
    fin = inicio + timedelta(minutes=servicio.duracion_min)
    if inicio.time() < apertura or fin.date() != inicio.date() or fin.time() > cierre:
        raise DatoInvalido("Ese horario queda fuera del horario de atención.")
    if inicio < ahora_local(settings) + timedelta(minutes=settings.min_anticipacion_min):
        raise DatoInvalido("Ese horario ya no está disponible.")


def disponibilidad(db: Session, settings: Settings, servicio: Servicio, dia: date) -> list[datetime]:
    if dia.weekday() not in settings.dias_abiertos_set:
        return []
    recursos = [r.id for r in db.scalars(select(Recurso).where(Recurso.activo.is_(True)))]
    if not recursos:
        return []
    desde = datetime.combine(dia, time.min)
    hasta = desde + timedelta(days=1)
    ocupados = {
        (r, s)
        for r, s in db.execute(
            select(Ocupacion.recurso_id, Ocupacion.slot_inicio).where(
                Ocupacion.slot_inicio >= desde, Ocupacion.slot_inicio < hasta
            )
        )
    }
    apertura, cierre = _hhmm(settings.apertura), _hhmm(settings.cierre)
    cursor = datetime.combine(dia, apertura)
    limite = datetime.combine(dia, cierre)
    minimo = ahora_local(settings) + timedelta(minutes=settings.min_anticipacion_min)
    libres: list[datetime] = []
    while cursor + timedelta(minutes=servicio.duracion_min) <= limite:
        if cursor >= minimo:
            bl = bloques(cursor, servicio.duracion_min, settings.slot_min)
            if any(all((r, b) not in ocupados for b in bl) for r in recursos):
                libres.append(cursor)
        cursor += timedelta(minutes=settings.slot_min)
    return libres


def disponibilidad_detalle(db: Session, settings: Settings, servicio: Servicio, dia: date) -> list[dict]:
    """Horarios libres con su precio final (incluye la promoción activa, si la hay)."""
    promos = promos_activas_del_dia(db, dia)
    salida = []
    for h in disponibilidad(db, settings, servicio, dia):
        c = calcular_precio_detallado(servicio, h, promos)
        salida.append(
            {
                "hora": h.strftime("%H:%M"),
                "precio": f"{c.precio_cts / 100:.2f}",
                "anticipo": f"{c.anticipo_cts / 100:.2f}",
                "descuento_pct": c.promo.descuento_pct if c.promo else 0,
            }
        )
    return salida


def liberar(db: Session, cita_id: int) -> None:
    db.execute(delete(Ocupacion).where(Ocupacion.cita_id == cita_id))


def ocupar(db: Session, settings: Settings, cita: Cita, servicio: Servicio) -> bool:
    """Intenta (re)bloquear la agenda para una cita ya existente. True si lo logró."""
    bl = bloques(cita.inicio, servicio.duracion_min, settings.slot_min)
    recursos = [r.id for r in db.scalars(select(Recurso).where(Recurso.activo.is_(True)).order_by(Recurso.id))]
    recursos.sort(key=lambda r: r != cita.recurso_id)  # primero el original
    for rid in recursos:
        try:
            with db.begin_nested():
                for b in bl:
                    db.add(Ocupacion(recurso_id=rid, slot_inicio=b, cita_id=cita.id))
                db.flush()
            cita.recurso_id = rid
            return True
        except IntegrityError:
            continue
    return False


def reservar(
    db: Session,
    pey: ClientePeyBase,
    settings: Settings,
    *,
    servicio_id: int,
    inicio: datetime,
    nombre: str,
    contacto: str,
    canal: str = "qr",
    telefono: str | None = None,
    pago: str = "anticipo",
) -> ResultadoReserva:
    if not settings.cobros_activos:
        raise ReservasPausadas("Las reservas están en pausa por ahora. Intenta más tarde o llama al negocio.")
    servicio = db.get(Servicio, servicio_id)
    if servicio is None or not servicio.activo:
        raise DatoInvalido("Servicio no encontrado.")
    if pago not in ("anticipo", "total"):
        raise DatoInvalido("Modalidad de pago inválida.")
    if canal not in ("qr", "push"):
        raise DatoInvalido("Canal de cobro inválido.")
    if canal == "push":
        if not settings.push_habilitado:
            raise DatoInvalido("El cobro por notificación push no está habilitado.")
        if not telefono or not telefono.isdigit() or len(telefono) != 10:
            raise DatoInvalido("El teléfono debe tener 10 dígitos.")
    validar_horario(settings, servicio, inicio)

    contacto_norm = contacto.strip().lower()
    pendientes = db.scalar(
        select(func.count()).select_from(Cita).where(
            func.lower(Cita.cliente_contacto) == contacto_norm,
            Cita.estado == EstadoCita.PENDIENTE_PAGO.value,
        )
    )
    if pendientes and pendientes >= settings.max_pendientes_por_contacto:
        raise LimitePendientes("Ya tienes reservas esperando pago. Págalas o espera a que venzan.")

    calculo = calcular_precio_detallado(servicio, inicio, promos_activas_del_dia(db, inicio.date()))
    precio, anticipo = calculo.precio_cts, calculo.anticipo_cts
    monto = precio if pago == "total" else anticipo  # lo que se cobra ahora por CoDi
    ahora = ahora_utc()
    bl = bloques(inicio, servicio.duracion_min, settings.slot_min)
    recursos = [r.id for r in db.scalars(select(Recurso).where(Recurso.activo.is_(True)).order_by(Recurso.id))]

    # 1) Apartar el horario ANTES de cobrar (la base de datos decide quién gana).
    cita: Cita | None = None
    for rid in recursos:
        try:
            with db.begin_nested():
                candidata = Cita(
                    codigo=secrets.token_urlsafe(8),
                    servicio_id=servicio.id,
                    recurso_id=rid,
                    cliente_nombre=nombre.strip(),
                    cliente_contacto=contacto.strip(),
                    inicio=inicio,
                    fin=inicio + timedelta(minutes=servicio.duracion_min),
                    estado=EstadoCita.PENDIENTE_PAGO.value,
                    precio_cts=precio,
                    anticipo_cts=anticipo,
                    pago_total=(pago == "total"),
                    descuento_cts=calculo.descuento_cts,
                    promo_id=calculo.promo.id if calculo.promo else None,
                    vence_en=ahora + timedelta(seconds=settings.hold_seconds + settings.grace_seconds + 60),
                )
                db.add(candidata)
                db.flush()
                for b in bl:
                    db.add(Ocupacion(recurso_id=rid, slot_inicio=b, cita_id=candidata.id))
                db.flush()
            cita = candidata
            break
        except IntegrityError:
            continue
    if cita is None:
        raise ConflictoHorario("Ese horario se acaba de ocupar. Elige otro.")
    extra = f", promo #{calculo.promo.id} -{calculo.promo.descuento_pct}%" if calculo.promo else ""
    registrar_evento(db, cita.id, "CITA_CREADA", f"{servicio.nombre} {inicio:%Y-%m-%d %H:%M}, {pago} {monto / 100:.2f}{extra}")
    db.commit()

    # 2) Crear el cobro en pey (fuera de la transacción: llamada de red).
    num_ref = str(cita.id % 10_000_000)
    concepto = f"{'Pago' if pago == 'total' else 'Anticipo'} cita {cita.id}"
    try:
        if canal == "qr":
            qr = pey.crear_qr(monto, concepto, num_ref, settings.hold_seconds)
            qr_id, tx_id, qr_string = qr.id, None, qr.qr_string
        else:
            push = pey.crear_push(monto, telefono or "", concepto, num_ref, settings.hold_seconds)
            qr_id, tx_id, qr_string = None, push.transaction_id, None
        expira = ahora_utc() + timedelta(seconds=settings.hold_seconds)
        cobro = Cobro(
            cita_id=cita.id,
            canal=canal,
            monto_cts=monto,
            num_ref=num_ref,
            qr_id=qr_id,
            transaction_id=tx_id,
            qr_string=qr_string,
            estado="pendiente",
            expira_en=expira,
        )
        db.add(cobro)
        cita.vence_en = expira + timedelta(seconds=settings.grace_seconds)
        registrar_evento(db, cita.id, "COBRO_CREADO", f"canal={canal} monto={monto / 100:.2f} ref={qr_id or tx_id}")
        db.commit()
    except Exception as exc:
        db.rollback()
        cita = db.get(Cita, cita.id)
        if cita is not None and cita.estado == EstadoCita.PENDIENTE_PAGO.value:
            avanzar_estado(db, cita, Disparador.FALLAR_COBRO, f"No se pudo crear el cobro: {exc}")
            liberar(db, cita.id)
            db.commit()
        if isinstance(exc, ErrorPey):
            raise
        raise ErrorPey(f"No se pudo registrar el cobro: {exc}") from exc

    return ResultadoReserva(cita=cita, cobro=cobro)
