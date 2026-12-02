import hmac
import io
import logging
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import segno
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import Base, crear_engine, crear_session_factory
from app.estados import CitaNoEncontrada, Disparador, EstadoCita, TransicionInvalida, avanzar_estado
from app.ia import asistente_dueno, reserva_chat
from app.ia.llm import LLMBase, crear_llm
from app.models import Cita, Cobro, Evento, Promocion, Recurso, Servicio
from app.pey import ClientePey, ClientePeyBase, ErrorFirma, ErrorPayload, ErrorPey
from app.seed import sembrar_demo
from app.servicios import agenda, negocio as negocio_svc, pagos, promociones
from app.tareas import iniciar_tareas

logger = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


# ------------------------------------------------------------------ esquemas
class CrearCitaIn(BaseModel):
    servicio_id: int
    inicio: datetime = Field(description="Hora local del negocio, ISO 8601 sin zona (YYYY-MM-DDTHH:MM)")
    nombre: str = Field(min_length=2, max_length=120)
    contacto: str = Field(min_length=3, max_length=120)
    canal: str = "qr"
    pago: str = Field(default="anticipo", pattern="^(anticipo|total)$", description="Qué paga ahora por CoDi")
    telefono: Optional[str] = Field(default=None, max_length=10)


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def _pesos(cts: int) -> str:
    return f"{cts / 100:.2f}"


def _cita_publica(db: Session, cita: Cita) -> dict:
    servicio = db.get(Servicio, cita.servicio_id)
    cobro = db.scalar(select(Cobro).where(Cobro.cita_id == cita.id))
    ahora_cts = cobro.monto_cts if cobro else (cita.precio_cts if cita.pago_total else cita.anticipo_cts)
    return {
        "codigo": cita.codigo,
        "estado": cita.estado,
        "servicio": servicio.nombre if servicio else "",
        "inicio": cita.inicio.isoformat(),
        "precio": _pesos(cita.precio_cts),
        "anticipo": _pesos(cita.anticipo_cts),
        "pago": "total" if cita.pago_total else "anticipo",
        "cobrado_ahora": _pesos(ahora_cts),
        "saldo_local": _pesos(cita.precio_cts - ahora_cts),
        "descuento": _pesos(cita.descuento_cts) if cita.descuento_cts else None,
        "canal": cobro.canal if cobro else None,
        "vence_en": _iso_utc(cobro.expira_en if cobro else cita.vence_en),
        "qr_url": f"/api/citas/{cita.codigo}/qr.svg" if cobro and cobro.canal == "qr" and cita.estado == EstadoCita.PENDIENTE_PAGO.value else None,
    }


def _cita_admin(db: Session, cita: Cita) -> dict:
    base = _cita_publica(db, cita)
    cobro = db.scalar(select(Cobro).where(Cobro.cita_id == cita.id))
    recurso = db.get(Recurso, cita.recurso_id)
    base.update(
        {
            "cliente": cita.cliente_nombre,
            "contacto": cita.cliente_contacto,
            "recurso": recurso.nombre if recurso else "",
            "cobro_estado": cobro.estado if cobro else None,
        }
    )
    return base


