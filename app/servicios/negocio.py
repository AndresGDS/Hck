"""Configuración del negocio editable desde el panel: giro, textos que ve el cliente, horario, servicios y recursos.

La fila `negocio` manda sobre las variables de entorno (que solo dan los valores iniciales). Como puede haber varias
instancias, cada petición refresca la configuración desde la base con una caché corta.
"""
import logging
import time as _time
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import Cita, Negocio, Recurso, Servicio, ahora_utc

logger = logging.getLogger(__name__)

CAMPOS_TEXTO = ("nombre", "titulo", "descripcion", "direccion", "telefono", "etiqueta_servicio", "etiqueta_recurso", "etiqueta_cliente")
SLOTS_PERMITIDOS = (10, 15, 20, 30, 45, 60)
_TTL = 2.0
_ultimo: dict[int, float] = {}

_DESC = "Elige {servicio_l} y horario. Tu cita queda confirmada en cuanto pagas por CoDi: elige si apartas con un anticipo o pagas todo desde ahora."

# Plantillas por giro: solo textos y etiquetas (y servicios de ejemplo opcionales). Los precios son ejemplos para editar.
PLANTILLAS: dict[str, dict] = {
    "salon": {
        "nombre": "Salón de belleza / barbería", "titulo": "Aparta tu lugar", "descripcion": _DESC.format(servicio_l="tu servicio"),
        "etiqueta_servicio": "Servicio", "etiqueta_recurso": "Silla", "etiqueta_cliente": "Cliente", "aviso": "",
        "servicios": [("Corte", 30, 20000, 50), ("Barba", 30, 15000, 50), ("Corte y barba", 60, 30000, 40), ("Color", 90, 60000, 40)],
        "recursos": ["Silla 1", "Silla 2"],
    },
    "consultorio": {
        "nombre": "Consultorio médico", "titulo": "Agenda tu consulta",
        "descripcion": "Elige el tipo de consulta y tu horario. Tu cita queda confirmada en cuanto pagas por CoDi: puedes dejar un anticipo o cubrir la consulta completa desde ahora.",
        "etiqueta_servicio": "Consulta", "etiqueta_recurso": "Consultorio", "etiqueta_cliente": "Paciente",
        "aviso": "Solo pide nombre y contacto. No captures diagnósticos ni datos de salud en esta herramienta.",
        "servicios": [("Consulta general", 30, 50000, 30), ("Consulta de seguimiento", 20, 35000, 30), ("Revisión de resultados", 20, 30000, 30)],
        "recursos": ["Consultorio 1"],
    },
    "dentista": {
        "nombre": "Consultorio dental", "titulo": "Agenda tu cita dental",
        "descripcion": "Elige el tratamiento y tu horario. Tu cita queda confirmada en cuanto pagas por CoDi, con anticipo o el total.",
        "etiqueta_servicio": "Tratamiento", "etiqueta_recurso": "Sillón", "etiqueta_cliente": "Paciente",
        "aviso": "Solo pide nombre y contacto. No captures historial clínico en esta herramienta.",
        "servicios": [("Revisión y limpieza", 45, 60000, 30), ("Resina", 60, 90000, 40), ("Valoración", 30, 40000, 30)],
        "recursos": ["Sillón 1"],
    },
    "spa": {
        "nombre": "Spa / estética", "titulo": "Reserva tu momento",
        "descripcion": "Elige tu tratamiento y horario. Tu lugar queda apartado en cuanto pagas por CoDi, con anticipo o el total.",
        "etiqueta_servicio": "Tratamiento", "etiqueta_recurso": "Cabina", "etiqueta_cliente": "Cliente", "aviso": "",
        "servicios": [("Masaje relajante", 60, 80000, 40), ("Facial", 45, 60000, 40), ("Manicura", 45, 40000, 50)],
        "recursos": ["Cabina 1", "Cabina 2"],
    },
    "otro": {
        "nombre": "Otro negocio de citas", "titulo": "Reserva tu cita",
        "descripcion": "Elige el servicio y tu horario. Tu cita queda confirmada en cuanto pagas por CoDi, con anticipo o el total.",
        "etiqueta_servicio": "Servicio", "etiqueta_recurso": "Lugar", "etiqueta_cliente": "Cliente", "aviso": "",
        "servicios": [("Servicio", 30, 20000, 50)], "recursos": ["Lugar 1"],
    },
}


class ErrorNegocio(Exception):
    codigo_http = 400


class NoEncontrado(ErrorNegocio):
    codigo_http = 404


class Conflicto(ErrorNegocio):
    codigo_http = 409


class Invalido(ErrorNegocio):
    codigo_http = 422


def obtener(db: Session, settings: Settings) -> Negocio:
    n = db.get(Negocio, 1)
    if n is None:
        n = Negocio(
            id=1, nombre=settings.negocio_nombre, giro=settings.negocio_giro, titulo=settings.negocio_titulo,
            descripcion=settings.negocio_descripcion, direccion=settings.negocio_direccion, telefono=settings.negocio_telefono,
            etiqueta_servicio=settings.etiqueta_servicio, etiqueta_recurso=settings.etiqueta_recurso, etiqueta_cliente=settings.etiqueta_cliente,
            apertura=settings.apertura, cierre=settings.cierre, dias_abiertos=settings.dias_abiertos, slot_min=settings.slot_min,
            min_anticipacion_min=settings.min_anticipacion_min,
        )
        db.add(n)
        try:
            db.commit()
        except Exception:  # otra instancia la creó al mismo tiempo
            db.rollback()
            n = db.get(Negocio, 1)
    return n


