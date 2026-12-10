"""Conciliación de pagos: webhook, consulta de respaldo y expiración. Todo es idempotente."""
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.estados import Disparador, EstadoCita, avanzar_estado, registrar_evento
from app.models import Cita, Cobro, Pago, Servicio, WebhookEvento, ahora_utc
from app.pey import ClientePeyBase, ErrorPey, WebhookPago
from app.servicios.agenda import liberar, ocupar

logger = logging.getLogger(__name__)


def aplicar_pago(
    db: Session,
    settings: Settings,
    cobro_id: int,
    transaction_id: str,
    monto_cts: int,
    fecha_pago: int,
    origen: str,
) -> str:
    """Registra una transacción recibida y concilia la cita. Seguro ante repeticiones y concurrencia.

    Devuelve: ya_registrado | confirmada | pago_tardio_reactivada | pago_duplicado | revision_manual | sin_cambio
    """
    # Bloqueo de fila del cobro: serializa webhook, consulta de respaldo y expiración.
    cobro = db.execute(select(Cobro).where(Cobro.id == cobro_id).with_for_update()).scalar_one()
    if db.scalar(select(Pago.id).where(Pago.transaction_id == transaction_id)) is not None:
        return "ya_registrado"
    cita = db.get(Cita, cobro.cita_id) if cobro.cita_id is not None else None
    if cita is not None:
        db.refresh(cita)
    pago = Pago(transaction_id=transaction_id, cobro_id=cobro.id, monto_cts=monto_cts, fecha_pago=fecha_pago, origen=origen)
    try:
        with db.begin_nested():
            db.add(pago)
            db.flush()
    except IntegrityError:
        return "ya_registrado"

    detalle_base = f"txn={transaction_id} monto={monto_cts / 100:.2f} origen={origen}"

    if cobro.tipo != "anticipo":
        return _aplicar_pago_dueno(db, cobro, cita, pago, monto_cts, detalle_base)

    # Un mismo QR puede pagarse varias veces mientras no expire (documentación de pey).
    if cobro.estado == "pagado":
        pago.anomalia = "pago_duplicado"
        registrar_evento(db, cita.id, "PAGO_DUPLICADO", f"Segundo pago sobre un cobro ya pagado; devolver manualmente. {detalle_base}")
        return "pago_duplicado"

    if monto_cts != cobro.monto_cts:
        pago.anomalia = "monto_distinto"
        cobro.estado = "monto_distinto"
        registrar_evento(db, cita.id, "MONTO_DISTINTO", f"Esperado {cobro.monto_cts / 100:.2f}. {detalle_base}")
        if cita.estado in (EstadoCita.PENDIENTE_PAGO.value, EstadoCita.EXPIRADA.value):
            avanzar_estado(db, cita, Disparador.PAGO_ANOMALO, "Monto recibido distinto al cobrado.")
        return "revision_manual"

    ahora = ahora_utc()
    if cita.estado == EstadoCita.PENDIENTE_PAGO.value:
        cobro.estado = "pagado"
        cobro.pagado_en = ahora
        avanzar_estado(db, cita, Disparador.PAGO_CONFIRMADO, detalle_base)
        return "confirmada"

    if cita.estado == EstadoCita.EXPIRADA.value:
        cobro.estado = "pagado"
        cobro.pagado_en = ahora
        servicio = db.get(Servicio, cita.servicio_id)
        if servicio is not None and ocupar(db, settings, cita, servicio):
            avanzar_estado(db, cita, Disparador.PAGO_TARDIO_OK, f"Pago tardío; horario aún libre. {detalle_base}")
            return "pago_tardio_reactivada"
        pago.anomalia = "horario_ocupado"
        avanzar_estado(db, cita, Disparador.PAGO_ANOMALO, f"Pago tardío y el horario ya no está libre; reembolsar. {detalle_base}")
        return "revision_manual"

    if cita.estado in (EstadoCita.CANCELADA.value, EstadoCita.FALLIDA.value):
        cobro.estado = "pagado"
        cobro.pagado_en = ahora
        pago.anomalia = "cita_no_activa"
        avanzar_estado(db, cita, Disparador.PAGO_ANOMALO, f"Pago recibido para una cita {cita.estado}. {detalle_base}")
        return "revision_manual"

    pago.anomalia = "estado_inesperado"
    registrar_evento(db, cita.id, "PAGO_ESTADO_INESPERADO", f"Cita en {cita.estado}. {detalle_base}")
    return "sin_cambio"


