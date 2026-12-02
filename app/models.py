from datetime import date, datetime, time, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def ahora_utc() -> datetime:
    """UTC 'naive': todas las marcas de tiempo del sistema se guardan en UTC sin zona."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Negocio(Base):
    """Configuración editable por el dueño (una sola fila, id=1). Lo que el cliente ve y el horario de atención."""
    __tablename__ = "negocio"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(80))
    giro: Mapped[str] = mapped_column(String(24))
    titulo: Mapped[str] = mapped_column(String(80))
    descripcion: Mapped[str] = mapped_column(String(400))
    direccion: Mapped[str] = mapped_column(String(160), default="")
    telefono: Mapped[str] = mapped_column(String(40), default="")
    etiqueta_servicio: Mapped[str] = mapped_column(String(30))
    etiqueta_recurso: Mapped[str] = mapped_column(String(30))
    etiqueta_cliente: Mapped[str] = mapped_column(String(30))
    apertura: Mapped[str] = mapped_column(String(5))
    cierre: Mapped[str] = mapped_column(String(5))
    dias_abiertos: Mapped[str] = mapped_column(String(20))
    slot_min: Mapped[int] = mapped_column(Integer)
    min_anticipacion_min: Mapped[int] = mapped_column(Integer)
    actualizado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)


class Servicio(Base):
    __tablename__ = "servicios"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(80))
    duracion_min: Mapped[int] = mapped_column(Integer)
    precio_cts: Mapped[int] = mapped_column(Integer)  # dinero en centavos (enteros)
    anticipo_pct: Mapped[int] = mapped_column(Integer, default=40)
    activo: Mapped[bool] = mapped_column(Boolean, default=True)


class Recurso(Base):
    __tablename__ = "recursos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(80))
    activo: Mapped[bool] = mapped_column(Boolean, default=True)


class Cita(Base):
    __tablename__ = "citas"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    codigo: Mapped[str] = mapped_column(String(24), unique=True)  # identificador público no enumerable
    servicio_id: Mapped[int] = mapped_column(ForeignKey("servicios.id"))
    recurso_id: Mapped[int] = mapped_column(ForeignKey("recursos.id"))
    cliente_nombre: Mapped[str] = mapped_column(String(120))
    cliente_contacto: Mapped[str] = mapped_column(String(120))
    inicio: Mapped[datetime] = mapped_column(DateTime)  # hora local del negocio (naive)
    fin: Mapped[datetime] = mapped_column(DateTime)
    estado: Mapped[str] = mapped_column(String(24), index=True)
    precio_cts: Mapped[int] = mapped_column(Integer)
    anticipo_cts: Mapped[int] = mapped_column(Integer)
    pago_total: Mapped[bool] = mapped_column(Boolean, default=False)  # el cliente eligió pagar todo por CoDi
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)
    actualizado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)
    vence_en: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # UTC
    promo_id: Mapped[Optional[int]] = mapped_column(ForeignKey("promociones.id"), nullable=True)
    descuento_cts: Mapped[int] = mapped_column(Integer, default=0)
    sintetica: Mapped[bool] = mapped_column(Boolean, default=False)  # historial de ejemplo, no real


class Promocion(Base):
    """Descuento por franja. Nace como SUGERIDA; solo el dueño la pasa a ACTIVA."""

    __tablename__ = "promociones"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    estado: Mapped[str] = mapped_column(String(12), index=True)  # SUGERIDA | ACTIVA | RECHAZADA
    fecha: Mapped[date] = mapped_column(Date, index=True)
    hora_inicio: Mapped[time] = mapped_column(Time)
    hora_fin: Mapped[time] = mapped_column(Time)
    descuento_pct: Mapped[int] = mapped_column(Integer)
    servicio_id: Mapped[Optional[int]] = mapped_column(ForeignKey("servicios.id"), nullable=True)  # None = todos
    ocupacion_esperada_pct: Mapped[int] = mapped_column(Integer)
    ocupacion_actual_pct: Mapped[int] = mapped_column(Integer, default=0)
    datos_sinteticos: Mapped[bool] = mapped_column(Boolean, default=False)
    motivo: Mapped[str] = mapped_column(Text, default="")
    origen: Mapped[str] = mapped_column(String(16), default="reglas")  # reglas | reglas+llm
    creada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)
    decidida_en: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Ocupacion(Base):
    """Una fila por cada bloque de agenda que ocupa una cita. La restricción única
    (recurso, bloque) es lo que impide la doble reserva, sin depender de candados en memoria."""

    __tablename__ = "ocupaciones"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recurso_id: Mapped[int] = mapped_column(ForeignKey("recursos.id"))
    slot_inicio: Mapped[datetime] = mapped_column(DateTime)
    cita_id: Mapped[int] = mapped_column(ForeignKey("citas.id"), index=True)
    __table_args__ = (UniqueConstraint("recurso_id", "slot_inicio", name="uq_ocupacion_slot"),)


class Cobro(Base):
    __tablename__ = "cobros"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cita_id: Mapped[int] = mapped_column(ForeignKey("citas.id"), unique=True)  # un anticipo por cita
    canal: Mapped[str] = mapped_column(String(8))  # qr | push
    monto_cts: Mapped[int] = mapped_column(Integer)
    num_ref: Mapped[str] = mapped_column(String(7))
    qr_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)  # IDC (QR)
    transaction_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)  # push
    qr_string: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    estado: Mapped[str] = mapped_column(String(16), index=True)  # pendiente|pagado|expirado|monto_distinto
    expira_en: Mapped[datetime] = mapped_column(DateTime)
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)
    pagado_en: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Pago(Base):
    """Cada transacción recibida (un QR puede recibir varios pagos). transaction_id único = idempotencia."""

    __tablename__ = "pagos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[str] = mapped_column(String(64), unique=True)
    cobro_id: Mapped[int] = mapped_column(ForeignKey("cobros.id"), index=True)
    monto_cts: Mapped[int] = mapped_column(Integer)
    fecha_pago: Mapped[int] = mapped_column(Integer)  # Unix, segundos
    origen: Mapped[str] = mapped_column(String(12))  # webhook | consulta
    anomalia: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)


class WebhookEvento(Base):
    __tablename__ = "webhook_eventos"
    webhook_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    tipo: Mapped[str] = mapped_column(String(48))
    procesado: Mapped[bool] = mapped_column(Boolean, default=False)
    recibido_en: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)


class Evento(Base):
    __tablename__ = "eventos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=ahora_utc)
    cita_id: Mapped[Optional[int]] = mapped_column(ForeignKey("citas.id"), nullable=True, index=True)
    tipo: Mapped[str] = mapped_column(String(48))
    detalle: Mapped[str] = mapped_column(Text, default="")


Index("ix_cobros_estado_expira", Cobro.estado, Cobro.expira_en)