def aplicar(settings: Settings, n: Negocio) -> None:
    settings.negocio_nombre, settings.negocio_giro, settings.negocio_titulo = n.nombre, n.giro, n.titulo
    settings.negocio_descripcion, settings.negocio_direccion, settings.negocio_telefono = n.descripcion, n.direccion, n.telefono
    settings.etiqueta_servicio, settings.etiqueta_recurso, settings.etiqueta_cliente = n.etiqueta_servicio, n.etiqueta_recurso, n.etiqueta_cliente
    settings.apertura, settings.cierre, settings.dias_abiertos = n.apertura, n.cierre, n.dias_abiertos
    settings.slot_min, settings.min_anticipacion_min = n.slot_min, n.min_anticipacion_min
    settings.cobros_activos = not n.cobros_pausados


def refrescar(db: Session, settings: Settings, forzar: bool = False) -> None:
    ahora = _time.monotonic()
    if not forzar and ahora - _ultimo.get(id(settings), -1e9) < _TTL:
        return
    aplicar(settings, obtener(db, settings))
    _ultimo[id(settings)] = ahora


def a_dict(n: Negocio) -> dict:
    return {c: getattr(n, c) for c in (*CAMPOS_TEXTO, "giro", "apertura", "cierre", "slot_min", "min_anticipacion_min", "cobros_pausados")} | {
        "dias_abiertos": sorted(int(x) for x in n.dias_abiertos.split(",") if x != "")
    }


def catalogo_giros() -> list[dict]:
    return [{"clave": k, "nombre": v["nombre"], "aviso": v["aviso"], "etiqueta_servicio": v["etiqueta_servicio"],
             "etiqueta_recurso": v["etiqueta_recurso"], "etiqueta_cliente": v["etiqueta_cliente"], "servicios": len(v["servicios"])}
            for k, v in PLANTILLAS.items()]


def _hhmm_valido(v: str) -> bool:
    try:
        h, m = v.split(":")
        return len(v) == 5 and 0 <= int(h) <= 23 and 0 <= int(m) <= 59
    except ValueError:
        return False


def _futuras_activas(db: Session) -> int:
    return db.scalar(
        select(func.count()).select_from(Cita).where(
            Cita.estado.in_(("PENDIENTE_PAGO", "CONFIRMADA")), Cita.inicio >= datetime.now(), Cita.sintetica.is_(False)
        )
    ) or 0


def actualizar(db: Session, settings: Settings, cambios: dict) -> Negocio:
    n = obtener(db, settings)
    for k in CAMPOS_TEXTO:
        if k in cambios and cambios[k] is not None:
            v = str(cambios[k]).strip()
            if k in ("nombre", "titulo", "etiqueta_servicio", "etiqueta_recurso", "etiqueta_cliente") and len(v) < 2:
                raise Invalido(f"«{k.replace('_', ' ')}» necesita al menos 2 caracteres.")
            setattr(n, k, v)
    if cambios.get("giro") is not None:
        if cambios["giro"] not in PLANTILLAS:
            raise Invalido("Giro desconocido.")
        n.giro = cambios["giro"]
    ap, ci = cambios.get("apertura", n.apertura), cambios.get("cierre", n.cierre)
    if not (_hhmm_valido(ap) and _hhmm_valido(ci)) or ap >= ci:
        raise Invalido("Horario inválido: usa HH:MM y que la apertura sea antes del cierre.")
    n.apertura, n.cierre = ap, ci
    if cambios.get("dias_abiertos") is not None:
        dias = sorted({int(d) for d in cambios["dias_abiertos"]})
        if not dias or any(d < 0 or d > 6 for d in dias):
            raise Invalido("Elige al menos un día de atención (0 = lunes ... 6 = domingo).")
        n.dias_abiertos = ",".join(str(d) for d in dias)
    if cambios.get("slot_min") is not None and int(cambios["slot_min"]) != n.slot_min:
        if int(cambios["slot_min"]) not in SLOTS_PERMITIDOS:
            raise Invalido(f"El intervalo debe ser uno de {SLOTS_PERMITIDOS} minutos.")
        if _futuras_activas(db):
            raise Conflicto("No se puede cambiar el intervalo mientras haya citas futuras pendientes o confirmadas.")
        n.slot_min = int(cambios["slot_min"])
    if cambios.get("min_anticipacion_min") is not None:
        v = int(cambios["min_anticipacion_min"])
        if not 0 <= v <= 1440:
            raise Invalido("La anticipación mínima debe estar entre 0 y 1440 minutos.")
        n.min_anticipacion_min = v
    if cambios.get("cobros_pausados") is not None:
        n.cobros_pausados = bool(cambios["cobros_pausados"])
        logger.warning("Cobros %s por el dueño", "PAUSADOS" if n.cobros_pausados else "reactivados")
    n.actualizado_en = ahora_utc()
    db.commit()
    refrescar(db, settings, forzar=True)
    logger.info("Configuración del negocio actualizada")
    return n


