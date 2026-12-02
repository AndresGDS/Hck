"""Expiración, consulta de respaldo y pagos tardíos."""
from datetime import timedelta

from sqlalchemy import func, select

from app.estados import Disparador, EstadoCita, TransicionInvalida, avanzar_estado
from app.models import Cita, Cobro, Evento, Ocupacion, ahora_utc
from app.pey import TransaccionPey
from app.servicios import pagos
from tests.conftest import evento_qr, firmar, horario, reservar_api


def _vencer(factory):
    with factory() as db:
        for c in db.scalars(select(Cita)):
            c.vence_en = ahora_utc() - timedelta(seconds=5)
        db.commit()


def _expirar(factory, settings, pey):
    with factory() as db:
        return pagos.expirar_vencidas(db, settings, pey)


def _estado(factory):
    with factory() as db:
        return db.scalar(select(Cita.estado))


def test_cita_sin_pago_expira_y_libera_el_horario(client, factory, settings, pey):
    reservar_api(client)
    assert _expirar(factory, settings, pey) == 0  # todavía vigente
    _vencer(factory)
    assert _expirar(factory, settings, pey) == 1
    assert _estado(factory) == "EXPIRADA"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Ocupacion)) == 0
        assert db.scalar(select(Cobro.estado)) == "expirado"
    # El mismo horario puede reservarlo otra persona
    assert reservar_api(client, contacto="otra@x.mx").status_code == 201


def test_si_pey_ya_cobro_la_cita_no_se_expira(client, factory, settings, pey):
    reservar_api(client)
    qr_id = pey.qrs[0]["id"]
    pey.transacciones[qr_id] = [TransaccionPey(id="TX-RESPALDO", status="PAID", amount_cts=1000, date_paid=1)]
    _vencer(factory)
    assert _expirar(factory, settings, pey) == 0
    assert _estado(factory) == "CONFIRMADA"


def test_consulta_de_respaldo_confirma_sin_webhook(client, factory, settings, pey):
    reservar_api(client)
    qr_id = pey.qrs[0]["id"]
    with factory() as db:
        assert pagos.reconciliar_pendientes(db, settings, pey) == 0  # aún no hay pago
    pey.transacciones[qr_id] = [
        TransaccionPey(id="TX-PEND", status="PENDING", amount_cts=1000),
        TransaccionPey(id="TX-OK", status="PAID", amount_cts=1000, date_paid=5),
    ]
    with factory() as db:
        assert pagos.reconciliar_pendientes(db, settings, pey) == 1
    assert _estado(factory) == "CONFIRMADA"
    with factory() as db:
        assert pagos.reconciliar_pendientes(db, settings, pey) == 0  # idempotente


def test_si_no_se_puede_verificar_con_pey_se_espera_antes_de_expirar(client, factory, settings, pey):
    reservar_api(client)
    _vencer(factory)
    pey.falla_consulta = True
    assert _expirar(factory, settings, pey) == 0
    assert _estado(factory) == "PENDIENTE_PAGO"  # no se arriesga a expirar un pago en camino
    with factory() as db:
        c = db.scalar(select(Cita))
        c.vence_en = ahora_utc() - timedelta(seconds=settings.espera_extra_si_pey_falla_seg + 10)
        db.commit()
    assert _expirar(factory, settings, pey) == 1
    assert _estado(factory) == "EXPIRADA"


def test_pago_tardio_reactiva_la_cita_si_el_horario_sigue_libre(client, factory, settings, pey):
    reservar_api(client)
    qr_id = pey.qrs[0]["id"]
    _vencer(factory)
    _expirar(factory, settings, pey)
    raw, headers = firmar(evento_qr(qr_id, 10.0))
    r = client.post("/webhooks/pey", content=raw, headers=headers)
    assert r.json()["resultado"] == "pago_tardio_reactivada"
    assert _estado(factory) == "CONFIRMADA"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Ocupacion)) == 1


def test_pago_tardio_con_horario_ocupado_va_a_revision_manual(client, factory, settings, pey):
    reservar_api(client, contacto="tardio@x.mx")
    qr_id = pey.qrs[0]["id"]
    _vencer(factory)
    _expirar(factory, settings, pey)
    # dos personas ocupan las dos sillas a esa hora
    assert reservar_api(client, contacto="a@x.mx").status_code == 201
    assert reservar_api(client, contacto="b@x.mx").status_code == 201
    raw, headers = firmar(evento_qr(qr_id, 10.0))
    r = client.post("/webhooks/pey", content=raw, headers=headers)
    assert r.json()["resultado"] == "revision_manual"
    with factory() as db:
        original = db.scalar(select(Cita).where(Cita.cliente_contacto == "tardio@x.mx"))
        assert original.estado == "REVISION_MANUAL"
        assert db.scalar(select(func.count()).select_from(Evento).where(Evento.tipo == "ESTADO_REVISION_MANUAL")) == 1


def test_transiciones_validas_e_invalidas(client, factory):
    reservar_api(client)
    with factory() as db:
        cita = db.scalar(select(Cita))
        try:
            avanzar_estado(db, cita, Disparador.COMPLETAR)
            raise AssertionError("debió fallar")
        except TransicionInvalida:
            pass
        assert db.scalar(select(func.count()).select_from(Evento).where(Evento.tipo == "TRANSICION_INVALIDA")) == 1
        cita = db.scalar(select(Cita))
        avanzar_estado(db, cita, Disparador.PAGO_CONFIRMADO)
        db.commit()
        assert cita.estado == EstadoCita.CONFIRMADA.value
        avanzar_estado(db, cita, Disparador.COMPLETAR)
        assert cita.estado == EstadoCita.COMPLETADA.value
        try:
            avanzar_estado(db, cita, Disparador.CANCELAR)
            raise AssertionError("debió fallar")
        except TransicionInvalida:
            pass
