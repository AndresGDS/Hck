"""Asistente de WhatsApp del dueño (Meta Cloud API / Kapso).

Reglas de seguridad (el modelo de lenguaje NUNCA cobra ni confirma cobros):
- Solo responde al teléfono del dueño vinculado desde el panel (código de un solo uso) o preconfigurado.
- Cualquier mensaje de un número no vinculado (salvo /vincular CÓDIGO) se ignora en silencio.
- Notas de voz: el LLM SOLO transcribe a texto literal (sin mantener transacciones/candados de BD abiertos)
  y el texto pasa por el mismo intérprete determinista que el texto escrito.
- Antes de crear un cobro siempre muestra monto, destinatario y canal, y exige confirmación explícita
  por botón (atómica, de un solo uso y con vigencia acotada).
- Aplican el tope por cobro, un cobro pendiente por cita/teléfono y el interruptor de pausa.
"""
import json
import logging
import re
import secrets
import struct
import zlib
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

import segno
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.estados import EstadoCita
from app.ia import asistente_dueno
from app.ia.llm import ErrorLLM, LLMBase
from app.models import (
    Cita,
    Cobro,
    Evento,
    Promocion,
    Servicio,
    WhatsAppAviso,
    WhatsAppCodigo,
    WhatsAppDueno,
    WhatsAppEstado,
    WhatsAppMensajeVisto,
    WhatsAppPropuesta,
    ahora_utc,
)
from app.pey import ClientePeyBase, ErrorPey
from app.servicios import agenda, cobros_dueno, negocio as negocio_svc, promociones
from app.servicios.cobros_dueno import ErrorCobroDueno, normalizar_telefono
from app.telegram.intencion import (
    clasificar,
    formatear_telefono,
    interpretar_cobro,
    quitar_llamado,
    sin_acentos,
)
from app.whatsapp.cliente import BotonesWA, ErrorWhatsApp, WhatsAppBase

logger = logging.getLogger(__name__)
ALFABETO = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODIGO_VIGENCIA_MIN = 10
VENTANA_24H = timedelta(hours=23, minutes=50)

OnCobroCreado = Callable[[Session, Cobro, str | None], None]


def _hora12(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'pm' if dt.hour >= 12 else 'am'}"


def _pesos(cts: int) -> str:
    return f"${cts / 100:,.2f}"


def _dia(dt: datetime, hoy: datetime) -> str:
    d = (dt.date() - hoy.date()).days
    return "hoy" if d == 0 else "mañana" if d == 1 else "ayer" if d == -1 else f"{dt:%d/%m}"