def _aplicar_pago_dueno(db: Session, cobro: Cobro, cita: Cita | None, pago: Pago, monto_cts: int, detalle: str) -> str:
    """Saldo, extra o cobro libre del dueño. No toca el estado de ninguna cita: solo concilia el dinero."""
    cita_id = cita.id if cita is not None else None
    if cobro.estado == "pagado":
        pago.anomalia = "pago_duplicado"
        registrar_evento(db, cita_id, "PAGO_DUPLICADO", f"Segundo pago sobre un cobro de {cobro.tipo} ya pagado; devolver manualmente. {detalle}")
        return "pago_duplicado"
    if monto_cts != cobro.monto_cts:
        pago.anomalia = "monto_distinto"
        cobro.estado = "monto_distinto"
        registrar_evento(db, cita_id, "MONTO_DISTINTO", f"Cobro de {cobro.tipo}: esperado {cobro.monto_cts / 100:.2f}. {detalle}")
        return "revision_manual"
    # El dinero llegó: se acepta aunque el cobro hubiera vencido o el dueño lo hubiera cancelado.
    previo = cobro.estado
    cobro.estado = "pagado"
    cobro.pagado_en = ahora_utc()
    if previo != "pendiente":
        pago.anomalia = f"pago_sobre_{previo}"
    registrar_evento(db, cita_id, f"COBRO_{cobro.tipo.upper()}_PAGADO", f"cobro={cobro.id} {cobro.concepto}. {detalle}")
    return f"{cobro.tipo}_pagado"


def procesar_webhook(db: Session, settings: Settings, pey: ClientePeyBase, raw_body: bytes, headers: dict[str, str]) -> dict:
    """Valida firma, deduplica por `webhook-id` y concilia. Lanza ErrorFirma/ErrorPayload si no es válido."""
    ev: WebhookPago = pey.verificar_webhook(raw_body, headers)

    previo = db.get(WebhookEvento, ev.webhook_id) if ev.webhook_id else None
    if previo is not None and previo.procesado:
        return {"status": "ok", "resultado": "duplicado"}
    if previo is None and ev.webhook_id:
        try:
            db.add(WebhookEvento(webhook_id=ev.webhook_id, tipo=ev.tipo))
            db.commit()
        except IntegrityError:
            db.rollback()
            return {"status": "ok", "resultado": "duplicado"}

    if ev.tipo == "codi.qr.payment_received":
        cobro = db.scalar(select(Cobro).where(Cobro.qr_id == ev.codi_qr_id)) if ev.codi_qr_id else None
    else:
        cobro = db.scalar(select(Cobro).where(Cobro.transaction_id == ev.transaction_id))

    if cobro is None:
        registrar_evento(
            db, None, "WEBHOOK_SIN_COBRO",
            f"{ev.tipo} txn={ev.transaction_id} qr={ev.codi_qr_id} numRef={ev.num_ref} monto={ev.amount_cts / 100:.2f}",
        )
        resultado = "sin_cobro"
    else:
        resultado = aplicar_pago(db, settings, cobro.id, ev.transaction_id, ev.amount_cts, ev.date_paid, "webhook")

    if ev.webhook_id:
        marca = db.get(WebhookEvento, ev.webhook_id)
        if marca is not None:
            marca.procesado = True
    db.commit()
    return {"status": "ok", "resultado": resultado}


def reconciliar_cobro(db: Session, settings: Settings, pey: ClientePeyBase, cobro: Cobro) -> int:
    """Consulta a pey por pagos de este cobro (respaldo si el webhook no llegó). Devuelve pagos aplicados."""
    if cobro.canal == "qr" and cobro.qr_id:
        txs = pey.transacciones_de_qr(cobro.qr_id)
    elif cobro.transaction_id:
        tx = pey.transaccion(cobro.transaction_id)
        txs = [tx] if tx else []
    else:
        return 0
    aplicados = 0
    for tx in txs:
        if not tx.pagada:
            continue
        r = aplicar_pago(db, settings, cobro.id, tx.id, tx.amount_cts, tx.date_paid, "consulta")
        db.commit()
        if r != "ya_registrado":
            aplicados += 1
    return aplicados


