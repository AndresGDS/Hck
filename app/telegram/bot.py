"""Asistente de Telegram del dueño.

Reglas de seguridad (el modelo de lenguaje NUNCA cobra):
- Solo responde al chat vinculado desde el panel con un código de un solo uso.
- Una orden de cobro se interpreta con reglas deterministas y se valida con el mismo servicio que usa el panel.
- Antes de crear nada muestra monto, destinatario y canal, y espera el botón Confirmar (caduca; solo sirve una vez).
- Aplican el tope por cobro, un cobro pendiente por cita/teléfono y el interruptor de pausa.
"""
import io
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import segno
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.estados import EstadoCita
from app.ia import asistente_dueno
from app.ia.llm import LLMBase
from app.models import (
    Cita, Cobro, Evento, Promocion, Servicio, TelegramAviso, TelegramChat, TelegramCodigo, TelegramEstado,
    TelegramPropuesta, ahora_utc,
)
from app.pey import ClientePeyBase, ErrorPey
from app.servicios import agenda, cobros_dueno, negocio as negocio_svc, promociones
from app.servicios.cobros_dueno import ErrorCobroDueno, normalizar_telefono
from app.telegram.cliente import ErrorTelegram, TelegramBase
from app.telegram.intencion import (
    clasificar, formatear_telefono, interpretar_cobro, quitar_llamado, sin_acentos,
)

logger = logging.getLogger(__name__)
ALFABETO = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODIGO_VIGENCIA_MIN = 10


def _hora12(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'pm' if dt.hour >= 12 else 'am'}"


def _pesos(cts: int) -> str:
    return f"${cts / 100:,.2f}"


def _dia(dt: datetime, hoy: datetime) -> str:
    d = (dt.date() - hoy.date()).days
    return "hoy" if d == 0 else "mañana" if d == 1 else "ayer" if d == -1 else f"{dt:%d/%m}"


def generar_codigo(db: Session) -> tuple[str, datetime]:
    """Código de vinculación de un solo uso (lo pide el panel)."""
    db.query(TelegramCodigo).filter(TelegramCodigo.expira_en < ahora_utc()).delete()
    codigo = "".join(secrets.choice(ALFABETO) for _ in range(8))
    expira = ahora_utc() + timedelta(minutes=CODIGO_VIGENCIA_MIN)
    db.add(TelegramCodigo(codigo=codigo, expira_en=expira))
    db.commit()
    return codigo, expira


def chat_vinculado(db: Session) -> str | None:
    return db.scalar(select(TelegramChat.chat_id).limit(1))


def desvincular(db: Session) -> None:
    db.query(TelegramChat).delete()
    db.commit()


