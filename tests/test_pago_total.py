"""El cliente elige qué paga por CoDi: solo el anticipo o el total."""
from sqlalchemy import select

from app.models import Cita, Cobro, Evento
from tests.conftest import evento_qr, firmar, reservar_api


def _webhook(client, qr_id, monto):
    raw, headers = firmar(evento_qr(qr_id, monto))
    return client.post("/webhooks/pey", content=raw, headers=headers)


def test_por_defecto_se_cobra_el_anticipo_y_queda_saldo_en_local(client, pey):
    c = reservar_api(client).json()
    assert pey.qrs[0]["monto_cts"] == 1000
    assert (c["pago"], c["cobrado_ahora"], c["saldo_local"]) == ("anticipo", "10.00", "10.00")


def test_pago_total_cobra_el_precio_completo_y_no_deja_saldo(client, pey, factory):
    c = reservar_api(client, pago="total").json()
    assert pey.qrs[0]["monto_cts"] == 2000 and pey.qrs[0]["concepto"].startswith("Pago")
    assert (c["pago"], c["cobrado_ahora"], c["saldo_local"], c["anticipo"]) == ("total", "20.00", "0.00", "10.00")
    r = _webhook(client, pey.qrs[0]["id"], 20.0)
    assert r.json()["resultado"] == "confirmada"
    final = client.get(f"/api/citas/{c['codigo']}").json()
    assert final["estado"] == "CONFIRMADA" and final["pago"] == "total" and final["saldo_local"] == "0.00"
    with factory() as db:
        assert db.scalar(select(Cobro.monto_cts)) == 2000


def test_pagar_solo_el_anticipo_en_un_cobro_total_no_confirma(client, pey, factory):
    c = reservar_api(client, pago="total").json()
    r = _webhook(client, pey.qrs[0]["id"], 10.0)
    assert r.json()["resultado"] != "confirmada"
    assert client.get(f"/api/citas/{c['codigo']}").json()["estado"] != "CONFIRMADA"
    with factory() as db:
        assert db.scalar(select(Evento.tipo).where(Evento.tipo == "MONTO_DISTINTO")) == "MONTO_DISTINTO"


def test_pago_total_con_promocion_cobra_el_precio_descontado(client, pey, factory, settings):
    from datetime import time
    from app.models import Promocion
    from tests.conftest import dia_habil
    dia = dia_habil()
    with factory() as db:
        db.add(Promocion(estado="ACTIVA", fecha=dia, hora_inicio=time(10, 0), hora_fin=time(19, 0), descuento_pct=10,
                         ocupacion_esperada_pct=10, ocupacion_actual_pct=0, datos_sinteticos=False, motivo="t", origen="reglas"))
        db.commit()
    c = reservar_api(client, inicio=f"{dia.isoformat()}T11:00", pago="total").json()
    assert pey.qrs[0]["monto_cts"] == 1800 and c["cobrado_ahora"] == "18.00" and c["saldo_local"] == "0.00"


def test_modalidad_invalida_se_rechaza_y_no_cobra(client, pey):
    assert reservar_api(client, pago="regalo").status_code == 422
    assert pey.qrs == []