def reconciliar_pendientes(db: Session, settings: Settings, pey: ClientePeyBase) -> int:
    cobros = db.scalars(
        select(Cobro).outerjoin(Cita, Cita.id == Cobro.cita_id).where(
            Cobro.estado == "pendiente",
            (Cita.estado == EstadoCita.PENDIENTE_PAGO.value) | (Cobro.tipo != "anticipo"),
        )
    ).all()
    total = 0
    for c in cobros:
        try:
            total += reconciliar_cobro(db, settings, pey, c)
        except ErrorPey as exc:
            db.rollback()
            logger.warning("No se pudo consultar el cobro %s: %s", c.id, exc)
    return total


def expirar_vencidas(db: Session, settings: Settings, pey: ClientePeyBase) -> int:
    """Libera horarios de citas sin pago. Antes de expirar, confirma con pey que no haya un pago en camino."""
    ahora = ahora_utc()
    vencidas = db.scalars(
        select(Cita).where(Cita.estado == EstadoCita.PENDIENTE_PAGO.value, Cita.vence_en < ahora)
    ).all()
    expiradas = 0
    for cita in vencidas:
        cobro = db.scalar(select(Cobro).where(Cobro.cita_id == cita.id, Cobro.tipo == "anticipo"))
        if cobro is not None and cobro.estado == "pendiente":
            try:
                reconciliar_cobro(db, settings, pey, cobro)
            except ErrorPey as exc:
                db.rollback()
                if ahora < cita.vence_en + timedelta(seconds=settings.espera_extra_si_pey_falla_seg):
                    logger.warning("No se pudo verificar el pago de la cita %s; se reintenta: %s", cita.id, exc)
                    continue
        # Bloqueo y revisión final: un webhook pudo confirmar la cita mientras tanto.
        if cobro is not None:
            db.execute(select(Cobro.id).where(Cobro.id == cobro.id).with_for_update())
        else:
            db.execute(select(Cita.id).where(Cita.id == cita.id).with_for_update())
        db.refresh(cita)
        if cita.estado != EstadoCita.PENDIENTE_PAGO.value:
            db.commit()
            continue
        if cobro is not None:
            db.refresh(cobro)
            if cobro.estado == "pendiente":
                cobro.estado = "expirado"
        avanzar_estado(db, cita, Disparador.VENCER, "Sin pago dentro del tiempo de espera; horario liberado.")
        liberar(db, cita.id)
        db.commit()
        expiradas += 1
    return expiradas


def expirar_cobros_dueno(db: Session, settings: Settings, pey: ClientePeyBase) -> int:
    """Vence los cobros del dueño (saldo/extra) sin pago. Antes consulta a pey por si el pago está en camino."""
    limite = ahora_utc() - timedelta(seconds=settings.grace_seconds)
    vencidos = db.scalars(
        select(Cobro).where(Cobro.tipo != "anticipo", Cobro.estado == "pendiente", Cobro.expira_en < limite)
    ).all()
    n = 0
    for cobro in vencidos:
        try:
            reconciliar_cobro(db, settings, pey, cobro)
        except ErrorPey as exc:
            db.rollback()
            logger.warning("No se pudo verificar el cobro %s antes de vencerlo; se reintenta: %s", cobro.id, exc)
            continue
        db.execute(select(Cobro.id).where(Cobro.id == cobro.id).with_for_update())
        db.refresh(cobro)
        if cobro.estado == "pendiente":
            cobro.estado = "expirado"
            registrar_evento(db, cobro.cita_id, "COBRO_DUENO_EXPIRADO", f"cobro={cobro.id} {cobro.tipo} {cobro.monto_cts / 100:.2f} {cobro.concepto}")
            n += 1
        db.commit()
    return n
