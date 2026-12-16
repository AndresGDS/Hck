"""Asistente de Telegram del dueño: vinculación, órdenes de cobro con confirmación, avisos y seguridad."""
import itertools
from datetime import timedelta

from sqlalchemy import select

from app.models import Cobro, TelegramPropuesta, ahora_utc
from tests.conftest import ADMIN, evento_qr, firmar, reservar_api

H = {"x-admin-token": ADMIN}
CHAT = "777"
_ids = itertools.count(1)


def texto(app, chat, t):
    app.state.bot.manejar({"update_id": next(_ids) + 1000, "message": {"chat": {"id": int(chat), "type": "private"}, "text": t}})


def boton(app, chat, data, mid=1):
    app.state.bot.manejar({"update_id": next(_ids) + 1000, "callback_query": {"id": f"cb{next(_ids)}", "data": data, "message": {"chat": {"id": int(chat)}, "message_id": mid}}})


def vincular(cl, app, chat=CHAT):
    codigo = cl.post("/api/admin/telegram/codigo", headers=H).json()["codigo"]
    texto(app, chat, f"/vincular {codigo}")
    return codigo


def _webhook_pey(cl, qr_id, monto):
    raw, h = firmar(evento_qr(qr_id, monto))
    return cl.post("/webhooks/pey", content=raw, headers=h)


def confirmar_ultima(app, tg):
    data = tg.mensajes[-1]["botones"][0][0][1]
    assert data.startswith("ok:")
    boton(app, CHAT, data)


# ---------------------------------------------------------------- vinculación y seguridad
def test_vincular_con_codigo_de_un_solo_uso(cl, app_tg, tg):
    codigo = vincular(cl, app_tg)
    assert "vinculados" in tg.ultimo and cl.get("/api/admin/telegram", headers=H).json()["vinculado"] is True
    texto(app_tg, "999", f"/vincular {codigo}")  # reutilizar el código
    assert "no es válido" in tg.ultimo


def test_codigo_vencido_o_falso_no_vincula(cl, app_tg, tg, factory):
    texto(app_tg, CHAT, "/vincular ABCD2345")
    assert "no es válido" in tg.ultimo
    from app.models import TelegramCodigo
    codigo = cl.post("/api/admin/telegram/codigo", headers=H).json()["codigo"]
    with factory() as db:
        db.get(TelegramCodigo, codigo).expira_en = ahora_utc() - timedelta(minutes=1)
        db.commit()
    texto(app_tg, CHAT, f"/vincular {codigo}")
    assert "no es válido" in tg.ultimo and cl.get("/api/admin/telegram", headers=H).json()["vinculado"] is False


