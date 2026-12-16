"""Cobros que genera el dueño sobre una cita: el saldo restante o un cargo extra.

El dueño inicia estos cobros, así que tienen más guardas que la reserva: tope por cobro, interruptor de
emergencia, un solo cobro pendiente por cita (lo garantiza la base de datos) y monto/concepto fijados por
el servidor. El modelo de lenguaje NUNCA llama a `crear` por su cuenta: solo lo hace una acción explícita
y confirmada del dueño (botón del panel o código de confirmación en Telegram).
"""
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.estados import EstadoCita, registrar_evento
from app.models import Cita, Cobro, Servicio, ahora_utc
from app.pey import ClientePeyBase, ErrorPey

TIPOS = ("saldo", "extra")
ESTADOS_COBRABLES = (EstadoCita.CONFIRMADA.value, EstadoCita.COMPLETADA.value)
MONTO_MIN_CTS = 100


class ErrorCobroDueno(Exception):
    codigo_http = 422


class CobroNoPermitido(ErrorCobroDueno):
    codigo_http = 409


class CobroPausado(ErrorCobroDueno):
    codigo_http = 503


def normalizar_telefono(texto: str | None) -> str | None:
    """Devuelve 10 dígitos o None. Acepta +52, 52, espacios, guiones y paréntesis."""
    if not texto:
        return None
    d = re.sub(r"\D", "", texto)
    if len(d) == 12 and d.startswith("52"):
        d = d[2:]
    elif len(d) == 13 and d.startswith("521"):
        d = d[3:]
    return d if len(d) == 10 else None


@dataclass
class Propuesta:
    cita: Cita | None
    tipo: str
    monto_cts: int
    concepto: str
    saldo_cts: int
    servicio: str

    def resumen(self) -> str:
        if self.cita is None:
            return f"{self.concepto}: ${self.monto_cts / 100:,.2f}"
        return f"{self.concepto}: ${self.monto_cts / 100:,.2f} a {self.cita.cliente_nombre} (cita del {self.cita.inicio:%d/%m %H:%M})"


def pagado_cts(db: Session, cita_id: int) -> int:
    """Lo ya pagado a cuenta del precio del servicio (anticipo + saldos). Los extras no cuentan."""
    return int(db.scalar(
        select(func.coalesce(func.sum(Cobro.monto_cts), 0)).where(
            Cobro.cita_id == cita_id, Cobro.estado == "pagado", Cobro.tipo.in_(("anticipo", "saldo"))
        )
    ) or 0)


def saldo_cts(db: Session, cita: Cita) -> int:
    return max(cita.precio_cts - pagado_cts(db, cita.id), 0)


def tope_cts(settings: Settings) -> int:
    return settings.cobro_dueno_max_pesos * 100


def cobro_pendiente(db: Session, cita_id: int) -> Cobro | None:
    return db.scalar(select(Cobro).where(Cobro.cita_id == cita_id, Cobro.tipo != "anticipo", Cobro.estado == "pendiente"))


def preparar(db: Session, settings: Settings, cita: Cita, tipo: str, monto_cts: int | None = None, concepto: str = "") -> Propuesta:
    """Valida y devuelve lo que se cobraría. No crea nada."""
    if not settings.cobros_activos:
        raise CobroPausado("Los cobros están pausados. Reactívalos en el panel para continuar.")
    if tipo not in TIPOS:
        raise ErrorCobroDueno("Tipo de cobro inválido: usa «saldo» o «extra».")
    if cita.estado not in ESTADOS_COBRABLES:
        raise CobroNoPermitido(f"No se puede cobrar una cita en estado {cita.estado}.")
    if cobro_pendiente(db, cita.id) is not None:
        raise CobroNoPermitido("Esta cita ya tiene un cobro pendiente. Espera a que se pague o venza.")
    saldo = saldo_cts(db, cita)
    servicio = db.get(Servicio, cita.servicio_id)
    nombre_servicio = servicio.nombre if servicio else "servicio"
    concepto = " ".join((concepto or "").split())[:60]
    if tipo == "saldo":
        if saldo <= 0:
            raise CobroNoPermitido("Esta cita ya está pagada por completo.")
        monto = saldo if monto_cts is None else int(monto_cts)
        if monto > saldo:
            raise ErrorCobroDueno(f"El monto no puede ser mayor al saldo pendiente (${saldo / 100:,.2f}).")
        concepto = concepto or f"Saldo {nombre_servicio}"
    else:
        if monto_cts is None:
            raise ErrorCobroDueno("Indica el monto del cobro extra.")
        monto = int(monto_cts)
        if len(concepto) < 3:
            raise ErrorCobroDueno("Describe el cobro extra (por ejemplo, «tinte adicional»).")
    if monto < MONTO_MIN_CTS:
        raise ErrorCobroDueno("El monto mínimo es $1.00.")
    if monto > tope_cts(settings):
        raise ErrorCobroDueno(f"Supera el tope por cobro (${settings.cobro_dueno_max_pesos:,}). Súbelo con COBRO_DUENO_MAX_PESOS si es necesario.")
    return Propuesta(cita=cita, tipo=tipo, monto_cts=monto, concepto=concepto, saldo_cts=saldo, servicio=nombre_servicio)