# ----------------------------------------------------------------- aplicación
def crear_app(
    settings: Optional[Settings] = None,
    pey: Optional[ClientePeyBase] = None,
    session_factory: Optional[sessionmaker[Session]] = None,
    llm: Optional[LLMBase] = None,
) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if session_factory is None:
        engine = crear_engine(settings.database_url)
        session_factory = crear_session_factory(engine)
    else:
        engine = session_factory.kw["bind"]
    if pey is None:
        pey = ClientePey(
            base_url=settings.pey_api_base_url,
            api_key=settings.pey_api_key,
            webhook_secret=settings.pey_webhook_secret,
            bank_account_id=settings.pey_bank_account_id,
            timeout=settings.pey_http_timeout,
        )

    if llm is None:
        llm = crear_llm(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        Base.metadata.create_all(engine)
        if settings.sembrar_demo:
            with session_factory() as db:
                sembrar_demo(db)
        tareas = iniciar_tareas(session_factory, settings, pey, llm) if settings.tareas_activas else []
        try:
            yield
        finally:
            for t in tareas:
                t.cancel()

    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.pey = pey
    app.state.llm = llm
    app.state.session_factory = session_factory

    def get_db():
        db = session_factory()
        try:
            negocio_svc.refrescar(db, settings)  # la configuración editable manda (con caché de 2 s)
            yield db
        finally:
            db.close()

    def exigir_admin(x_admin_token: str = Header(default="")) -> None:
        if not settings.admin_token:
            raise HTTPException(503, "ADMIN_TOKEN no está configurado en el servidor.")
        if not hmac.compare_digest(x_admin_token, settings.admin_token):
            raise HTTPException(401, "Token de administrador inválido.")

    # ------------------------------------------------------------- errores
    @app.exception_handler(agenda.ErrorReserva)
    async def _err_reserva(_: Request, exc: agenda.ErrorReserva):
        return JSONResponse(status_code=exc.codigo_http, content={"detail": str(exc)})

    @app.exception_handler(ErrorPey)
    async def _err_pey(_: Request, exc: ErrorPey):
        logger.error("Error del proveedor de pagos: %s", exc)
        return JSONResponse(
            status_code=502,
            content={"detail": "No pudimos generar el cobro en este momento. Intenta de nuevo en unos segundos."},
        )

    @app.exception_handler(negocio_svc.ErrorNegocio)
    async def _err_negocio(_: Request, exc: negocio_svc.ErrorNegocio):
        return JSONResponse(status_code=exc.codigo_http, content={"detail": str(exc)})

    @app.exception_handler(promociones.ErrorPromocion)
    async def _err_promo(_: Request, exc: promociones.ErrorPromocion):
        return JSONResponse(status_code=exc.codigo_http, content={"detail": str(exc)})

    @app.exception_handler(TransicionInvalida)
    async def _err_transicion(_: Request, exc: TransicionInvalida):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(CitaNoEncontrada)
    async def _err_no_encontrada(_: Request, exc: CitaNoEncontrada):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    # --------------------------------------------------------------- páginas
    @app.get("/", include_in_schema=False)
    def pagina_reserva():
        return FileResponse(STATIC / "reservar.html")

    @app.get("/panel", include_in_schema=False)
    def pagina_panel():
        return FileResponse(STATIC / "panel.html")

    @app.get("/health")
    def health():
        return {"status": "ok", "app": settings.app_name}

    # ---------------------------------------------------------- API pública
    @app.get("/api/negocio")
    def negocio(db: Session = Depends(get_db)):
        return negocio_svc.a_dict(negocio_svc.obtener(db, settings)) | {"push_habilitado": settings.push_habilitado}

    @app.get("/api/servicios")
    def servicios(db: Session = Depends(get_db)):
        rows = db.scalars(select(Servicio).where(Servicio.activo.is_(True)).order_by(Servicio.id)).all()
        return [
            {
                "id": s.id,
                "nombre": s.nombre,
                "duracion_min": s.duracion_min,
                "precio": _pesos(s.precio_cts),
                "anticipo": _pesos(agenda.calcular_precio(s, datetime.now())[1]),
            }
            for s in rows
        ]

    @app.get("/api/disponibilidad")
    def disponibilidad(servicio_id: int, fecha: date, db: Session = Depends(get_db)):
        servicio = db.get(Servicio, servicio_id)
        if servicio is None or not servicio.activo:
            raise HTTPException(404, "Servicio no encontrado.")
        detalle = agenda.disponibilidad_detalle(db, settings, servicio, fecha)
        return {"fecha": fecha.isoformat(), "horarios": [d["hora"] for d in detalle], "detalle": detalle}

    @app.post("/api/citas", status_code=201)
    def crear_cita(payload: CrearCitaIn, db: Session = Depends(get_db)):
        res = agenda.reservar(
            db, pey, settings,
            servicio_id=payload.servicio_id,
            inicio=payload.inicio.replace(tzinfo=None),
            nombre=payload.nombre,
            contacto=payload.contacto,
            canal=payload.canal,
            telefono=payload.telefono,
            pago=payload.pago,
        )
        return _cita_publica(db, res.cita)

    class MensajeIn(BaseModel):
        rol: str = Field(pattern="^(usuario|asistente)$")
        texto: str = Field(min_length=1, max_length=reserva_chat.MAX_CARACTERES)

    class ChatIn(BaseModel):
        mensajes: list[MensajeIn] = Field(min_length=1, max_length=reserva_chat.MAX_TURNOS)

    _chat_ventana: dict[str, list[float]] = {}

    def _limitar_chat(ip: str) -> None:
        """Tope simple por IP para no regalar cuota del LLM (en memoria; con varias instancias se aplica por instancia)."""
        ahora = time.monotonic()
        marcas = [t for t in _chat_ventana.get(ip, []) if ahora - t < 60]
        if len(marcas) >= settings.chat_max_por_minuto:
            raise HTTPException(status_code=429, detail="Demasiados mensajes. Espera un momento o usa el formulario.")
        marcas.append(ahora)
        _chat_ventana[ip] = marcas

    @app.get("/api/chat/estado")
    def chat_estado():
        return {"disponible": app.state.llm is not None}

    @app.post("/api/chat")
    def chat(payload: ChatIn, request: Request, db: Session = Depends(get_db)):
        if app.state.llm is None:
            return {"respuesta": "El asistente no está disponible. Puedes reservar con el formulario.", "propuesta": None, "no_disponible": True}
        if payload.mensajes[-1].rol != "usuario":
            raise HTTPException(status_code=422, detail="El último mensaje debe ser del usuario.")
        _limitar_chat(request.client.host if request.client else "?")
        return reserva_chat.responder(db, settings, app.state.llm, [m.model_dump() for m in payload.mensajes])

    def _cita_por_codigo(db: Session, codigo: str) -> Cita:
        cita = db.scalar(select(Cita).where(Cita.codigo == codigo))
        if cita is None:
            raise CitaNoEncontrada("Cita no encontrada.")
        return cita

    @app.get("/api/citas/{codigo}")
    def estado_cita(codigo: str, db: Session = Depends(get_db)):
        return _cita_publica(db, _cita_por_codigo(db, codigo))

    @app.get("/api/citas/{codigo}/qr.svg")
    def qr_svg(codigo: str, db: Session = Depends(get_db)):
        cita = _cita_por_codigo(db, codigo)
        cobro = db.scalar(select(Cobro).where(Cobro.cita_id == cita.id))
        if cobro is None or not cobro.qr_string or cita.estado != EstadoCita.PENDIENTE_PAGO.value:
            raise HTTPException(404, "No hay un código de pago vigente para esta cita.")
        buf = io.BytesIO()
        segno.make(cobro.qr_string, error="m").save(buf, kind="svg", scale=7, border=2, dark="#0c0c0d", light="#f4efe6")
        return Response(content=buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    # -------------------------------------------------------------- webhook
    @app.post("/webhooks/pey")
    async def webhook_pey(request: Request):
        raw = await request.body()
        headers = dict(request.headers)

        def _procesar() -> dict:
            with session_factory() as db:
                return pagos.procesar_webhook(db, settings, pey, raw, headers)

        try:
            resultado = await run_in_threadpool(_procesar)
        except ErrorFirma as exc:
            logger.warning("Webhook rechazado por firma: %s", exc)
            raise HTTPException(401, "Firma inválida.")
        except ErrorPayload as exc:
            logger.warning("Webhook malformado: %s", exc)
            raise HTTPException(400, str(exc))
        return JSONResponse(status_code=200, content=resultado)

    # --------------------------------------------------------------- admin
    @app.get("/api/admin/resumen", dependencies=[Depends(exigir_admin)])
    def admin_resumen(db: Session = Depends(get_db)):
        por_estado = dict(db.execute(select(Cita.estado, func.count()).where(Cita.sintetica.is_(False)).group_by(Cita.estado)).all())
        ingresos = db.scalar(
            select(func.coalesce(func.sum(Cobro.monto_cts), 0)).where(Cobro.estado == "pagado")
        )
        return {"por_estado": por_estado, "anticipos_cobrados": _pesos(int(ingresos or 0))}

    @app.get("/api/admin/citas", dependencies=[Depends(exigir_admin)])
    def admin_citas(
        dias: int = Query(default=14, ge=1, le=90),
        db: Session = Depends(get_db),
    ):
        desde = datetime.now() - timedelta(days=1)
        hasta = datetime.now() + timedelta(days=dias)
        rows = db.scalars(
            select(Cita).where(Cita.inicio >= desde, Cita.inicio <= hasta, Cita.sintetica.is_(False)).order_by(Cita.inicio).limit(500)
        ).all()
        return [_cita_admin(db, c) for c in rows]

    @app.get("/api/admin/citas/{codigo}/eventos", dependencies=[Depends(exigir_admin)])
    def admin_eventos(codigo: str, db: Session = Depends(get_db)):
        cita = _cita_por_codigo(db, codigo)
        evs = db.scalars(select(Evento).where(Evento.cita_id == cita.id).order_by(Evento.id)).all()
        return [{"ts": _iso_utc(e.ts), "tipo": e.tipo, "detalle": e.detalle} for e in evs]

    @app.get("/api/admin/eventos", dependencies=[Depends(exigir_admin)])
    def admin_eventos_recientes(db: Session = Depends(get_db)):
        evs = db.scalars(select(Evento).order_by(Evento.id.desc()).limit(40)).all()
        return [{"ts": _iso_utc(e.ts), "tipo": e.tipo, "detalle": e.detalle, "cita_id": e.cita_id} for e in evs]

    def _accion(db: Session, codigo: str, disparador: Disparador) -> dict:
        cita = _cita_por_codigo(db, codigo)
        avanzar_estado(db, cita, disparador, "Acción del dueño desde el panel.")
        if disparador == Disparador.CANCELAR:
            agenda.liberar(db, cita.id)
        db.commit()
        return _cita_admin(db, cita)

    @app.post("/api/admin/citas/{codigo}/completar", dependencies=[Depends(exigir_admin)])
    def admin_completar(codigo: str, db: Session = Depends(get_db)):
        return _accion(db, codigo, Disparador.COMPLETAR)

    @app.post("/api/admin/citas/{codigo}/no-show", dependencies=[Depends(exigir_admin)])
    def admin_no_show(codigo: str, db: Session = Depends(get_db)):
        return _accion(db, codigo, Disparador.MARCAR_NO_SHOW)

    @app.post("/api/admin/citas/{codigo}/cancelar", dependencies=[Depends(exigir_admin)])
    def admin_cancelar(codigo: str, db: Session = Depends(get_db)):
        return _accion(db, codigo, Disparador.CANCELAR)

    # ------------------------------------------------- Mi negocio: giro, textos, horario, servicios, recursos
    class NegocioIn(BaseModel):
        nombre: Optional[str] = Field(default=None, max_length=80)
        giro: Optional[str] = None
        titulo: Optional[str] = Field(default=None, max_length=80)
        descripcion: Optional[str] = Field(default=None, max_length=400)
        direccion: Optional[str] = Field(default=None, max_length=160)
        telefono: Optional[str] = Field(default=None, max_length=40)
        etiqueta_servicio: Optional[str] = Field(default=None, max_length=30)
        etiqueta_recurso: Optional[str] = Field(default=None, max_length=30)
        etiqueta_cliente: Optional[str] = Field(default=None, max_length=30)
        apertura: Optional[str] = Field(default=None, pattern=r"^\d{2}:\d{2}$")
        cierre: Optional[str] = Field(default=None, pattern=r"^\d{2}:\d{2}$")
        dias_abiertos: Optional[list[int]] = None
        slot_min: Optional[int] = None
        min_anticipacion_min: Optional[int] = None

    class PlantillaIn(BaseModel):
        giro: str
        agregar_servicios: bool = False

    class ServicioIn(BaseModel):
        nombre: Optional[str] = Field(default=None, max_length=60)
        duracion_min: Optional[int] = Field(default=None, ge=5, le=480)
        precio: Optional[float] = Field(default=None, ge=0, le=100000)
        anticipo_pct: Optional[int] = Field(default=None, ge=1, le=100)
        activo: Optional[bool] = None

    class RecursoIn(BaseModel):
        nombre: Optional[str] = Field(default=None, max_length=60)
        activo: Optional[bool] = None

    @app.get("/api/admin/negocio", dependencies=[Depends(exigir_admin)])
    def admin_negocio(db: Session = Depends(get_db)):
        return {"negocio": negocio_svc.a_dict(negocio_svc.obtener(db, settings)), "giros": negocio_svc.catalogo_giros(), "slots_permitidos": list(negocio_svc.SLOTS_PERMITIDOS)}

    @app.put("/api/admin/negocio", dependencies=[Depends(exigir_admin)])
    def admin_negocio_guardar(cuerpo: NegocioIn, db: Session = Depends(get_db)):
        return negocio_svc.a_dict(negocio_svc.actualizar(db, settings, cuerpo.model_dump(exclude_none=True)))

    @app.post("/api/admin/negocio/plantilla", dependencies=[Depends(exigir_admin)])
    def admin_negocio_plantilla(cuerpo: PlantillaIn, db: Session = Depends(get_db)):
        n, nuevos = negocio_svc.aplicar_plantilla(db, settings, cuerpo.giro, cuerpo.agregar_servicios)
        return {"negocio": negocio_svc.a_dict(n), "servicios_agregados": nuevos}

    @app.get("/api/admin/servicios", dependencies=[Depends(exigir_admin)])
    def admin_servicios(db: Session = Depends(get_db)):
        return [negocio_svc.servicio_json(x) for x in db.scalars(select(Servicio).order_by(Servicio.id))]

    @app.post("/api/admin/servicios", status_code=201, dependencies=[Depends(exigir_admin)])
    def admin_servicio_crear(cuerpo: ServicioIn, db: Session = Depends(get_db)):
        faltan = [k for k in ("nombre", "duracion_min", "precio", "anticipo_pct") if getattr(cuerpo, k) is None]
        if faltan:
            raise HTTPException(status_code=422, detail="Faltan datos: " + ", ".join(faltan))
        return negocio_svc.servicio_json(negocio_svc.crear_servicio(db, cuerpo.model_dump()))

    @app.put("/api/admin/servicios/{servicio_id}", dependencies=[Depends(exigir_admin)])
    def admin_servicio_editar(servicio_id: int, cuerpo: ServicioIn, db: Session = Depends(get_db)):
        return negocio_svc.servicio_json(negocio_svc.editar_servicio(db, servicio_id, cuerpo.model_dump(exclude_none=True)))

    @app.get("/api/admin/recursos", dependencies=[Depends(exigir_admin)])
    def admin_recursos(db: Session = Depends(get_db)):
        return [negocio_svc.recurso_json(x) for x in db.scalars(select(Recurso).order_by(Recurso.id))]

    @app.post("/api/admin/recursos", status_code=201, dependencies=[Depends(exigir_admin)])
    def admin_recurso_crear(cuerpo: RecursoIn, db: Session = Depends(get_db)):
        return negocio_svc.recurso_json(negocio_svc.crear_recurso(db, cuerpo.nombre or ""))

    @app.put("/api/admin/recursos/{recurso_id}", dependencies=[Depends(exigir_admin)])
    def admin_recurso_editar(recurso_id: int, cuerpo: RecursoIn, db: Session = Depends(get_db)):
        return negocio_svc.recurso_json(negocio_svc.editar_recurso(db, recurso_id, cuerpo.nombre, cuerpo.activo))

    # ------------------------------------------------- asistente del dueño (solo lectura)
    class PreguntaIn(BaseModel):
        pregunta: str = Field(min_length=2, max_length=500)

    @app.get("/api/admin/consultas", dependencies=[Depends(exigir_admin)])
    def admin_consultas():
        return {"consultas": [{"nombre": n, "descripcion": d} for n, d in asistente_dueno.DESCRIPCIONES.items()], "asistente_disponible": app.state.llm is not None}

    @app.get("/api/admin/consultas/{nombre}", dependencies=[Depends(exigir_admin)])
    def admin_consulta(nombre: str, dias: Optional[int] = Query(default=None, ge=1, le=365), db: Session = Depends(get_db)):
        if nombre not in asistente_dueno.CONSULTAS:
            raise HTTPException(status_code=404, detail="Consulta desconocida.")
        return asistente_dueno.ejecutar(db, settings, nombre, dias)

    @app.post("/api/admin/asistente", dependencies=[Depends(exigir_admin)])
    def admin_asistente(payload: PreguntaIn, db: Session = Depends(get_db)):
        if app.state.llm is None:
            return {"respuesta": "El asistente no está disponible. Usa las consultas rápidas.", "tablas": [], "no_disponible": True}
        return asistente_dueno.responder(db, settings, app.state.llm, payload.pregunta)

    # ------------------------------------------------- promociones (dueño decide)
    def _promo_json(p: Promocion) -> dict:
        return {
            "id": p.id,
            "estado": p.estado,
            "fecha": p.fecha.isoformat(),
            "dia": promociones.DIAS[p.fecha.weekday()],
            "hora_inicio": p.hora_inicio.strftime("%H:%M"),
            "hora_fin": p.hora_fin.strftime("%H:%M"),
            "descuento_pct": p.descuento_pct,
            "ocupacion_esperada_pct": p.ocupacion_esperada_pct,
            "ocupacion_actual_pct": p.ocupacion_actual_pct,
            "datos_sinteticos": p.datos_sinteticos,
            "motivo": p.motivo,
            "origen": p.origen,
        }

    class AceptarPromoIn(BaseModel):
        descuento_pct: Optional[int] = Field(default=None, ge=1, le=100)

    @app.get("/api/admin/promociones", dependencies=[Depends(exigir_admin)])
    def admin_promociones(db: Session = Depends(get_db)):
        return {
            "descuento_max_pct": settings.promo_descuento_max_pct,
            "promociones": [_promo_json(p) for p in promociones.listar_vigentes(db, settings)],
        }

    @app.post("/api/admin/promociones/generar", dependencies=[Depends(exigir_admin)])
    def admin_generar_promociones(db: Session = Depends(get_db)):
        creadas, aviso = promociones.generar_sugerencias(db, settings, app.state.llm)
        return {"creadas": [_promo_json(p) for p in creadas], "aviso": aviso}

    @app.post("/api/admin/promociones/{promo_id}/aceptar", dependencies=[Depends(exigir_admin)])
    def admin_aceptar_promocion(promo_id: int, cuerpo: Optional[AceptarPromoIn] = None, db: Session = Depends(get_db)):
        pct = cuerpo.descuento_pct if cuerpo else None
        return _promo_json(promociones.aceptar_promocion(db, settings, promo_id, pct))

    @app.post("/api/admin/promociones/{promo_id}/rechazar", dependencies=[Depends(exigir_admin)])
    def admin_rechazar_promocion(promo_id: int, db: Session = Depends(get_db)):
        return _promo_json(promociones.rechazar_promocion(db, promo_id))

    @app.post("/api/admin/promociones/{promo_id}/desactivar", dependencies=[Depends(exigir_admin)])
    def admin_desactivar_promocion(promo_id: int, db: Session = Depends(get_db)):
        return _promo_json(promociones.desactivar_promocion(db, promo_id))

    @app.get("/api/admin/pronostico", dependencies=[Depends(exigir_admin)])
    def admin_pronostico(db: Session = Depends(get_db)):
        pron = promociones.pronostico_ocupacion(db, settings)
        dias = sorted(settings.dias_abiertos_set)
        horas = promociones._grilla(settings)
        return {
            "dias": [promociones.DIAS[d] for d in dias],
            "horas": [h.strftime("%H:%M") for h in horas],
            "valores": [[round(pron.ocupacion.get((d, h), 0) * 100) for d in dias] for h in horas],
            "n_citas": pron.n_citas,
            "semanas": pron.semanas,
            "pct_sinteticas": round(pron.pct_sinteticas * 100),
            "suficiente": pron.suficiente,
        }

    return app


def app_produccion() -> FastAPI:
    return crear_app()