def test_un_chat_ajeno_no_puede_dar_ordenes_ni_recibe_respuesta(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    n = len(tg.mensajes)
    texto(app_tg, "999", "cobra $45")
    assert len(tg.mensajes) == n and not pey.qrs
    boton(app_tg, "999", "ok:1")
    assert not pey.qrs


def test_los_grupos_se_ignoran(cl, app_tg, tg):
    vincular(cl, app_tg)
    n = len(tg.mensajes)
    app_tg.state.bot.manejar({"update_id": 5000, "message": {"chat": {"id": int(CHAT), "type": "group"}, "text": "cobra $45"}})
    assert len(tg.mensajes) == n


def test_crear_codigo_y_desvincular_desde_el_panel(cl, app_tg, tg):
    vincular(cl, app_tg)
    assert cl.delete("/api/admin/telegram", headers=H).json()["vinculado"] is False
    n = len(tg.mensajes)
    texto(app_tg, CHAT, "cobra $45")
    assert len(tg.mensajes) == n


def test_endpoints_de_telegram_exigen_token(cl):
    assert cl.get("/api/admin/telegram").status_code == 401
    assert cl.post("/api/admin/telegram/codigo").status_code == 401


# ---------------------------------------------------------------- cobro libre con confirmación
def test_cobro_libre_push_pide_confirmacion_y_no_cobra_antes(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "Aparta, cobra $45 al 5567485873")
    m = tg.mensajes[-1]
    assert "$45.00" in m["texto"] and "55 6748 5873" in m["texto"] and "¿Confirmas?" in m["texto"]
    assert [b[0] for b in m["botones"][0]] == ["Confirmar", "Cancelar"]
    assert not pey.pushes and not pey.qrs
    confirmar_ultima(app_tg, tg)
    assert pey.pushes[-1]["monto_cts"] == 4500 and pey.pushes[-1]["telefono"] == "5567485873"
    assert "enviada" in tg.ultimo


def test_cobro_libre_sin_telefono_manda_un_qr_como_foto(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra 45 por shampoo")
    assert "QR" in tg.ultimo and "shampoo" in tg.ultimo.lower()
    confirmar_ultima(app_tg, tg)
    assert pey.qrs[-1]["monto_cts"] == 4500 and tg.fotos and tg.fotos[-1]["png"][:8] == b"\x89PNG\r\n\x1a\n"


def test_telefono_de_11_digitos_no_se_adivina(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra $45 al 55674858738")
    assert "11 dígitos" in tg.ultimo and not pey.pushes and not tg.mensajes[-1]["botones"]


def test_cancelar_no_genera_nada(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra $45 al 5567485873")
    boton(app_tg, CHAT, tg.mensajes[-1]["botones"][0][1][1])
    assert "cancelado" in tg.ultimo and not pey.pushes


def test_doble_toque_al_boton_cobra_una_sola_vez(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra $45 al 5567485873")
    data = tg.mensajes[-1]["botones"][0][0][1]
    boton(app_tg, CHAT, data); boton(app_tg, CHAT, data)
    assert len(pey.pushes) == 1 and "ya no está vigente" in tg.ultimo


def test_confirmar_por_texto_solo_si_hay_una_propuesta(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "confirmar")
    assert "ningún cobro" in tg.ultimo and not pey.pushes
    texto(app_tg, CHAT, "cobra $45 al 5567485873")
    texto(app_tg, CHAT, "sí")
    assert len(pey.pushes) == 1


def test_una_propuesta_nueva_cancela_la_anterior(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra $45 al 5567485873")
    vieja = tg.mensajes[-1]["botones"][0][0][1]
    texto(app_tg, CHAT, "cobra $99 al 5511112222")
    boton(app_tg, CHAT, vieja)
    assert not pey.pushes and "ya no está vigente" in tg.ultimo


def test_propuesta_vencida_pide_repetir(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra $45 al 5567485873")
    with factory() as db:
        p = db.scalar(select(TelegramPropuesta))
        p.creada_en = ahora_utc() - timedelta(minutes=10)
        db.commit()
    confirmar_ultima(app_tg, tg)
    assert not pey.pushes and "otra vez" in tg.ultimo


def test_tope_y_pausa_tambien_aplican_en_telegram(cl, app_tg, tg, pey, settings):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, f"cobra ${settings.cobro_dueno_max_pesos + 1}")
    assert "tope" in tg.ultimo.lower() and not tg.mensajes[-1]["botones"]
    texto(app_tg, CHAT, "pausar cobros")
    assert "pausados" in tg.ultimo
    texto(app_tg, CHAT, "cobra $45")
    assert "pausados" in tg.ultimo and not pey.qrs
    assert cl.get("/api/negocio").json()["cobros_pausados"] is True


def test_monto_faltante_se_pregunta(cl, app_tg, tg):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra al 5567485873")
    assert "cuánto" in tg.ultimo.lower() or "de cuánto" in tg.ultimo.lower()


# ---------------------------------------------------------------- cobros sobre citas
def _cita_confirmada(cl, pey, nombre="María López", contacto="5512345678", hora="12:00"):
    from tests.conftest import horario
    c = reservar_api(cl, nombre=nombre, contacto=contacto, inicio=horario(hora=hora)).json()
    _webhook_pey(cl, pey.qrs[-1]["id"], float(c["cobrado_ahora"]))
    return c


def _cerca(cl, factory):
    """Mueve la cita al día de hoy para que el bot la encuentre."""
    from app.models import Cita
    from app.servicios import agenda
    with factory() as db:
        for c in db.scalars(select(Cita)):
            c.inicio = agenda.ahora_local(cl.app.state.settings).replace(hour=15, minute=0, second=0, microsecond=0)
            c.fin = c.inicio + timedelta(minutes=30)
        db.commit()


def test_cobrar_el_saldo_a_una_cita_por_nombre(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    _cita_confirmada(cl, pey); _cerca(cl, factory)
    texto(app_tg, CHAT, "Aparta cobra el saldo a maria")
    assert "María López" in tg.ultimo and "$10.00" in tg.ultimo and "saldo" in tg.ultimo
    confirmar_ultima(app_tg, tg)
    assert pey.qrs[-1]["monto_cts"] == 1000
    assert _webhook_pey(cl, pey.qrs[-1]["id"], 10.0).json()["resultado"] == "saldo_pagado"


def test_cobro_extra_a_una_cita_con_concepto(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    _cita_confirmada(cl, pey); _cerca(cl, factory)
    texto(app_tg, CHAT, "cobra 35 a maria lopez por el tinte adicional")
    assert "extra" in tg.ultimo and "tinte adicional" in tg.ultimo and "$35.00" in tg.ultimo
    confirmar_ultima(app_tg, tg)
    assert pey.qrs[-1]["monto_cts"] == 3500


def test_nombre_sin_cita_ofrece_cobro_con_telefono(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra el saldo a Fulano")
    assert "No encontré" in tg.ultimo and not pey.qrs


def test_nombre_ambiguo_pide_precisar(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    _cita_confirmada(cl, pey, "María López", hora="12:00")
    _cita_confirmada(cl, pey, "María Pérez", hora="13:00"); _cerca(cl, factory)
    texto(app_tg, CHAT, "cobra el saldo a maria")
    assert "varias citas" in tg.ultimo and "López" in tg.ultimo and "Pérez" in tg.ultimo and not tg.mensajes[-1]["botones"]


def test_push_a_una_cita_usa_el_celular_que_dejo_si_es_numero(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    _cita_confirmada(cl, pey, contacto="correo@ejemplo.mx"); _cerca(cl, factory)
    texto(app_tg, CHAT, "cobra el saldo a maria por push")
    assert "correo" in tg.ultimo and not tg.mensajes[-1]["botones"]


# ---------------------------------------------------------------- avisos
def test_avisa_cita_confirmada_y_pagos_sin_repetir(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    _cita_confirmada(cl, pey, "Ana Ruiz")
    app_tg.state.bot.avisar()
    assert any("Cita confirmada: Ana Ruiz" in m["texto"] and "$10.00" in m["texto"] for m in tg.mensajes)
    n = len(tg.mensajes)
    app_tg.state.bot.avisar()
    assert len(tg.mensajes) == n


def test_avisa_pago_de_cobro_libre_y_de_saldo(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra 45 por shampoo"); confirmar_ultima(app_tg, tg)
    _webhook_pey(cl, pey.qrs[-1]["id"], 45.0)
    app_tg.state.bot.avisar()
    assert any("Pago recibido: $45.00" in m["texto"] and "shampoo" in m["texto"].lower() for m in tg.mensajes)


def test_no_inunda_con_el_historial_al_vincular(cl, app_tg, tg, pey):
    _cita_confirmada(cl, pey)
    vincular(cl, app_tg)
    n = len(tg.mensajes)
    app_tg.state.bot.avisar()
    assert not any("Cita confirmada" in m["texto"] for m in tg.mensajes[n:])


def test_si_telegram_falla_se_reintenta_sin_perder_el_aviso(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    _cita_confirmada(cl, pey, "Luis Vega")
    tg.falla = True
    try:
        app_tg.state.bot.avisar()
    except Exception:
        pass
    tg.falla = False
    app_tg.state.bot.avisar()
    assert any("Luis Vega" in m["texto"] for m in tg.mensajes)


def test_promocion_sugerida_llega_con_botones_y_se_acepta(cl, app_tg, tg, factory):
    from datetime import time
    from app.models import Promocion
    from tests.conftest import dia_habil
    vincular(cl, app_tg)
    with factory() as db:
        p = Promocion(estado="SUGERIDA", fecha=dia_habil(), hora_inicio=time(10, 0), hora_fin=time(12, 0), descuento_pct=10, ocupacion_esperada_pct=10,
                      ocupacion_actual_pct=0, datos_sinteticos=False, motivo="Horario flojo.", origen="reglas")
        db.add(p); db.commit(); pid = p.id
    app_tg.state.bot.avisar()
    m = next(x for x in tg.mensajes if "Sugerencia de promoción" in x["texto"])
    assert [b[0] for b in m["botones"][0]] == ["Aceptar", "Rechazar"]
    boton(app_tg, CHAT, f"pa:{pid}")
    assert "Promoción activa" in tg.ultimo
    app_tg.state.bot.avisar()
    assert sum("Sugerencia de promoción" in x["texto"] for x in tg.mensajes) == 1


def test_resumen_de_la_manana_una_vez_al_dia(cl, app_tg, tg, settings):
    settings.telegram_resumen_hora = "00:00"
    vincular(cl, app_tg)
    app_tg.state.bot.avisar(); app_tg.state.bot.avisar()
    assert sum(x["texto"].startswith("Buenos días") for x in tg.mensajes) == 1


# ---------------------------------------------------------------- otros
def test_agenda_de_hoy_y_notas_de_voz(cl, app_tg, tg, pey, factory):
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "qué hay hoy")
    assert "no tienes citas" in tg.ultimo
    _cita_confirmada(cl, pey); _cerca(cl, factory)
    texto(app_tg, CHAT, "qué hay hoy")
    assert "María López" in tg.ultimo and "3:00 pm" in tg.ultimo
    app_tg.state.bot.manejar({"update_id": 99999, "message": {"chat": {"id": int(CHAT), "type": "private"}, "voice": {"file_id": "x"}}})
    assert "notas de voz" in tg.ultimo


def test_updates_repetidos_se_ignoran(cl, app_tg, tg, pey):
    vincular(cl, app_tg)
    u = {"update_id": 88888, "message": {"chat": {"id": int(CHAT), "type": "private"}, "text": "cobra $45 al 5567485873"}}
    app_tg.state.bot.manejar(u); app_tg.state.bot.manejar(u)
    assert sum("¿Confirmas?" in m["texto"] for m in tg.mensajes) == 1


def test_webhook_de_telegram_exige_secreto(cl, app_tg, tg, settings):
    settings.telegram_webhook_secret = "s3creto"
    cuerpo = {"update_id": 1, "message": {"chat": {"id": 1, "type": "private"}, "text": "/start"}}
    assert cl.post("/webhooks/telegram", json=cuerpo).status_code == 401
    assert cl.post("/webhooks/telegram", json=cuerpo, headers={"x-telegram-bot-api-secret-token": "mal"}).status_code == 401
    assert cl.post("/webhooks/telegram", json=cuerpo, headers={"x-telegram-bot-api-secret-token": "s3creto"}).status_code == 200
    assert "privado" in tg.ultimo


def test_pregunta_de_solo_lectura_usa_el_asistente(cl, app_tg, tg):
    class LLM:
        def conversar(self, sistema, contenidos, herramientas, temperatura=0.2):
            if "functionResponse" in contenidos[-1]["parts"][0]:
                return {"role": "model", "parts": [{"text": "Listo, aquí está el resumen."}]}
            return {"role": "model", "parts": [{"functionCall": {"name": "resumen_periodo", "args": {}}}]}
    app_tg.state.bot.llm = LLM()
    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cuánto gané este mes")
    assert "resumen" in tg.ultimo.lower() and "Citas totales" in tg.ultimo


def test_interpretar_cobro_elimina_preposicion_final_del_concepto(cl, app_tg, tg):
    from app.telegram.intencion import interpretar_cobro

    orden = interpretar_cobro("cobra $1 por shampoo a 5512345678")
    assert orden.monto_cts == 100
    assert orden.telefono_crudo == "5512345678"
    assert orden.concepto == "shampoo"
    assert orden.nombre is None

    assert interpretar_cobro("cobra $50 por corte al 5512345678").concepto == "corte"
    assert interpretar_cobro("cobra $50 por tinte para 5512345678").concepto == "tinte"

    vincular(cl, app_tg)
    texto(app_tg, CHAT, "cobra $1 por shampoo a 5512345678")
    assert "«Shampoo»" in tg.ultimo
    assert "«Shampoo a»" not in tg.ultimo