def _qr_png_rgb(qr_string: str, scale: int = 8, border: int = 4) -> bytes:
    """Genera un PNG 8-bit RGB (color_type=2, bit_depth=8) compatible con Meta/WhatsApp Cloud API."""
    qr = segno.make(qr_string, error="m")
    filas = [
        bytes(0 if bit else 255 for bit in row for _ in range(3))
        for row in qr.matrix_iter(scale=scale, border=border)
    ]
    alto, ancho = len(filas), len(filas[0]) // 3
    crudo = b"".join(b"\x00" + f for f in filas)

    def _chunk(tipo: bytes, datos: bytes) -> bytes:
        return struct.pack(">I", len(datos)) + tipo + datos + struct.pack(">I", zlib.crc32(tipo + datos) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", ancho, alto, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(crudo, 6)) + _chunk(b"IEND", b"")


# ------------------------------------------------------------------ vinculación y helpers públicos
def generar_codigo(db: Session) -> tuple[str, datetime]:
    """Código de vinculación de un solo uso (8 caracteres, 10 min de vigencia)."""
    db.query(WhatsAppCodigo).filter(WhatsAppCodigo.expira_en < ahora_utc()).delete()
    codigo = "".join(secrets.choice(ALFABETO) for _ in range(8))
    expira = ahora_utc() + timedelta(minutes=CODIGO_VIGENCIA_MIN)
    db.add(WhatsAppCodigo(codigo=codigo, expira_en=expira))
    db.commit()
    return codigo, expira


def dueno_vinculado(db: Session) -> WhatsAppDueno | None:
    return db.scalar(select(WhatsAppDueno).limit(1))


def desvincular(db: Session) -> None:
    db.query(WhatsAppDueno).delete()
    db.commit()


def asegurar_dueno_preconfigurado(db: Session, settings: Settings) -> None:
    """Si WHATSAPP_DUENO_TELEFONO es válido (10 dígitos) y no hay dueño vinculado aún, lo crea."""
    if dueno_vinculado(db) is not None:
        return
    tel10 = normalizar_telefono(settings.whatsapp_dueno_telefono)
    if tel10 is None:
        return
    db.add(WhatsAppDueno(telefono=tel10, wa_id=f"52{tel10}"))
    if db.get(WhatsAppEstado, 1) is None:
        ultimo = db.scalar(select(func.coalesce(func.max(Evento.id), 0))) or 0
        db.add(WhatsAppEstado(id=1, ultimo_evento_id=ultimo))
    db.commit()


def ventana_24h_activa(dueno: WhatsAppDueno | None) -> bool:
    """True si el dueño interactuó dentro de las últimas 23h50m (ventana de servicio de Meta)."""
    if dueno is None or dueno.ultima_interaccion_en is None:
        return False
    return (ahora_utc() - dueno.ultima_interaccion_en) <= VENTANA_24H


# ------------------------------------------------------------------ parser de webhooks (Meta y Kapso)
def _normalizar_mensaje(raw: Any, fallback_from: str = "") -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    kapso_meta = raw.get("kapso") if isinstance(raw.get("kapso"), dict) else {}
    direction = str(raw.get("direction") or kapso_meta.get("direction") or "").lower()
    if direction == "outbound" or raw.get("from_me") is True:
        return None

    from_id = str(
        raw.get("from")
        or raw.get("from_number")
        or raw.get("phone_number")
        or raw.get("wa_id")
        or fallback_from
        or ""
    ).strip()
    if not from_id:
        return None

    msg_id = str(raw.get("id") or raw.get("message_id") or raw.get("wamid") or "").strip()
    raw_type = str(raw.get("type") or raw.get("message_type") or "").strip().lower()

    texto = ""
    boton_id = ""
    media_id = ""
    mime_type = ""

    if raw_type == "text" or (not raw_type and ("text" in raw or "body" in raw or "content" in raw)):
        t = raw.get("text")
        if isinstance(t, dict):
            texto = str(t.get("body") or "")
        elif isinstance(t, str):
            texto = t
        else:
            texto = str(raw.get("body") or raw.get("content") or "")
        tipo = "text"
    elif raw_type in ("interactive", "button"):
        inter = raw.get("interactive") if isinstance(raw.get("interactive"), dict) else {}
        br = inter.get("button_reply") or inter.get("list_reply") or raw.get("button_reply") or {}
        if isinstance(br, dict) and br:
            boton_id = str(br.get("id") or "")
            texto = str(br.get("title") or "")
        elif isinstance(raw.get("button"), dict):
            btn = raw["button"]
            boton_id = str(btn.get("payload") or btn.get("id") or "")
            texto = str(btn.get("text") or "")
        elif raw.get("boton_id") or raw.get("button_id"):
            boton_id = str(raw.get("boton_id") or raw.get("button_id") or "")
        tipo = "interactive"
    elif raw_type in ("audio", "voice"):
        aud = raw.get("audio") or raw.get("voice") or {}
        if isinstance(aud, dict):
            media_id = str(aud.get("id") or raw.get("media_id") or "")
            mime_raw = str(aud.get("mime_type") or raw.get("mime_type") or "audio/ogg")
        else:
            media_id = str(raw.get("media_id") or "")
            mime_raw = str(raw.get("mime_type") or "audio/ogg")
        mime_type = mime_raw.split(";")[0].strip() or "audio/ogg"
        tipo = "audio"
    else:
        tipo = raw_type or "unknown"
        if isinstance(raw.get("button_reply"), dict):
            boton_id = str(raw["button_reply"].get("id") or "")
            texto = str(raw["button_reply"].get("title") or "")
            tipo = "interactive"
        elif raw.get("boton_id"):
            boton_id = str(raw.get("boton_id") or "")
            tipo = "interactive"
        elif raw.get("media_id"):
            media_id = str(raw.get("media_id") or "")
            mime_type = str(raw.get("mime_type") or "audio/ogg").split(";")[0].strip() or "audio/ogg"
            tipo = "audio"

    return {
        "id": msg_id,
        "from": from_id,
        "tipo": tipo,
        "texto": texto,
        "boton_id": boton_id,
        "media_id": media_id,
        "mime_type": mime_type,
    }


def extraer_mensajes_webhook(payload: dict) -> list[dict[str, str]]:
    """Extrae y normaliza mensajes entrantes desde Meta Cloud API o Kapso."""
    if not isinstance(payload, dict):
        return []
    evento = str(payload.get("event") or payload.get("type") or "").strip().lower()
    if evento.startswith("whatsapp.") and evento != "whatsapp.message.received":
        return []
    salida: list[dict[str, str]] = []

    # 1. Formato estándar Meta Cloud API: entry[].changes[].value.messages[]
    entries = payload.get("entry")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes") or []:
                if not isinstance(change, dict):
                    continue
                val = change.get("value")
                if not isinstance(val, dict):
                    continue
                for m in val.get("messages") or []:
                    norm = _normalizar_mensaje(m)
                    if norm is not None:
                        salida.append(norm)
        return salida

    # 2. Formatos Kapso (envueltos en data / message / messages o planos)
    contenedor = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    conv = contenedor.get("conversation") if isinstance(contenedor.get("conversation"), dict) else payload.get("conversation")
    fallback_from = ""
    if isinstance(conv, dict):
        fallback_from = str(conv.get("phone_number") or conv.get("wa_id") or conv.get("from") or "")
    if not fallback_from:
        fallback_from = str(contenedor.get("from") or contenedor.get("phone_number") or payload.get("from") or "")

    if isinstance(contenedor.get("messages"), list):
        for m in contenedor["messages"]:
            norm = _normalizar_mensaje(m, fallback_from=fallback_from)
            if norm is not None:
                salida.append(norm)
        return salida

    if isinstance(contenedor.get("message"), dict):
        norm = _normalizar_mensaje(contenedor["message"], fallback_from=fallback_from)
        if norm is not None:
            salida.append(norm)
        return salida

    norm = _normalizar_mensaje(contenedor, fallback_from=fallback_from)
    if norm is not None and (norm["texto"] or norm["boton_id"] or norm["media_id"]):
        salida.append(norm)
    return salida


# ------------------------------------------------------------------ bot principal
class BotWhatsApp:
    def __init__(
        self,
        settings: Settings,
        pey: ClientePeyBase,
        wa: WhatsAppBase,
        factory: sessionmaker[Session],
        llm: LLMBase | None = None,
        on_cobro_creado: OnCobroCreado | None = None,
    ) -> None:
        self.settings = settings
        self.pey = pey
        self.wa = wa
        self.factory = factory
        self.llm = llm
        self.on_cobro_creado = on_cobro_creado
        self._salientes: deque[str] = deque(maxlen=500)

    # ------------------------------------------------------------------ entrada webhook
    def manejar_webhook(self, payload: dict) -> int:
        """Procesa todos los mensajes del webhook. Captura excepciones para que /webhooks/whatsapp responda 200 OK."""
        mensajes = extraer_mensajes_webhook(payload)
        procesados = 0
        for msg in mensajes:
            if msg["id"] and msg["id"] in self._salientes:
                continue
            with self.factory() as db:
                try:
                    negocio_svc.refrescar(db, self.settings)
                    if not self._registrar_visto(db, msg["id"]):
                        continue
                    self._procesar_mensaje(db, msg)
                    procesados += 1
                except ErrorWhatsApp as exc:
                    logger.warning("WhatsApp: %s", exc)
                except Exception:
                    logger.exception("Error procesando un mensaje de WhatsApp")
        return procesados

    def _estado(self, db: Session) -> WhatsAppEstado:
        st = db.get(WhatsAppEstado, 1)
        if st is None:
            ultimo = db.scalar(select(func.coalesce(func.max(Evento.id), 0))) or 0
            st = WhatsAppEstado(id=1, ultimo_evento_id=ultimo)
            db.add(st)
            db.commit()
        return st

    @staticmethod
    def _registrar_visto(db: Session, message_id: str) -> bool:
        if not message_id:
            return True
        try:
            db.add(WhatsAppMensajeVisto(message_id=message_id[:128]))
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False

    def _marcar_saliente(self, message_id: str) -> str:
        """Registra en memoria el ID de todo mensaje saliente para impedir cualquier bucle de eco sin abrir otra sesión SQLite."""
        if message_id:
            self._salientes.append(message_id[:128])
        return message_id

    def _decir(self, wa_id: str, texto: str, botones: BotonesWA | None = None) -> str:
        if botones:
            mid = self.wa.enviar_botones(wa_id, texto, botones)
        else:
            mid = self.wa.enviar_texto(wa_id, texto)
        return self._marcar_saliente(mid)

    # ------------------------------------------------------------------ despacho de mensajes
    def _procesar_mensaje(self, db: Session, msg: dict[str, str]) -> None:
        wa_id = msg["from"]
        tel10 = normalizar_telefono(wa_id)
        if tel10 is None:
            return

        if msg["tipo"] == "text":
            texto = msg["texto"].strip()
            if texto.lower().startswith("/vincular"):
                return self._vincular(db, tel10, wa_id, texto[len("/vincular"):].strip())

        dueno = dueno_vinculado(db)
        if dueno is None or dueno.telefono != tel10:
            # Número no autorizado: silencio absoluto (cero spam y cero costo).
            return

        # Actualiza wa_id (maneja 521... vs 52... de México) y abre la ventana de 24h.
        dueno.wa_id = wa_id
        dueno.ultima_interaccion_en = ahora_utc()
        db.commit()

        tipo = msg["tipo"]
        if tipo == "interactive":
            return self._boton(db, tel10, wa_id, msg["boton_id"])
        if tipo == "audio":
            return self._audio(db, tel10, wa_id, msg["media_id"], msg["mime_type"] or "audio/ogg")
        if tipo == "text":
            texto = msg["texto"].strip()
            if not texto:
                return
            return self._texto(db, tel10, wa_id, texto, desde_audio=False)

    def _vincular(self, db: Session, tel10: str, wa_id: str, codigo: str) -> None:
        fila = db.get(WhatsAppCodigo, codigo.strip().upper()) if codigo else None
        if fila is None or fila.expira_en < ahora_utc():
            db.rollback()
            self._decir(wa_id, "Ese código no es válido o ya venció. Genera uno nuevo en el panel.")
            return
        db.delete(fila)
        db.query(WhatsAppDueno).delete()
        db.add(WhatsAppDueno(telefono=tel10, wa_id=wa_id, ultima_interaccion_en=ahora_utc()))
        st = self._estado(db)
        st.ultimo_evento_id = db.scalar(select(func.coalesce(func.max(Evento.id), 0))) or 0  # no inundar con historial
        db.commit()
        logger.warning("WhatsApp vinculado al teléfono del dueño")
        self._decir(
            wa_id,
            f"Listo, quedamos vinculados. Desde ahora te aviso aquí de citas y pagos de {self.settings.negocio_nombre}.\n\n"
            "Escribe /ayuda para ver qué puedo hacer.",
        )

    # ------------------------------------------------------------------ notas de voz
    def _audio(self, db: Session, tel10: str, wa_id: str, media_id: str, mime_type: str) -> None:
        if self.llm is None:
            self._decir(
                wa_id,
                "Por ahora no puedo transcribir notas de voz. Escríbeme la orden por texto, por ejemplo: «cobra $45 al 5567485873».",
            )
            return
        if not media_id:
            self._decir(wa_id, "No pude leer esa nota de voz. Escríbeme la orden por texto, por favor.")
            return

        # Suelta cualquier transacción/candado de BD ANTES de las llamadas de red externas.
        db.rollback()
        try:
            audio_bytes, mime_real = self.wa.descargar_media(media_id)
            texto = self.llm.transcribir_audio(audio_bytes, mime_real or mime_type)
        except (ErrorWhatsApp, ErrorLLM) as exc:
            logger.warning("No se pudo transcribir nota de voz: %s", exc)
            self._decir(
                wa_id,
                "No pude entender esa nota de voz. Escríbeme la orden por texto, por ejemplo: «cobra $45 al 5567485873».",
            )
            return

        texto = texto.strip()
        if not texto:
            self._decir(wa_id, "No escuché texto en el audio. Escríbeme la orden por texto, por favor.")
            return

        self._decir(wa_id, f"Escuché: «{texto}»")
        # Ruta exactamente igual a texto, pero el audio NUNCA puede confirmar un cobro pendiente por sí solo.
        self._texto(db, tel10, wa_id, texto, desde_audio=True)

    # ------------------------------------------------------------------ órdenes de texto
    def _texto(self, db: Session, tel10: str, wa_id: str, texto: str, *, desde_audio: bool = False) -> None:
        bajo = texto.lower()
        if bajo.startswith("/ayuda") or bajo.startswith("/start") or bajo in ("ayuda", "menu", "menú"):
            return self._ayuda(wa_id)

        limpio = quitar_llamado(texto, self.settings.asistente_nombre)
        tipo = clasificar(limpio)
        if tipo == "hoy":
            return self._hoy(db, wa_id)
        if tipo == "pausar":
            negocio_svc.actualizar(db, self.settings, {"cobros_pausados": True})
            self._decir(
                wa_id,
                "Cobros pausados: no se aceptan reservas ni cobros nuevos (los pagos en camino se siguen registrando). Para reanudar, hazlo desde el panel.",
            )
            return
        if tipo in ("confirmar", "cancelar"):
            if desde_audio and tipo == "confirmar":
                self._decir(wa_id, "Por seguridad, confirma el cobro tocando el botón Confirmar o escribiendo «confirmar».")
                return
            pend = db.scalars(
                select(WhatsAppPropuesta)
                .where(WhatsAppPropuesta.telefono == tel10, WhatsAppPropuesta.estado == "pendiente")
                .order_by(WhatsAppPropuesta.id.desc())
            ).all()
            if len(pend) != 1:
                db.rollback()
                self._decir(wa_id, "No tengo ningún cobro esperando tu confirmación.")
                return
            if tipo == "confirmar":
                return self._ejecutar(db, tel10, wa_id, pend[0].id)
            return self._cancelar(db, tel10, wa_id, pend[0].id)
        if tipo == "cobro":
            return self._cobro(db, tel10, wa_id, limpio)
        return self._pregunta(db, wa_id, limpio)

    def _ayuda(self, wa_id: str) -> None:
        n = self.settings.asistente_nombre
        self._decir(
            wa_id,
            f"Soy {n}, el asistente de {self.settings.negocio_nombre}. Te aviso de citas nuevas y pagos, y puedo cobrar:\n\n"
            f"• «{n}, cobra $45 al 5567485873» → solicitud al celular\n"
            "• «cobra $45 por shampoo» → QR para que el cliente escanee\n"
            "• «cobra el saldo a María» → saldo de su cita\n"
            "• «cobra 350 a María por el tinte» → cobro extra de su cita\n"
            "• «qué hay hoy» → tu agenda\n"
            "• «pausar cobros» → detiene reservas y cobros nuevos\n\n"
            "También puedes mandarme notas de voz. Antes de cobrar siempre te muestro el monto y a quién, y espero tu botón Confirmar.",
        )

    def _hoy(self, db: Session, wa_id: str) -> None:
        ahora = agenda.ahora_local(self.settings)
        ini = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
        citas = db.scalars(
            select(Cita)
            .where(
                Cita.inicio >= ini,
                Cita.inicio < ini + timedelta(days=1),
                Cita.sintetica.is_(False),
                Cita.estado.in_([EstadoCita.CONFIRMADA.value, EstadoCita.COMPLETADA.value, EstadoCita.PENDIENTE_PAGO.value]),
            )
            .order_by(Cita.inicio)
        ).all()
        if not citas:
            db.rollback()
            self._decir(wa_id, "Hoy no tienes citas.")
            return
        resumen_hoy = "Tu agenda de hoy:\n" + "\n".join(self._linea_cita(db, c) for c in citas)
        db.rollback()
        self._decir(wa_id, resumen_hoy)

    def _linea_cita(self, db: Session, c: Cita) -> str:
        sv = db.get(Servicio, c.servicio_id)
        extra = {"PENDIENTE_PAGO": " (esperando pago)", "COMPLETADA": " (atendida)"}.get(c.estado, "")
        saldo = cobros_dueno.saldo_cts(db, c) if c.estado in cobros_dueno.ESTADOS_COBRABLES else 0
        return f"• {_hora12(c.inicio)} · {c.cliente_nombre} · {sv.nombre if sv else ''}{extra}" + (f" · saldo {_pesos(saldo)}" if saldo else "")

    # ------------------------------------------------------------------ preguntas (solo lectura)
    def _pregunta(self, db: Session, wa_id: str, texto: str) -> None:
        if self.llm is None:
            self._decir(
                wa_id,
                "No entendí esa orden. Prueba: «cobra $45 al 5567485873», «cobra el saldo a María» o «qué hay hoy». Escribe /ayuda para ver todo.",
            )
            return
        # Suelta la transacción de BD antes de llamar al LLM.
        db.rollback()
        r = asistente_dueno.responder(db, self.settings, self.llm, texto)
        partes = [r.get("respuesta", "")]
        for t in r.get("tablas", [])[:2]:
            partes.append(f"\n{t.get('titulo', '')}")
            partes += [" · ".join(str(x) for x in fila) for fila in t.get("filas", [])[:8]]
        self._decir(wa_id, "\n".join(p for p in partes if p))

    # ------------------------------------------------------------------ cobros deterministas
    def _citas_por_nombre(self, db: Session, nombre: str) -> list[Cita]:
        ahora = agenda.ahora_local(self.settings)
        ini = ahora.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        todas = db.scalars(
            select(Cita)
            .where(
                Cita.inicio >= ini,
                Cita.inicio < ini + timedelta(days=4),
                Cita.sintetica.is_(False),
                Cita.estado.in_(list(cobros_dueno.ESTADOS_COBRABLES)),
            )
            .order_by(Cita.inicio)
        ).all()
        palabras = sin_acentos(nombre).lower().split()
        return [c for c in todas if all(p in sin_acentos(c.cliente_nombre).lower() for p in palabras)]

    def _cobro(self, db: Session, tel10: str, wa_id: str, texto: str) -> None:
        o = interpretar_cobro(texto)
        tel = normalizar_telefono(o.telefono_crudo) if o.telefono_crudo else None
        if o.telefono_crudo and tel is None:
            n = len(re.sub(r"\D", "", o.telefono_crudo))
            self._decir(wa_id, f"Ese teléfono trae {n} dígitos y necesito 10 (puede llevar +52). Revísalo y vuelve a escribirme la orden.")
            return
        concepto = (o.concepto[:1].upper() + o.concepto[1:]) if o.concepto else ""
        try:
            if o.nombre and not tel:
                return self._cobro_cita(db, tel10, wa_id, o, concepto)
            if o.monto_cts is None:
                self._decir(wa_id, "¿De cuánto es el cobro? Por ejemplo: «cobra $45 al 5567485873».")
                return
            canal = "push" if tel else "qr"
            p = cobros_dueno.preparar_libre(db, self.settings, o.monto_cts, concepto, canal, tel)
            destino = f"al {formatear_telefono(tel)}, con solicitud push a su banco" if tel else "con un QR para que escanee"
            resumen = f"Se cobrarán {_pesos(p.monto_cts)}{f' por «{p.concepto}»' if concepto else ''} {destino}."
            self._proponer(
                db,
                tel10,
                wa_id,
                {"accion": "libre", "monto_cts": p.monto_cts, "concepto": p.concepto, "canal": canal, "telefono": tel},
                resumen,
                ofrecer_push=False,
            )
        except ErrorCobroDueno as exc:
            db.rollback()
            self._decir(wa_id, str(exc))

    def _cobro_cita(self, db: Session, tel10: str, wa_id: str, o, concepto: str) -> None:
        citas = self._citas_por_nombre(db, o.nombre or "")
        if not citas:
            db.rollback()
            self._decir(
                wa_id,
                f"No encontré una cita confirmada de «{o.nombre}» de ayer a los próximos días. Si quieres cobrarle sin cita, dame su teléfono: «cobra $45 al 5567485873».",
            )
            return
        if len(citas) > 1:
            ahora = agenda.ahora_local(self.settings)
            lista = "\n".join(f"• {c.cliente_nombre} · {_dia(c.inicio, ahora)} {_hora12(c.inicio)}" for c in citas[:6])
            db.rollback()
            self._decir(wa_id, f"Encontré varias citas que coinciden:\n{lista}\n\nEscribe el nombre completo para distinguirla.")
            return

        cita = citas[0]
        saldo = cobros_dueno.saldo_cts(db, cita)
        es_saldo = o.saldo or (not concepto and o.monto_cts is not None and 0 < o.monto_cts <= saldo)
        tipo = "saldo" if es_saldo else "extra"
        if tipo == "extra" and o.monto_cts is None:
            nombre_cli = cita.cliente_nombre
            db.rollback()
            self._decir(wa_id, f"¿De cuánto es el cobro extra a {nombre_cli} y por qué concepto?")
            return

        tel_cita = normalizar_telefono(cita.cliente_contacto)
        canal, tel = "qr", None
        if o.pide_push:
            if tel_cita is None:
                nombre_cli = cita.cliente_nombre
                db.rollback()
                self._decir(wa_id, f"{nombre_cli} dejó un correo, no un celular. Dame su teléfono o cobra con QR.")
                return
            canal, tel = "push", tel_cita

        p = cobros_dueno.preparar(db, self.settings, cita, tipo, o.monto_cts, concepto)
        ahora = agenda.ahora_local(self.settings)
        ofrecer_push = tel_cita is not None and not o.pide_push
        if o.pide_push and tel:
            via = f"con solicitud push al {formatear_telefono(tel)}"
        elif ofrecer_push and tel_cita:
            via = f"con QR o push al {formatear_telefono(tel_cita)}"
        else:
            via = "con un QR para que escanee"
        que = f"saldo de su servicio ({p.servicio})" if tipo == "saldo" else f"cobro extra por «{p.concepto}»"
        resumen = f"Se cobrarán {_pesos(p.monto_cts)} a {cita.cliente_nombre}: {que}, de su cita de {_dia(cita.inicio, ahora)} {_hora12(cita.inicio)}, {via}."
        self._proponer(
            db,
            tel10,
            wa_id,
            {
                "accion": "cita",
                "cita": cita.codigo,
                "tipo": tipo,
                "monto_cts": p.monto_cts,
                "concepto": concepto,
                "canal": canal,
                "telefono": tel,
            },
            resumen,
            ofrecer_push=ofrecer_push,
        )

    def _proponer(self, db: Session, tel10: str, wa_id: str, datos: dict, resumen: str, *, ofrecer_push: bool = False) -> None:
        db.execute(
            update(WhatsAppPropuesta)
            .where(WhatsAppPropuesta.telefono == tel10, WhatsAppPropuesta.estado == "pendiente")
            .values(estado="cancelada")
        )
        prop = WhatsAppPropuesta(telefono=tel10, datos=json.dumps(datos), resumen=resumen)
        db.add(prop)
        db.commit()
        if ofrecer_push:
            botones: BotonesWA = [
                ("Confirmar QR", f"ok:{prop.id}"),
                ("Enviar Push", f"okp:{prop.id}"),
                ("Cancelar", f"no:{prop.id}"),
            ]
        else:
            botones = [
                ("Confirmar", f"ok:{prop.id}"),
                ("Cancelar", f"no:{prop.id}"),
            ]
        self._decir(wa_id, f"{resumen}\n\n¿Confirmas?", botones)

    def _cancelar(self, db: Session, tel10: str, wa_id: str, prop_id: int) -> None:
        res = db.execute(
            update(WhatsAppPropuesta)
            .where(
                WhatsAppPropuesta.id == prop_id,
                WhatsAppPropuesta.telefono == tel10,
                WhatsAppPropuesta.estado == "pendiente",
            )
            .values(estado="cancelada")
        )
        db.commit()
        self._decir(wa_id, "Cobro cancelado. No se generó nada." if res.rowcount == 1 else "Esa propuesta ya no estaba vigente.")

    def _ejecutar(self, db: Session, tel10: str, wa_id: str, prop_id: int, *, forzar_push: bool = False) -> None:
        # Reclamo atómico: dos toques al botón no pueden crear dos cobros.
        res = db.execute(
            update(WhatsAppPropuesta)
            .where(
                WhatsAppPropuesta.id == prop_id,
                WhatsAppPropuesta.telefono == tel10,
                WhatsAppPropuesta.estado == "pendiente",
            )
            .values(estado="confirmada")
        )
        db.commit()
        if res.rowcount != 1:
            self._decir(wa_id, "Esa propuesta ya no está vigente.")
            return
        prop = db.get(WhatsAppPropuesta, prop_id)
        if prop is None or ahora_utc() - prop.creada_en > timedelta(seconds=self.settings.whatsapp_propuesta_vigencia_seg):
            if prop is not None:
                prop.estado = "expirada"
                db.commit()
            self._decir(
                wa_id,
                f"Pasaron más de {self.settings.whatsapp_propuesta_vigencia_seg // 60 or 1} minutos. Por seguridad, pídeme el cobro otra vez.",
            )
            return

        d = json.loads(prop.datos)
        tel_cliente: str | None = None
        tel_push: str | None = None
        try:
            if d["accion"] == "libre":
                tel_push = d.get("telefono")
                tel_cliente = tel_push
                cobro = cobros_dueno.crear_libre(
                    db,
                    self.pey,
                    self.settings,
                    d["monto_cts"],
                    d["concepto"],
                    d["canal"],
                    tel_push,
                    origen="whatsapp",
                )
            else:
                cita = db.scalar(select(Cita).where(Cita.codigo == d["cita"]))
                if cita is None:
                    db.rollback()
                    self._decir(wa_id, "No encontré esa cita. No se cobró nada.")
                    return
                tel_cita = normalizar_telefono(cita.cliente_contacto)
                canal = "push" if forzar_push else d["canal"]
                tel_push = tel_cita if canal == "push" else d.get("telefono")
                tel_cliente = tel_cita
                cobro = cobros_dueno.crear(
                    db,
                    self.pey,
                    self.settings,
                    cita,
                    d["tipo"],
                    d["monto_cts"],
                    d["concepto"],
                    canal,
                    tel_push,
                    origen="whatsapp",
                )
        except ErrorCobroDueno as exc:
            db.rollback()
            self._decir(wa_id, f"{exc} No se cobró nada.")
            return
        except ErrorPey as exc:
            db.rollback()
            msg_pey = str(exc)
            if "no está registrado" in msg_pey.lower() or "CREATE_CODI_PN_ERROR" in msg_pey:
                self._decir(wa_id, "Ese celular no está registrado en CoDi (Banxico). Puedes cobrarle con un QR en su lugar.")
            else:
                self._decir(wa_id, "No pude generar el cobro con el banco en este momento. No se cobró nada; intenta de nuevo en unos segundos.")
            return

        if self.on_cobro_creado is not None:
            try:
                self.on_cobro_creado(db, cobro, tel_cliente)
            except Exception:
                logger.exception("Error en callback on_cobro_creado para cobro %s", cobro.id)

        self._entregar_cobro(wa_id, cobro, tel_push or cobro.telefono)

    def _entregar_cobro(self, wa_id: str, cobro: Cobro, telefono_destino: str | None = None) -> None:
        vence = cobro.expira_en.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(self.settings.zona_horaria))
        hora_vence = _hora12(vence.replace(tzinfo=None))
        base = (self.settings.public_base_url or "").strip().rstrip("/")
        link = f"\nLink de pago: {base}/p/{cobro.codigo}" if base and cobro.codigo else ""
        if cobro.canal == "qr" and cobro.qr_string:
            png_rgb = _qr_png_rgb(cobro.qr_string, scale=8, border=4)
            pie = (
                f"Cobro de {_pesos(cobro.monto_cts)}. Pídele que lo escanee con la app de su banco (CoDi). "
                f"Vence a las {hora_vence}. Te aviso cuando pague.{link}"
            )
            self._marcar_saliente(self.wa.enviar_imagen(wa_id, png_rgb, pie))
        else:
            tel_fmt = formatear_telefono(telefono_destino) if telefono_destino and len(telefono_destino) == 10 else (telefono_destino or "")
            self._decir(
                wa_id,
                f"Solicitud de {_pesos(cobro.monto_cts)} enviada al {tel_fmt}. Le llegará a su banco; te aviso cuando pague. Vence a las {hora_vence}.{link}",
            )

    # ------------------------------------------------------------------ botones interactivos
    def _boton(self, db: Session, tel10: str, wa_id: str, boton_id: str) -> None:
        accion, _, ident = (boton_id or "").partition(":")
        if not ident.isdigit():
            return
        n = int(ident)
        if accion == "ok":
            self._ejecutar(db, tel10, wa_id, n, forzar_push=False)
        elif accion == "okp":
            self._ejecutar(db, tel10, wa_id, n, forzar_push=True)
        elif accion == "no":
            self._cancelar(db, tel10, wa_id, n)
        elif accion in ("pa", "pr"):
            try:
                if accion == "pa":
                    p = promociones.aceptar_promocion(db, self.settings, n)
                    self._decir(wa_id, f"Promoción activa: {p.descuento_pct}% el {p.fecha:%d/%m} de {p.hora_inicio:%H:%M} a {p.hora_fin:%H:%M}.")
                else:
                    promociones.rechazar_promocion(db, n)
                    self._decir(wa_id, "Promoción rechazada.")
            except promociones.ErrorPromocion as exc:
                db.rollback()
                self._decir(wa_id, str(exc))

    # ------------------------------------------------------------------ avisos (eventos → WhatsApp)
    def _notificar(self, wa_id: str, en_ventana: bool, texto: str, botones: BotonesWA | None = None) -> bool:
        """Envía respetando la ventana de 24h. Devuelve True si envió, False si se omitió por falta de plantilla."""
        if en_ventana:
            self._decir(wa_id, texto, botones)
            return True
        if self.settings.whatsapp_template_aviso:
            self._marcar_saliente(self.wa.enviar_plantilla(wa_id, self.settings.whatsapp_template_aviso, [texto]))
            return True
        logger.info("Ventana de 24h cerrada y sin whatsapp_template_aviso; se omite aviso de WhatsApp.")
        return False

    def avisar(self) -> int:
        """Envía al dueño los eventos nuevos, resumen diario y sugerencias de promoción sin retener bloqueos en red."""
        enviados = 0
        with self.factory() as db:
            dueno = dueno_vinculado(db)
            if dueno is None:
                db.rollback()
                return 0
            wa_id_dueno = dueno.wa_id
            en_ventana = ventana_24h_activa(dueno)
            negocio_svc.refrescar(db, self.settings)
            st = self._estado(db)
            eventos = db.scalars(select(Evento).where(Evento.id > st.ultimo_evento_id).order_by(Evento.id).limit(50)).all()
            lote = [(ev.id, self._texto_evento(db, ev)) for ev in eventos]
            db.rollback()  # suelta el candado de lectura antes de llamar a WhatsApp

            for ev_id, texto in lote:
                if texto:
                    if self._notificar(wa_id_dueno, en_ventana, texto):
                        enviados += 1
                st_actual = self._estado(db)
                st_actual.ultimo_evento_id = ev_id
                db.commit()
            enviados += self._avisos_unicos(db, wa_id_dueno, en_ventana)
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

    def _avisos_unicos(self, db: Session, wa_id_dueno: str, en_ventana: bool) -> int:
        n = 0
        ahora = agenda.ahora_local(self.settings)

        # Resumen de la mañana
        clave = f"resumen:{ahora.date().isoformat()}"
        if f"{ahora:%H:%M}" >= self.settings.telegram_resumen_hora and db.get(WhatsAppAviso, clave) is None:
            ini = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
            citas = db.scalars(
                select(Cita)
                .where(
                    Cita.inicio >= ini,
                    Cita.inicio < ini + timedelta(days=1),
                    Cita.sintetica.is_(False),
                    Cita.estado.in_([EstadoCita.CONFIRMADA.value, EstadoCita.COMPLETADA.value]),
                )
                .order_by(Cita.inicio)
            ).all()
            cuerpo = (
                "Buenos días. Hoy tienes:\n" + "\n".join(self._linea_cita(db, c) for c in citas)
                if citas
                else "Buenos días. Hoy no tienes citas confirmadas todavía."
            )
            db.rollback()
            if self._notificar(wa_id_dueno, en_ventana, cuerpo):
                db.add(WhatsAppAviso(clave=clave))
                db.commit()
                n += 1

        # Promociones sugeridas
        promos_pendientes: list[tuple[str, int, str]] = []
        for p in db.scalars(
            select(Promocion).where(Promocion.estado == "SUGERIDA", Promocion.fecha >= ahora.date()).order_by(Promocion.id).limit(3)
        ):
            clave = f"promo:{p.id}"
            if db.get(WhatsAppAviso, clave) is not None:
                continue
            texto = (
                f"Sugerencia de promoción: {p.descuento_pct}% de descuento el "
                f"{promociones.DIAS[p.fecha.weekday()]} {p.fecha:%d/%m} de {p.hora_inicio:%H:%M} a {p.hora_fin:%H:%M}.\n{p.motivo}"
            )
            promos_pendientes.append((clave, p.id, texto))
        db.rollback()

        for clave, promo_id, texto in promos_pendientes:
            if self._notificar(wa_id_dueno, en_ventana, texto, [("Aceptar", f"pa:{promo_id}"), ("Rechazar", f"pr:{promo_id}")]):
                db.add(WhatsAppAviso(clave=clave))
                db.commit()
                n += 1
        return n