def aplicar_plantilla(db: Session, settings: Settings, giro: str, agregar_servicios: bool) -> tuple[Negocio, int]:
    pl = PLANTILLAS.get(giro)
    if pl is None:
        raise Invalido("Giro desconocido.")
    n = obtener(db, settings)
    n.giro, n.titulo, n.descripcion = giro, pl["titulo"], pl["descripcion"]
    n.etiqueta_servicio, n.etiqueta_recurso, n.etiqueta_cliente = pl["etiqueta_servicio"], pl["etiqueta_recurso"], pl["etiqueta_cliente"]
    nuevos = 0
    if agregar_servicios:
        existentes = {s.nombre.lower() for s in db.scalars(select(Servicio))}
        for nombre, dur, precio, pct in pl["servicios"]:
            if nombre.lower() not in existentes:
                db.add(Servicio(nombre=nombre, duracion_min=dur, precio_cts=precio, anticipo_pct=pct, activo=True))
                nuevos += 1
        if not db.scalar(select(func.count()).select_from(Recurso).where(Recurso.activo.is_(True))):
            db.add(Recurso(nombre=pl["recursos"][0], activo=True))
    n.actualizado_en = ahora_utc()
    db.commit()
    refrescar(db, settings, forzar=True)
    return n, nuevos


# ------------------------------------------------------------------ servicios y recursos
def _validar_servicio(d: dict) -> dict:
    nombre = str(d.get("nombre", "")).strip()
    if not 2 <= len(nombre) <= 60:
        raise Invalido("El nombre debe tener entre 2 y 60 caracteres.")
    dur, pct, precio = int(d["duracion_min"]), int(d["anticipo_pct"]), int(round(float(d["precio"]) * 100))
    if not 5 <= dur <= 480:
        raise Invalido("La duración debe estar entre 5 y 480 minutos.")
    if not 1 <= pct <= 100:
        raise Invalido("El anticipo debe ser de 1% a 100%.")
    if not 100 <= precio <= 10_000_000:
        raise Invalido("El precio debe ser de al menos $1.00 y como máximo $100,000.")
    return {"nombre": nombre, "duracion_min": dur, "anticipo_pct": pct, "precio_cts": precio}


def servicio_json(s: Servicio) -> dict:
    return {"id": s.id, "nombre": s.nombre, "duracion_min": s.duracion_min, "precio": f"{s.precio_cts / 100:.2f}", "anticipo_pct": s.anticipo_pct, "activo": s.activo}


def crear_servicio(db: Session, d: dict) -> Servicio:
    s = Servicio(**_validar_servicio(d), activo=True)
    db.add(s)
    db.commit()
    return s


def editar_servicio(db: Session, servicio_id: int, d: dict) -> Servicio:
    s = db.get(Servicio, servicio_id)
    if s is None:
        raise NoEncontrado("Servicio no encontrado.")
    if "activo" in d and d["activo"] is not None and not d["activo"]:
        if not db.scalar(select(func.count()).select_from(Servicio).where(Servicio.activo.is_(True), Servicio.id != s.id)):
            raise Conflicto("Debe quedar al menos un servicio activo.")
    base = {"nombre": s.nombre, "duracion_min": s.duracion_min, "anticipo_pct": s.anticipo_pct, "precio": s.precio_cts / 100} | {
        k: v for k, v in d.items() if k in ("nombre", "duracion_min", "anticipo_pct", "precio") and v is not None}
    for k, v in _validar_servicio(base).items():
        setattr(s, k, v)  # las citas ya reservadas conservan su precio (se guarda en la cita)
    if d.get("activo") is not None:
        s.activo = bool(d["activo"])
    db.commit()
    return s


def recurso_json(r: Recurso) -> dict:
    return {"id": r.id, "nombre": r.nombre, "activo": r.activo}


def crear_recurso(db: Session, nombre: str) -> Recurso:
    nombre = nombre.strip()
    if not 1 <= len(nombre) <= 60:
        raise Invalido("El nombre debe tener entre 1 y 60 caracteres.")
    r = Recurso(nombre=nombre, activo=True)
    db.add(r)
    db.commit()
    return r


def editar_recurso(db: Session, recurso_id: int, nombre: str | None, activo: bool | None) -> Recurso:
    r = db.get(Recurso, recurso_id)
    if r is None:
        raise NoEncontrado("No encontrado.")
    if nombre is not None:
        if not 1 <= len(nombre.strip()) <= 60:
            raise Invalido("El nombre debe tener entre 1 y 60 caracteres.")
        r.nombre = nombre.strip()
    if activo is not None:
        if not activo and not db.scalar(select(func.count()).select_from(Recurso).where(Recurso.activo.is_(True), Recurso.id != r.id)):
            raise Conflicto("Debe quedar al menos un lugar de atención activo.")
        r.activo = activo
    db.commit()
    return r