def crear(
    db: Session, pey: ClientePeyBase, settings: Settings, cita: Cita, tipo: str,
    monto_cts: int | None = None, concepto: str = "", canal: str = "qr", telefono: str | None = None,
    origen: str = "panel",
) -> Cobro:
    """Crea el cobro en pey y lo registra. Lanza ErrorCobroDueno o ErrorPey."""
    if canal not in ("qr", "push"):
        raise ErrorCobroDueno("Canal de cobro inválido.")
    telefono = normalizar_telefono(telefono) if telefono else None
    if canal == "push" and not telefono:
        raise ErrorCobroDueno("Para enviar el cobro al celular necesito el teléfono de 10 dígitos.")
    # Serializa dos clics seguidos sobre la misma cita.
    db.execute(select(Cita.id).where(Cita.id == cita.id).with_for_update())
    db.refresh(cita)
    p = preparar(db, settings, cita, tipo, monto_cts, concepto)

    # Se guarda primero una fila reservando el turno (la base de datos impide un segundo pendiente).
    cobro = Cobro(
        codigo=secrets.token_urlsafe(8),
        cita_id=cita.id, tipo=p.tipo, concepto=p.concepto, canal=canal, monto_cts=p.monto_cts, origen=origen,
        num_ref=str(cita.id % 10_000_000), estado="pendiente",
        expira_en=ahora_utc() + timedelta(seconds=settings.cobro_dueno_expira_seg),
    )
    try:
        db.add(cobro)
        db.flush()
    except IntegrityError:
        db.rollback()
        raise CobroNoPermitido("Esta cita ya tiene un cobro pendiente. Espera a que se pague o venza.")
    cobro_id = cobro.id
    db.commit()

    texto = f"{p.concepto} - {settings.negocio_nombre}"[:80]
    try:
        if canal == "qr":
            qr = pey.crear_qr(p.monto_cts, texto, cobro.num_ref, settings.cobro_dueno_expira_seg)
            cobro.qr_id, cobro.qr_string = qr.id, qr.qr_string
        else:
            push = pey.crear_push(p.monto_cts, telefono or "", texto, cobro.num_ref, settings.cobro_dueno_expira_seg)
            cobro.transaction_id = push.transaction_id
        registrar_evento(db, cita.id, f"COBRO_{p.tipo.upper()}_CREADO", f"cobro={cobro_id} canal={canal} monto={p.monto_cts / 100:.2f} concepto={p.concepto}")
        db.commit()
    except Exception as exc:
        db.rollback()
        fallido = db.get(Cobro, cobro_id)
        if fallido is not None:
            fallido.estado = "fallido"  # libera el turno; si pey sí lo creó, un pago tardío igual se concilia por su id
            registrar_evento(db, cita.id, "COBRO_DUENO_FALLIDO", str(exc)[:300])
            db.commit()
        if isinstance(exc, ErrorPey):
            raise
        raise ErrorPey(f"No se pudo registrar el cobro: {exc}") from exc
    return cobro


def cancelar(db: Session, cobro: Cobro) -> Cobro:
    """El dueño anula un cobro pendiente que aún no se ha pagado."""
    if cobro.tipo == "anticipo":
        raise CobroNoPermitido("El anticipo se gestiona desde la cita.")
    db.execute(select(Cobro.id).where(Cobro.id == cobro.id).with_for_update())
    db.refresh(cobro)
    if cobro.estado != "pendiente":
        raise CobroNoPermitido(f"El cobro ya está {cobro.estado}.")
    cobro.estado = "cancelado"
    registrar_evento(db, cobro.cita_id, "COBRO_DUENO_CANCELADO", f"{cobro.tipo} {cobro.monto_cts / 100:.2f}")
    db.commit()
    return cobro


