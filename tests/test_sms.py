"""Pruebas unitarias y de integracion para el servicio de SMS saliente (app/servicios/sms.py)."""
import base64
import logging
from datetime import datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.estados import EstadoCita, registrar_evento
from app.models import Cita, Cobro, Evento, SmsEnvio, SmsEstado, ahora_utc
from app.servicios import sms as sms_svc
from app.servicios.sms import (
    ClienteSMSMasivos,
    ClienteTwilioSMS,
    ErrorSMS,
    SMSBase,
    crear_sms,
    despachar_eventos,
    enmascarar_telefono,
    enviar_idempotente,
    inicializar_estado,
    limpiar_gsm7,
    notificar_cita_confirmada,
    notificar_cobro_link,
    notificar_cobro_pagado,
    ultimos_envios,
    url_pago_publico,
)


class SMSFalso(SMSBase):
    proveedor = "falso"

    def __init__(self, *, falla: bool = False, error_msg: str = "proveedor caido") -> None:
        self.enviados: list[tuple[str, str]] = []
        self.falla = falla
        self.error_msg = error_msg
        self._n = 0

    def enviar(self, telefono10: str, mensaje: str) -> str:
        if self.falla:
            raise ErrorSMS(self.error_msg)
        self._n += 1
        self.enviados.append((telefono10, mensaje))
        return f"MSG-{self._n:04d}"


def _es_ascii_imprimible(texto: str) -> bool:
    return all(32 <= ord(c) <= 126 for c in texto)


# ------------------------------------------------------------------ limpiar_gsm7 y utilidades
def test_limpiar_gsm7_acentos_signos_emojis_y_espacios():
    crudo = "¡Hola José Núñez! ¿Cómo estás?\n\tÁÉÍÓÚÜÑ áéíóúüñ 🎉🔥💇‍♀️  Listo\x00\x07"
    limpio = limpiar_gsm7(crudo)
    assert limpio == "Hola Jose Nunez! Como estas? AEIOUUN aeiouun Listo"
    assert _es_ascii_imprimible(limpio)
    assert len(limpio) <= 160
    # Caracteres fuera de GSM-7 basico (backtick, llaves, corchetes, ~, ^, |, \)
    limpio_ext = limpiar_gsm7("Salon `Rex` {VIP} [1] ~ ^ | \\ ok")
    for prohibido in ("`", "{", "}", "[", "]", "~", "^", "|", "\\"):
        assert prohibido not in limpio_ext


def test_limpiar_gsm7_trunca_a_160_caracteres_puro_ascii():
    largo = ("Confirmación de cita en Salón Peña — María José ✂️ " * 10)
    limpio = limpiar_gsm7(largo)
    assert len(limpio) <= 160
    assert limpio.endswith("...")
    assert _es_ascii_imprimible(limpio)

    sin_espacios = "á" * 220
    limpio2 = limpiar_gsm7(sin_espacios, max_len=160)
    assert len(limpio2) == 160
    assert limpio2 == ("a" * 157) + "..."
    assert _es_ascii_imprimible(limpio2)

    assert limpiar_gsm7("", 160) == ""
    assert limpiar_gsm7("hola", 0) == ""
    assert limpiar_gsm7("abcdef", 3) == "abc"


def test_enmascarar_telefono_y_url_pago_publico(settings):
    assert enmascarar_telefono("5512345678") == "55****5678"
    assert enmascarar_telefono("+52 55 1234 5678") == "55****5678"
    assert enmascarar_telefono("5215512345678") == "55****5678"
    assert enmascarar_telefono("") == ""
    assert enmascarar_telefono("1234") == "****"
    assert enmascarar_telefono("123456") == "******"

    cobro = Cobro(
        id=1, codigo="abcXYZ12", cita_id=None, tipo="libre", concepto="Venta",
        canal="qr", monto_cts=5000, num_ref="1", estado="pendiente",
        expira_en=ahora_utc() + timedelta(minutes=15),
    )
    settings.public_base_url = ""
    assert url_pago_publico(settings, cobro) == ""
    settings.public_base_url = "https://aparta.ejemplo.mx/"
    assert url_pago_publico(settings, cobro) == "https://aparta.ejemplo.mx/p/abcXYZ12"
    cobro.codigo = None
    assert url_pago_publico(settings, cobro) == ""


