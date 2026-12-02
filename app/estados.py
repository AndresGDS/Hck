"""Máquina de estados de la cita. Es la ÚNICA vía para cambiar `Cita.estado`."""
from enum import Enum

from sqlalchemy.orm import Session

from app.models import Cita, Evento, ahora_utc


class EstadoCita(str, Enum):
    PENDIENTE_PAGO = "PENDIENTE_PAGO"
    CONFIRMADA = "CONFIRMADA"
    COMPLETADA = "COMPLETADA"
    NO_SHOW = "NO_SHOW"
    EXPIRADA = "EXPIRADA"
    CANCELADA = "CANCELADA"
    FALLIDA = "FALLIDA"  # no se pudo crear el cobro
    REVISION_MANUAL = "REVISION_MANUAL"


class Disparador(str, Enum):
    PAGO_CONFIRMADO = "PAGO_CONFIRMADO"
    PAGO_TARDIO_OK = "PAGO_TARDIO_OK"
    PAGO_ANOMALO = "PAGO_ANOMALO"
    VENCER = "VENCER"
    FALLAR_COBRO = "FALLAR_COBRO"
    CANCELAR = "CANCELAR"
    COMPLETAR = "COMPLETAR"
    MARCAR_NO_SHOW = "MARCAR_NO_SHOW"


E, D = EstadoCita, Disparador

TRANSICIONES: dict[tuple[EstadoCita, Disparador], EstadoCita] = {
    (E.PENDIENTE_PAGO, D.PAGO_CONFIRMADO): E.CONFIRMADA,
    (E.PENDIENTE_PAGO, D.VENCER): E.EXPIRADA,
    (E.PENDIENTE_PAGO, D.FALLAR_COBRO): E.FALLIDA,
    (E.PENDIENTE_PAGO, D.CANCELAR): E.CANCELADA,
    (E.PENDIENTE_PAGO, D.PAGO_ANOMALO): E.REVISION_MANUAL,
    (E.EXPIRADA, D.PAGO_TARDIO_OK): E.CONFIRMADA,
    (E.EXPIRADA, D.PAGO_ANOMALO): E.REVISION_MANUAL,
    (E.CANCELADA, D.PAGO_ANOMALO): E.REVISION_MANUAL,
    (E.FALLIDA, D.PAGO_ANOMALO): E.REVISION_MANUAL,
    (E.CONFIRMADA, D.COMPLETAR): E.COMPLETADA,
    (E.CONFIRMADA, D.MARCAR_NO_SHOW): E.NO_SHOW,
    (E.CONFIRMADA, D.CANCELAR): E.CANCELADA,
}

# Estados que mantienen el horario bloqueado en la agenda
ESTADOS_QUE_OCUPAN = {E.PENDIENTE_PAGO, E.CONFIRMADA, E.COMPLETADA, E.NO_SHOW, E.REVISION_MANUAL}


class TransicionInvalida(ValueError):
    pass


class CitaNoEncontrada(LookupError):
    pass


def registrar_evento(db: Session, cita_id: int | None, tipo: str, detalle: str = "") -> None:
    db.add(Evento(cita_id=cita_id, tipo=tipo, detalle=detalle[:2000]))


def avanzar_estado(db: Session, cita: Cita, disparador: Disparador, detalle: str = "") -> Cita:
    clave = (EstadoCita(cita.estado), disparador)
    nuevo = TRANSICIONES.get(clave)
    if nuevo is None:
        msg = f"Transición inválida: estado={cita.estado}, disparador={disparador.value}."
        cita_id = cita.id
        db.rollback()  # el intento fallido no debe arrastrar cambios a medias
        registrar_evento(db, cita_id, "TRANSICION_INVALIDA", f"{msg} {detalle}".strip())
        db.commit()
        raise TransicionInvalida(msg)
    anterior = cita.estado
    cita.estado = nuevo.value
    cita.actualizado_en = ahora_utc()
    registrar_evento(db, cita.id, f"ESTADO_{nuevo.value}", f"{anterior} -> {nuevo.value} ({disparador.value}). {detalle}".strip())
    return cita