# ------------------------------------------------------------------ cobros libres (sin cita)
def preparar_libre(db: Session, settings: Settings, monto_cts: int, concepto: str = "", canal: str = "qr", telefono: str | None = None) -> Propuesta:
    """Valida un cobro suelto: un monto a cobrar por QR o por push a un teléfono. No crea nada."""
    if not settings.cobros_activos:
        raise CobroPausado("Los cobros están pausados. Reactívalos en el panel para continuar.")
    if canal not in ("qr", "push"):
        raise ErrorCobroDueno("Canal de cobro inválido.")
    monto = int(monto_cts)
    if monto < MONTO_MIN_CTS:
        raise ErrorCobroDueno("El monto mínimo es $1.00.")
    if monto > tope_cts(settings):
        raise ErrorCobroDueno(f"Supera el tope por cobro (${settings.cobro_dueno_max_pesos:,}). Súbelo con COBRO_DUENO_MAX_PESOS si es necesario.")
    if canal == "push":
        if normalizar_telefono(telefono) is None:
            raise ErrorCobroDueno("El teléfono debe tener 10 dígitos (puede llevar +52).")
        if db.scalar(select(Cobro.id).where(Cobro.tipo == "libre", Cobro.estado == "pendiente", Cobro.telefono == normalizar_telefono(telefono))):
            raise CobroNoPermitido("Ya hay un cobro pendiente para ese teléfono. Espera a que se pague o venza.")
    concepto = " ".join((concepto or "").split())[:60] or "Cobro"
    return Propuesta(cita=None, tipo="libre", monto_cts=monto, concepto=concepto, saldo_cts=0, servicio="")


def crear_libre(
    db: Session, pey: ClientePeyBase, settings: Settings, monto_cts: int, concepto: str = "",
    canal: str = "qr", telefono: str | None = None, origen: str = "panel",
) -> Cobro:
    tel = normalizar_telefono(telefono) if canal == "push" else None
    p = preparar_libre(db, settings, monto_cts, concepto, canal, tel)
    cobro = Cobro(
        codigo=secrets.token_urlsafe(8),
        cita_id=None, tipo="libre", concepto=p.concepto, canal=canal, monto_cts=p.monto_cts, telefono=tel, origen=origen,
        num_ref="0", estado="pendiente", expira_en=ahora_utc() + timedelta(seconds=settings.cobro_dueno_expira_seg),
    )
    try:
        db.add(cobro)
        db.flush()
    except IntegrityError:
        db.rollback()
        raise CobroNoPermitido("Ya hay un cobro pendiente para ese teléfono. Espera a que se pague o venza.")
    cobro.num_ref = str(cobro.id % 10_000_000)
    cobro_id = cobro.id
    db.commit()

    texto = f"{p.concepto} - {settings.negocio_nombre}"[:80]
    try:
        if canal == "qr":
            qr = pey.crear_qr(p.monto_cts, texto, cobro.num_ref, settings.cobro_dueno_expira_seg)
            cobro.qr_id, cobro.qr_string = qr.id, qr.qr_string
        else:
            push = pey.crear_push(p.monto_cts, tel or "", texto, cobro.num_ref, settings.cobro_dueno_expira_seg)
            cobro.transaction_id = push.transaction_id
        registrar_evento(db, None, "COBRO_LIBRE_CREADO", f"cobro={cobro_id} canal={canal} monto={p.monto_cts / 100:.2f} origen={origen} concepto={p.concepto}")
        db.commit()
    except Exception as exc:
        db.rollback()
        fallido = db.get(Cobro, cobro_id)
        if fallido is not None:
            fallido.estado = "fallido"
            registrar_evento(db, None, "COBRO_DUENO_FALLIDO", f"cobro={cobro_id} {str(exc)[:300]}")
            db.commit()
        if isinstance(exc, ErrorPey):
            raise
        raise ErrorPey(f"No se pudo registrar el cobro: {exc}") from exc
    return cobro