def test_crear_sms_fabrica():
    assert crear_sms(Settings(_env_file=None, sms_proveedor="ninguno")) is None
    assert crear_sms(Settings(_env_file=None, sms_proveedor="smsmasivos", sms_api_key="")) is None

    c1 = crear_sms(Settings(_env_file=None, sms_proveedor="smsmasivos", sms_api_key="clave-demo"))
    assert isinstance(c1, ClienteSMSMasivos)
    assert c1.proveedor == "smsmasivos"
    assert c1._sandbox is False
    c1.close()

    c1_sb = crear_sms(Settings(_env_file=None, sms_proveedor="smsmasivos", sms_api_key="clave-demo", sms_sandbox=True))
    assert isinstance(c1_sb, ClienteSMSMasivos)
    assert c1_sb._sandbox is True
    c1_sb.close()

    assert crear_sms(Settings(_env_file=None, sms_proveedor="twilio", sms_api_key="AC123", sms_api_secret="", sms_from="+525500000000")) is None
    c2 = crear_sms(Settings(_env_file=None, sms_proveedor="twilio", sms_api_key="AC123", sms_api_secret="tok", sms_from="+525500000000"))
    assert isinstance(c2, ClienteTwilioSMS)
    assert c2.proveedor == "twilio"
    c2.close()


# ------------------------------------------------------------------ proveedores HTTP (MockTransport)
def test_cliente_smsmasivos_envio_exitoso():
    captura: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captura["method"] = req.method
        captura["url"] = str(req.url)
        captura["apikey"] = req.headers.get("apikey")
        captura["form"] = parse_qs(req.content.decode("utf-8"))
        return httpx.Response(200, json={"success": True, "id": "smsm-98765"})

    cliente = ClienteSMSMasivos("mi-apikey-secreta", codigo_pais="52", transporte=httpx.MockTransport(handler))
    try:
        ext_id = cliente.enviar("5512345678", "Hola desde Aparta")
    finally:
        cliente.close()

    assert ext_id == "smsm-98765"
    assert captura["method"] == "POST"
    assert captura["url"] == "https://api.smsmasivos.com.mx/sms/send"
    assert captura["apikey"] == "mi-apikey-secreta"
    assert captura["form"] == {
        "message": ["Hola desde Aparta"],
        "numbers": ["5512345678"],
        "country_code": ["52"],
        "sandbox": ["0"],
    }


def test_cliente_smsmasivos_sandbox_flag():
    envios: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        envios.append(parse_qs(req.content.decode("utf-8")))
        return httpx.Response(200, json={"success": True, "id": "smsm-sb"})

    c_true = ClienteSMSMasivos("clave-demo", sandbox=True, transporte=httpx.MockTransport(handler))
    c_false = ClienteSMSMasivos("clave-demo", sandbox=False, transporte=httpx.MockTransport(handler))
    try:
        assert c_true.enviar("5512345678", "Prueba sandbox") == "smsm-sb"
        assert c_false.enviar("5512345678", "Prueba produccion") == "smsm-sb"
    finally:
        c_true.close()
        c_false.close()

    assert envios[0]["sandbox"] == ["1"]
    assert envios[1]["sandbox"] == ["0"]