class Bot:
    def __init__(self, settings: Settings, pey: ClientePeyBase, tg: TelegramBase, factory: sessionmaker[Session], llm: LLMBase | None = None):
        self.settings, self.pey, self.tg, self.factory, self.llm = settings, pey, tg, factory, llm

    # ------------------------------------------------------------------ entrada
    def manejar(self, update_: dict) -> None:
        with self.factory() as db:
            negocio_svc.refrescar(db, self.settings)
            if not self._es_nuevo(db, update_):
                return
            try:
                if "callback_query" in update_:
                    self._callback(db, update_["callback_query"])
                elif "message" in update_:
                    self._mensaje(db, update_["message"])
            except ErrorTelegram as exc:
                logger.warning("Telegram: %s", exc)
            except Exception:
                logger.exception("Error procesando un mensaje de Telegram")

    def _estado(self, db: Session) -> TelegramEstado:
        st = db.get(TelegramEstado, 1)
        if st is None:
            st = TelegramEstado(id=1, ultimo_evento_id=db.scalar(select(func.coalesce(func.max(Evento.id), 0))) or 0, ultimo_update_id=0)
            db.add(st)
            db.commit()
        return st

    def _es_nuevo(self, db: Session, u: dict) -> bool:
        uid = u.get("update_id")
        if uid is None:
            return True
        st = self._estado(db)
        if uid <= st.ultimo_update_id:
            return False
        st.ultimo_update_id = uid
        db.commit()
        return True

    def siguiente_offset(self) -> int:
        with self.factory() as db:
            return self._estado(db).ultimo_update_id + 1

    def _decir(self, chat_id: str, texto: str, botones=None) -> int:
        return self.tg.enviar(chat_id, texto, botones)

    # ------------------------------------------------------------------ mensajes
    def _mensaje(self, db: Session, msg: dict) -> None:
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return
        chat_id = str(chat.get("id"))
        texto = (msg.get("text") or "").strip()
        if texto.lower().startswith("/vincular"):
            return self._vincular(db, chat_id, texto[len("/vincular"):].strip())
        if chat_vinculado(db) != chat_id:
            if texto.lower().startswith("/start"):
                self._decir(chat_id, f"Soy el asistente de {self.settings.negocio_nombre}. Es privado: para usarme, abre el panel, entra a «Asistente de Telegram», genera un código y escríbeme /vincular CÓDIGO.")
            return  # a cualquier otra persona no se le responde
        if msg.get("voice") or msg.get("audio"):
            return self._decir(chat_id, "Todavía no entiendo notas de voz. Escríbeme la orden, por ejemplo: «cobra $45 al 5567485873».")
        if not texto:
            return
        if texto.lower().startswith("/start") or texto.lower().startswith("/ayuda"):
            return self._ayuda(chat_id)
        limpio = quitar_llamado(texto, self.settings.asistente_nombre)
        tipo = clasificar(limpio)
        if tipo == "hoy":
            return self._hoy(db, chat_id)
        if tipo == "pausar":
            negocio_svc.actualizar(db, self.settings, {"cobros_pausados": True})
            return self._decir(chat_id, "Cobros pausados: no se aceptan reservas ni cobros nuevos (los pagos en camino se siguen registrando). Para reanudar, hazlo desde el panel.")
        if tipo in ("confirmar", "cancelar"):
            pend = db.scalars(select(TelegramPropuesta).where(TelegramPropuesta.chat_id == chat_id, TelegramPropuesta.estado == "pendiente").order_by(TelegramPropuesta.id.desc())).all()
            if len(pend) != 1:
                return self._decir(chat_id, "No tengo ningún cobro esperando tu confirmación.")
            return self._ejecutar(db, chat_id, pend[0].id) if tipo == "confirmar" else self._cancelar(db, chat_id, pend[0].id)
        if tipo == "cobro":
            return self._cobro(db, chat_id, limpio)
        return self._pregunta(db, chat_id, limpio)

    def _ayuda(self, chat_id: str) -> None:
        n = self.settings.asistente_nombre
        self._decir(chat_id, (
            f"Soy {n}, el asistente de {self.settings.negocio_nombre}. Te aviso de citas nuevas y pagos, y puedo cobrar:\n\n"
            f"• «{n}, cobra $45 al 5567485873» → solicitud al celular\n"
            "• «cobra $45» → QR para que el cliente escanee\n"
            "• «cobra el saldo a María» → saldo de su cita\n"
            "• «cobra 350 a María por el tinte» → cobro extra de su cita\n"
            "• «qué hay hoy» → tu agenda\n"
            "• «pausar cobros» → detiene reservas y cobros nuevos\n\n"
            "Antes de cobrar siempre te muestro el monto y a quién, y espero tu Confirmar. También puedes preguntarme por tus ganancias, horas pico, no-shows o promociones."
        ))

    def _vincular(self, db: Session, chat_id: str, codigo: str) -> None:
        fila = db.get(TelegramCodigo, codigo.strip().upper()) if codigo else None
        if fila is None or fila.expira_en < ahora_utc():
            return self._decir(chat_id, "Ese código no es válido o ya venció. Genera uno nuevo en el panel.")
        db.delete(fila)
        db.query(TelegramChat).delete()
        db.add(TelegramChat(chat_id=chat_id))
        st = self._estado(db)
        st.ultimo_evento_id = db.scalar(select(func.coalesce(func.max(Evento.id), 0))) or 0  # no inundar con el historial
        db.commit()
        logger.warning("Telegram vinculado al chat del dueño")
        self._decir(chat_id, f"Listo, quedamos vinculados. Desde ahora te aviso aquí de citas y pagos de {self.settings.negocio_nombre}.\n\nEscribe /ayuda para ver qué puedo hacer.")

    def _hoy(self, db: Session, chat_id: str) -> None:
        ahora = agenda.ahora_local(self.settings)
        ini = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
        citas = db.scalars(select(Cita).where(
            Cita.inicio >= ini, Cita.inicio < ini + timedelta(days=1), Cita.sintetica.is_(False),
            Cita.estado.in_([EstadoCita.CONFIRMADA.value, EstadoCita.COMPLETADA.value, EstadoCita.PENDIENTE_PAGO.value]),
        ).order_by(Cita.inicio)).all()
        if not citas:
            return self._decir(chat_id, "Hoy no tienes citas.")
        self._decir(chat_id, "Tu agenda de hoy:\n" + "\n".join(self._linea_cita(db, c) for c in citas))

    def _linea_cita(self, db: Session, c: Cita) -> str:
        sv = db.get(Servicio, c.servicio_id)
        extra = {"PENDIENTE_PAGO": " (esperando pago)", "COMPLETADA": " (atendida)"}.get(c.estado, "")
        saldo = cobros_dueno.saldo_cts(db, c) if c.estado in cobros_dueno.ESTADOS_COBRABLES else 0
        return f"• {_hora12(c.inicio)} · {c.cliente_nombre} · {sv.nombre if sv else ''}{extra}" + (f" · saldo {_pesos(saldo)}" if saldo else "")

    # ------------------------------------------------------------------ preguntas (solo lectura)
    def _pregunta(self, db: Session, chat_id: str, texto: str) -> None:
        if self.llm is None:
            return self._decir(chat_id, "No entendí esa orden. Prueba: «cobra $45 al 5567485873», «cobra el saldo a María» o «qué hay hoy». Escribe /ayuda para ver todo.")
        r = asistente_dueno.responder(db, self.settings, self.llm, texto)
        partes = [r.get("respuesta", "")]
        for t in r.get("tablas", [])[:2]:
            partes.append(f"\n{t.get('titulo', '')}")
            partes += [" · ".join(str(x) for x in fila) for fila in t.get("filas", [])[:8]]
        self._decir(chat_id, "\n".join(p for p in partes if p))

    # ------------------------------------------------------------------ cobros
    def _citas_por_nombre(self, db: Session, nombre: str) -> list[Cita]:
        ahora = agenda.ahora_local(self.settings)
        ini = ahora.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        todas = db.scalars(select(Cita).where(
            Cita.inicio >= ini, Cita.inicio < ini + timedelta(days=4), Cita.sintetica.is_(False),
            Cita.estado.in_(list(cobros_dueno.ESTADOS_COBRABLES)),
        ).order_by(Cita.inicio)).all()
        palabras = sin_acentos(nombre).lower().split()
        return [c for c in todas if all(p in sin_acentos(c.cliente_nombre).lower() for p in palabras)]

    def _cobro(self, db: Session, chat_id: str, texto: str) -> None:
        o = interpretar_cobro(texto)
        tel = normalizar_telefono(o.telefono_crudo) if o.telefono_crudo else None
        if o.telefono_crudo and tel is None:
            n = len(re.sub(r"\D", "", o.telefono_crudo))
            return self._decir(chat_id, f"Ese teléfono trae {n} dígitos y necesito 10 (puede llevar +52). Revísalo y vuelve a escribirme la orden.")
        concepto = (o.concepto[:1].upper() + o.concepto[1:]) if o.concepto else ""
        try:
            if o.nombre and not tel:
                return self._cobro_cita(db, chat_id, o, concepto)
            if o.monto_cts is None:
                return self._decir(chat_id, "¿De cuánto es el cobro? Por ejemplo: «cobra $45 al 5567485873».")
            canal = "push" if tel else "qr"
            p = cobros_dueno.preparar_libre(db, self.settings, o.monto_cts, concepto, canal, tel)
            destino = f"al {formatear_telefono(tel)}, con solicitud push a su banco" if tel else "con un QR para que escanee"
            resumen = f"Se cobrarán {_pesos(p.monto_cts)}{f' por «{p.concepto}»' if concepto else ''} {destino}."
            self._proponer(db, chat_id, {"accion": "libre", "monto_cts": p.monto_cts, "concepto": p.concepto, "canal": canal, "telefono": tel}, resumen)
        except ErrorCobroDueno as exc:
            self._decir(chat_id, str(exc))

    def _cobro_cita(self, db: Session, chat_id: str, o, concepto: str) -> None:
        citas = self._citas_por_nombre(db, o.nombre or "")
        if not citas:
            return self._decir(chat_id, f"No encontré una cita confirmada de «{o.nombre}» de ayer a los próximos días. Si quieres cobrarle sin cita, dame su teléfono: «cobra $45 al 5567485873».")
        if len(citas) > 1:
            ahora = agenda.ahora_local(self.settings)
            lista = "\n".join(f"• {c.cliente_nombre} · {_dia(c.inicio, ahora)} {_hora12(c.inicio)}" for c in citas[:6])
            return self._decir(chat_id, f"Encontré varias citas que coinciden:\n{lista}\n\nEscribe el nombre completo para distinguirla.")
        cita = citas[0]
        saldo = cobros_dueno.saldo_cts(db, cita)
        es_saldo = o.saldo or (not concepto and o.monto_cts is not None and 0 < o.monto_cts <= saldo)
        tipo = "saldo" if es_saldo else "extra"
        if tipo == "extra" and o.monto_cts is None:
            return self._decir(chat_id, f"¿De cuánto es el cobro extra a {cita.cliente_nombre} y por qué concepto?")
        canal, tel = "qr", None
        if o.pide_push:
            tel = normalizar_telefono(cita.cliente_contacto)
            if tel is None:
                return self._decir(chat_id, f"{cita.cliente_nombre} dejó un correo, no un celular. Dame su teléfono o cobra con QR.")
            canal = "push"
        p = cobros_dueno.preparar(db, self.settings, cita, tipo, o.monto_cts, concepto)
        ahora = agenda.ahora_local(self.settings)
        via = f"con solicitud push al {formatear_telefono(tel)}" if tel else "con un QR para que escanee"
        que = f"saldo de su servicio ({p.servicio})" if tipo == "saldo" else f"cobro extra por «{p.concepto}»"
        resumen = f"Se cobrarán {_pesos(p.monto_cts)} a {cita.cliente_nombre}: {que}, de su cita de {_dia(cita.inicio, ahora)} {_hora12(cita.inicio)}, {via}."
        self._proponer(db, chat_id, {"accion": "cita", "cita": cita.codigo, "tipo": tipo, "monto_cts": p.monto_cts, "concepto": concepto, "canal": canal, "telefono": tel}, resumen)

    def _proponer(self, db: Session, chat_id: str, datos: dict, resumen: str) -> None:
        db.execute(update(TelegramPropuesta).where(TelegramPropuesta.chat_id == chat_id, TelegramPropuesta.estado == "pendiente").values(estado="cancelada"))
        prop = TelegramPropuesta(chat_id=chat_id, datos=json.dumps(datos), resumen=resumen)
        db.add(prop)
        db.commit()
        self._decir(chat_id, f"{resumen}\n\n¿Confirmas?", [[("Confirmar", f"ok:{prop.id}"), ("Cancelar", f"no:{prop.id}")]])

    def _cancelar(self, db: Session, chat_id: str, prop_id: int) -> None:
        res = db.execute(update(TelegramPropuesta).where(
            TelegramPropuesta.id == prop_id, TelegramPropuesta.chat_id == chat_id, TelegramPropuesta.estado == "pendiente").values(estado="cancelada"))
        db.commit()
        self._decir(chat_id, "Cobro cancelado. No se generó nada." if res.rowcount == 1 else "Esa propuesta ya no estaba vigente.")

    def _ejecutar(self, db: Session, chat_id: str, prop_id: int) -> None:
        # Se "reclama" de forma atómica: dos toques al botón no pueden crear dos cobros.
        res = db.execute(update(TelegramPropuesta).where(
            TelegramPropuesta.id == prop_id, TelegramPropuesta.chat_id == chat_id, TelegramPropuesta.estado == "pendiente").values(estado="confirmada"))
        db.commit()
        if res.rowcount != 1:
            return self._decir(chat_id, "Esa propuesta ya no está vigente.")
        prop = db.get(TelegramPropuesta, prop_id)
        if ahora_utc() - prop.creada_en > timedelta(seconds=self.settings.telegram_propuesta_vigencia_seg):
            prop.estado = "expirada"
            db.commit()
            return self._decir(chat_id, f"Pasaron más de {self.settings.telegram_propuesta_vigencia_seg // 60 or 1} minutos. Por seguridad, pídeme el cobro otra vez.")
        d = json.loads(prop.datos)
        try:
            if d["accion"] == "libre":
                cobro = cobros_dueno.crear_libre(db, self.pey, self.settings, d["monto_cts"], d["concepto"], d["canal"], d["telefono"], origen="telegram")
            else:
                cita = db.scalar(select(Cita).where(Cita.codigo == d["cita"]))
                if cita is None:
                    return self._decir(chat_id, "No encontré esa cita. No se cobró nada.")
                cobro = cobros_dueno.crear(db, self.pey, self.settings, cita, d["tipo"], d["monto_cts"], d["concepto"], d["canal"], d["telefono"])
        except ErrorCobroDueno as exc:
            return self._decir(chat_id, f"{exc} No se cobró nada.")
        except ErrorPey:
            return self._decir(chat_id, "No pude generar el cobro con el banco en este momento. No se cobró nada; intenta de nuevo en unos segundos.")
        self._entregar_cobro(chat_id, cobro)

    def _entregar_cobro(self, chat_id: str, cobro: Cobro) -> None:
        vence = cobro.expira_en.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(self.settings.zona_horaria))
        if cobro.canal == "qr" and cobro.qr_string:
            buf = io.BytesIO()
            segno.make(cobro.qr_string, error="m").save(buf, kind="png", scale=8, border=3, dark="#000000", light="#ffffff")
            self.tg.enviar_foto(chat_id, buf.getvalue(), f"Cobro de {_pesos(cobro.monto_cts)}. Pídele que lo escanee con la app de su banco (CoDi). Vence a las {_hora12(vence.replace(tzinfo=None))}. Te aviso cuando pague.")
        else:
            self._decir(chat_id, f"Solicitud de {_pesos(cobro.monto_cts)} enviada al {formatear_telefono(cobro.telefono or '')}. Le llegará a su banco; te aviso cuando pague. Vence a las {_hora12(vence.replace(tzinfo=None))}.")

    # ------------------------------------------------------------------ botones
    def _callback(self, db: Session, cb: dict) -> None:
        cid = cb.get("id", "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        if chat_vinculado(db) != chat_id:
            return self.tg.responder_callback(cid, "No autorizado")
        accion, _, ident = (cb.get("data") or "").partition(":")
        if not ident.isdigit():
            return self.tg.responder_callback(cid)
        self.tg.responder_callback(cid)
        if msg.get("message_id"):
            self.tg.quitar_botones(chat_id, msg["message_id"])
        n = int(ident)
        if accion == "ok":
            self._ejecutar(db, chat_id, n)
        elif accion == "no":
            self._cancelar(db, chat_id, n)
        elif accion in ("pa", "pr"):
            try:
                if accion == "pa":
                    p = promociones.aceptar_promocion(db, self.settings, n)
                    self._decir(chat_id, f"Promoción activa: {p.descuento_pct}% el {p.fecha:%d/%m} de {p.hora_inicio:%H:%M} a {p.hora_fin:%H:%M}.")
                else:
                    promociones.rechazar_promocion(db, n)
                    self._decir(chat_id, "Promoción rechazada.")
            except promociones.ErrorPromocion as exc:
                self._decir(chat_id, str(exc))

    # ------------------------------------------------------------------ avisos (eventos del sistema → Telegram)
    def avisar(self) -> int:
        """Envía al dueño lo nuevo. Se llama cada pocos segundos; es idempotente y reintenta si Telegram falla."""
        enviados = 0
        with self.factory() as db:
            chat_id = chat_vinculado(db)
            if chat_id is None:
                return 0
            negocio_svc.refrescar(db, self.settings)
            st = self._estado(db)
            eventos = db.scalars(select(Evento).where(Evento.id > st.ultimo_evento_id).order_by(Evento.id).limit(50)).all()
            for ev in eventos:
                texto = self._texto_evento(db, ev)
                if texto:
                    self._decir(chat_id, texto)  # si falla, no avanza el puntero y se reintenta
                    enviados += 1
                st.ultimo_evento_id = ev.id
                db.commit()
            enviados += self._avisos_unicos(db, chat_id)
        return enviados

    def _texto_evento(self, db: Session, ev: Evento) -> str | None:
        ahora = agenda.ahora_local(self.settings)
        cita = db.get(Cita, ev.cita_id) if ev.cita_id else None
        if cita is not None and cita.sintetica:
            return None
        sv = db.get(Servicio, cita.servicio_id) if cita else None
        m = re.search(r"cobro=(\d+)", ev.detalle or "")
        cobro = db.get(Cobro, int(m.group(1))) if m else None
        if ev.tipo == "ESTADO_CONFIRMADA" and cita:
            c = db.scalar(select(Cobro).where(Cobro.cita_id == cita.id, Cobro.tipo == "anticipo"))
            pago = f" Pagó {_pesos(c.monto_cts)} por CoDi." if c and c.estado == "pagado" else ""
            return f"Cita confirmada: {cita.cliente_nombre}, {sv.nombre if sv else ''}, {_dia(cita.inicio, ahora)} a las {_hora12(cita.inicio)}.{pago}"
        if ev.tipo in ("COBRO_SALDO_PAGADO", "COBRO_EXTRA_PAGADO", "COBRO_LIBRE_PAGADO") and cobro:
            quien = f" de {cita.cliente_nombre}" if cita else (f" del {formatear_telefono(cobro.telefono)}" if cobro.telefono else "")
            return f"Pago recibido: {_pesos(cobro.monto_cts)}{quien} ({cobro.concepto})."
        if ev.tipo == "COBRO_DUENO_EXPIRADO":
            return f"Venció sin pago un cobro de {_pesos(cobro.monto_cts)} ({cobro.concepto})." if cobro else None
        if ev.tipo == "MONTO_DISTINTO":
            return f"Revisa: llegó un pago con un monto distinto al cobrado{f' (cita de {cita.cliente_nombre})' if cita else ''}. {ev.detalle[:120]}"
        if ev.tipo == "PAGO_DUPLICADO":
            return f"Revisa: se recibió un segundo pago sobre un cobro ya pagado{f' ({cita.cliente_nombre})' if cita else ''}. Habría que devolverlo."
        if ev.tipo == "ESTADO_REVISION_MANUAL" and cita:
            return f"La cita de {cita.cliente_nombre} necesita tu revisión: {ev.detalle[:140]}"
        return None

    def _avisos_unicos(self, db: Session, chat_id: str) -> int:
        n = 0
        ahora = agenda.ahora_local(self.settings)
        # Resumen de la mañana
        clave = f"resumen:{ahora.date().isoformat()}"
        if f"{ahora:%H:%M}" >= self.settings.telegram_resumen_hora and db.get(TelegramAviso, clave) is None:
            ini = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
            citas = db.scalars(select(Cita).where(
                Cita.inicio >= ini, Cita.inicio < ini + timedelta(days=1), Cita.sintetica.is_(False),
                Cita.estado.in_([EstadoCita.CONFIRMADA.value, EstadoCita.COMPLETADA.value])).order_by(Cita.inicio)).all()
            cuerpo = "Buenos días. Hoy tienes:\n" + "\n".join(self._linea_cita(db, c) for c in citas) if citas else "Buenos días. Hoy no tienes citas confirmadas todavía."
            db.add(TelegramAviso(clave=clave))
            db.commit()
            self._decir(chat_id, cuerpo)
            n += 1
        # Promociones sugeridas (las decide el dueño con los botones)
        for p in db.scalars(select(Promocion).where(Promocion.estado == "SUGERIDA", Promocion.fecha >= ahora.date()).order_by(Promocion.id).limit(3)):
            clave = f"promo:{p.id}"
            if db.get(TelegramAviso, clave) is not None:
                continue
            db.add(TelegramAviso(clave=clave))
            db.commit()
            self._decir(chat_id, f"Sugerencia de promoción: {p.descuento_pct}% de descuento el {promociones.DIAS[p.fecha.weekday()]} {p.fecha:%d/%m} de {p.hora_inicio:%H:%M} a {p.hora_fin:%H:%M}.\n{p.motivo}",
                        [[("Aceptar", f"pa:{p.id}"), ("Rechazar", f"pr:{p.id}")]])
            n += 1
        return n