def test_cliente_smsmasivos_errores_sin_filtrar_api_key():
    secreto = "SMSM_SUPER_SECRET_KEY_999"

    # 1) Respuesta JSON con success=False (incluso si el servidor hace eco de la llave)
    t_false = httpx.MockTransport(lambda req: httpx.Response(200, json={"success": False, "message": f"invalid key {secreto}"}))
    c1 = ClienteSMSMasivos(secreto, transporte=t_false)
    with pytest.raises(ErrorSMS) as exc1:
        c1.enviar("5512345678", "Prueba")
    assert secreto not in str(exc1.value)
    c1.close()

    # 2) HTTP 401
    t_401 = httpx.MockTransport(lambda req: httpx.Response(401, json={"error": f"unauthorized {secreto}"}))
    c2 = ClienteSMSMasivos(secreto, transporte=t_401)
    with pytest.raises(ErrorSMS) as exc2:
        c2.enviar("5512345678", "Prueba")
    assert secreto not in str(exc2.value)
    assert "401" in str(exc2.value)
    c2.close()

    # 3) Error de red
    def falla_red(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {secreto}")

    c3 = ClienteSMSMasivos(secreto, transporte=httpx.MockTransport(falla_red))
    with pytest.raises(ErrorSMS) as exc3:
        c3.enviar("5512345678", "Prueba")
    assert secreto not in str(exc3.value)
    assert exc3.value.__cause__ is None
    c3.close()


def test_cliente_twilio_envio_exitoso():
    captura: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captura["method"] = req.method
        captura["url"] = str(req.url)
        captura["auth"] = req.headers.get("authorization")
        captura["form"] = parse_qs(req.content.decode("utf-8"))
        return httpx.Response(201, json={"sid": "SM1234567890abcdef"})

    cliente = ClienteTwilioSMS(
        account_sid="AC_TEST_SID",
        auth_token="TWILIO_AUTH_SECRET_777",
        from_number="+15551234567",
        codigo_pais="52",
        transporte=httpx.MockTransport(handler),
    )
    try:
        sid = cliente.enviar("5512345678", "Confirmacion Aparta")
    finally:
        cliente.close()

    assert sid == "SM1234567890abcdef"
    assert captura["method"] == "POST"
    assert captura["url"] == "https://api.twilio.com/2010-04-01/Accounts/AC_TEST_SID/Messages.json"
    esperado_b64 = base64.b64encode(b"AC_TEST_SID:TWILIO_AUTH_SECRET_777").decode("ascii")
    assert captura["auth"] == f"Basic {esperado_b64}"
    assert captura["form"] == {
        "From": ["+15551234567"],
        "To": ["+525512345678"],
        "Body": ["Confirmacion Aparta"],
    }


def test_cliente_twilio_errores_sin_filtrar_auth_token():
    token = "TWILIO_ULTRA_SECRET_TOKEN_888"

    # 1) HTTP 400
    t_400 = httpx.MockTransport(lambda req: httpx.Response(400, json={"code": 21211, "message": f"bad number {token}"}))
    c1 = ClienteTwilioSMS("AC_SID", token, "+15550001111", transporte=t_400)
    with pytest.raises(ErrorSMS) as exc1:
        c1.enviar("5512345678", "Hola")
    assert token not in str(exc1.value)
    assert "400" in str(exc1.value)
    c1.close()

    # 2) Timeout de red
    def falla_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout {token}")

    c2 = ClienteTwilioSMS("AC_SID", token, "+15550001111", transporte=httpx.MockTransport(falla_timeout))
    with pytest.raises(ErrorSMS) as exc2:
        c2.enviar("5512345678", "Hola")
    assert token not in str(exc2.value)
    assert exc2.value.__cause__ is None
    c2.close()


# ------------------------------------------------------------------ enviar_idempotente
def test_enviar_idempotente_deduplicacion_validacion_y_failsafe(factory, caplog):
    sms_ok = SMSFalso()

    with factory() as db:
        # Correo / telefono invalido -> se omite sin enviar ni insertar
        assert enviar_idempotente(db, sms_ok, "k:correo", "ana@ejemplo.mx", "Hola") is None
        assert enviar_idempotente(db, sms_ok, "k:corto", "55123", "Hola") is None
        assert enviar_idempotente(db, sms_ok, "k:none", None, "Hola") is None
        assert len(sms_ok.enviados) == 0

        # Envio normal + normalizacion de telefono y GSM-7
        r1 = enviar_idempotente(db, sms_ok, "k:unico", "+52 55 1234 5678", "¡Confirmación lista! 🎉")
        assert r1 is not None
        assert r1.estado == "enviado"
        assert r1.telefono == "5512345678"
        assert r1.externo_id == "MSG-0001"
        assert r1.mensaje == "Confirmacion lista!"
        assert len(sms_ok.enviados) == 1

        # Repetir misma clave -> devuelve misma fila sin reenviar
        r2 = enviar_idempotente(db, sms_ok, "k:unico", "5512345678", "Otro texto")
        assert r2 is not None
        assert r2.id == r1.id
        assert len(sms_ok.enviados) == 1

        # Fallo del proveedor -> fail-safe (no lanza), registra estado='fallido' y enmascara telefono en log
        sms_err = SMSFalso(falla=True, error_msg="HTTP 503 servicio no disponible")
        with caplog.at_level(logging.WARNING, logger="app.servicios.sms"):
            r3 = enviar_idempotente(db, sms_err, "k:fallo", "5598765432", "Aviso importante")
        assert r3 is not None
        assert r3.estado == "fallido"
        assert "503" in r3.error
        assert "55****5432" in caplog.text
        assert "5598765432" not in caplog.text


# ------------------------------------------------------------------ helpers de notificacion
def _crear_cita(db, *, contacto="5512345678", sintetica=False, pago_total=False, precio_cts=30000, anticipo_cts=12000, codigo="CITATEST1"):
    inicio = datetime(2026, 5, 25, 14, 30)
    cita = Cita(
        codigo=codigo,
        servicio_id=1,
        recurso_id=1,
        cliente_nombre="María López",
        cliente_contacto=contacto,
        inicio=inicio,
        fin=inicio + timedelta(minutes=30),
        estado=EstadoCita.CONFIRMADA.value,
        precio_cts=precio_cts,
        anticipo_cts=anticipo_cts,
        pago_total=pago_total,
        sintetica=sintetica,
    )
    db.add(cita)
    db.commit()
    return cita


def test_notificaciones_alto_nivel(factory, settings):
    settings.negocio_nombre = "Salón Peña & Spa"
    settings.public_base_url = "https://aparta.mx/"
    sms = SMSFalso()

    with factory() as db:
        # 1) Cita confirmada con saldo pendiente
        cita = _crear_cita(db, codigo="AB12CD34", precio_cts=30000, anticipo_cts=12000)
        anticipo = Cobro(
            codigo="ant00001", cita_id=cita.id, tipo="anticipo", concepto="Anticipo Corte",
            canal="qr", monto_cts=12000, num_ref="1", estado="pagado",
            expira_en=ahora_utc() + timedelta(minutes=10), pagado_en=ahora_utc(),
        )
        db.add(anticipo)
        db.commit()

        env1 = notificar_cita_confirmada(db, settings, sms, cita)
        assert env1 is not None
        assert env1.estado == "enviado"
        assert env1.clave_idempotencia == f"cita_confirmada:{cita.id}"
        assert len(env1.mensaje) <= 160
        assert _es_ascii_imprimible(env1.mensaje)
        assert "Salon Pena & Spa" in env1.mensaje
        assert "25/05 14:30" in env1.mensaje
        assert "Corte" in env1.mensaje
        assert "AB12CD34" in env1.mensaje
        assert "$120.00" in env1.mensaje
        assert "Saldo $180.00" in env1.mensaje

        # 2) Cobro link (incluye URL /p/{codigo})
        cobro_saldo = Cobro(
            codigo="pagLINK9", cita_id=cita.id, tipo="saldo", concepto="Saldo Corte clásico",
            canal="qr", monto_cts=18000, num_ref="1", estado="pendiente",
            expira_en=ahora_utc() + timedelta(minutes=15),
        )
        db.add(cobro_saldo)
        db.commit()

        env2 = notificar_cobro_link(db, settings, sms, cobro_saldo, "5512345678")
        assert env2 is not None
        assert env2.estado == "enviado"
        assert env2.clave_idempotencia == f"cobro_link:{cobro_saldo.id}"
        assert len(env2.mensaje) <= 160
        assert _es_ascii_imprimible(env2.mensaje)
        assert "$180.00" in env2.mensaje
        assert "https://aparta.mx/p/pagLINK9" in env2.mensaje

        # 3) Cobro pagado (recibo con folio #id)
        env3 = notificar_cobro_pagado(db, settings, sms, cobro_saldo, "5512345678")
        assert env3 is not None
        assert env3.estado == "enviado"
        assert env3.clave_idempotencia == f"cobro_pagado:{cobro_saldo.id}"
        assert len(env3.mensaje) <= 160
        assert _es_ascii_imprimible(env3.mensaje)
        assert "$180.00" in env3.mensaje
        assert f"#{cobro_saldo.id}" in env3.mensaje


# ------------------------------------------------------------------ despachar_eventos y ultimos_envios
def test_despachar_eventos_omite_sinteticas_y_despacha_reales(factory, settings):
    settings.public_base_url = "https://aparta.mx"
    sms = SMSFalso()

    with factory() as db:
        # Cita sintetica: NO debe disparar SMS
        cita_sint = _crear_cita(db, contacto="5500001111", sintetica=True, codigo="SINT0001")
        registrar_evento(db, cita_sint.id, "ESTADO_CONFIRMADA", "historial sintetico")

        # Cita real: SI debe disparar confirmacion
        cita_real = _crear_cita(db, contacto="5511223344", sintetica=False, codigo="REAL0001", precio_cts=20000, anticipo_cts=20000, pago_total=True)
        registrar_evento(db, cita_real.id, "ESTADO_CONFIRMADA", "pago confirmado")

        # Cobro QR saldo creado -> debe enviar link de pago
        cobro_qr = Cobro(
            codigo="qrSaldo1", cita_id=cita_real.id, tipo="extra", concepto="Tinte adicional",
            canal="qr", monto_cts=5000, num_ref="2", estado="pendiente",
            expira_en=ahora_utc() + timedelta(minutes=15),
        )
        db.add(cobro_qr)
        db.flush()
        registrar_evento(db, cita_real.id, "COBRO_EXTRA_CREADO", f"cobro={cobro_qr.id} canal=qr monto=50.00")

        # Cobro push libre creado -> NO debe enviar link (el banco ya manda push), pero al pagarse SI manda recibo
        cobro_push = Cobro(
            codigo="puLibre1", cita_id=None, tipo="libre", telefono="5599887766", concepto="Shampoo",
            canal="push", monto_cts=9500, num_ref="3", estado="pagado",
            expira_en=ahora_utc() + timedelta(minutes=15), pagado_en=ahora_utc(),
        )
        db.add(cobro_push)
        db.flush()
        registrar_evento(db, None, "COBRO_LIBRE_CREADO", f"cobro={cobro_push.id} canal=push monto=95.00")
        registrar_evento(db, None, "COBRO_LIBRE_PAGADO", f"cobro={cobro_push.id} Shampoo.")
        db.commit()

        ultimo_evento = db.scalars(select(Evento.id).order_by(Evento.id.desc())).first()

    # Primer despacho: 3 SMS reales (confirmacion + link QR extra + recibo libre pagado)
    n1 = despachar_eventos(factory, settings, sms)
    assert n1 == 3
    assert len(sms.enviados) == 3
    assert all(tel != "5500001111" for tel, _ in sms.enviados)
    assert any("REAL0001" in msg for _, msg in sms.enviados)
    assert any("https://aparta.mx/p/qrSaldo1" in msg for _, msg in sms.enviados)
    assert any("Shampoo" in msg and "#" in msg for tel, msg in sms.enviados if tel == "5599887766")

    # Puntero avanzo al ultimo evento; segundo despacho no envia nada
    n2 = despachar_eventos(factory, settings, sms)
    assert n2 == 0
    assert len(sms.enviados) == 3

    with factory() as db:
        st = db.get(SmsEstado, 1)
        assert st is not None
        assert st.ultimo_evento_id == ultimo_evento

        # ultimos_envios devuelve telefonos enmascarados y fechas ISO UTC
        recientes = ultimos_envios(db, limite=10)
        assert len(recientes) == 3
        for item in recientes:
            assert "****" in item["telefono"]
            assert item["estado"] == "enviado"
            assert item["proveedor"] == "falso"
            assert len(item["mensaje"]) <= 160
            dt = datetime.fromisoformat(item["creado_en"])
            assert dt.tzinfo is not None


def test_inicializar_estado_al_final_omite_eventos_historicos(factory, settings):
    sms = SMSFalso()
    with factory() as db:
        cita = _crear_cita(db, contacto="5544332211", codigo="HIST0001")
        registrar_evento(db, cita.id, "ESTADO_CONFIRMADA", "evento viejo")
        db.commit()
        inicializar_estado(db, al_final=True)

    assert despachar_eventos(factory, settings, sms) == 0
    assert len(sms.enviados) == 0
