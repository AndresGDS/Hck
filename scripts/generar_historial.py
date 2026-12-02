"""Genera historial SINTÉTICO de citas para poder demostrar pronósticos y sugerencias.

Las citas quedan marcadas con `sintetica=True` y el sistema lo declara en el panel y en el motivo de cada sugerencia.
Uso (PowerShell):   python -m scripts.generar_historial --semanas 10
"""
import argparse
import random
import secrets
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import Base, crear_engine, crear_session_factory
from app.models import Cita, Recurso, Servicio
from app.seed import sembrar_demo
from app.servicios.agenda import _hhmm, ahora_local, bloques, calcular_precio

NOMBRES = ["Ana", "Luis", "María", "Jorge", "Sofía", "Pedro", "Lucía", "Mario", "Elena", "Raúl", "Camila", "Diego"]


def _demanda(weekday: int, hora: time) -> float:
    """Curva de ocupación ficticia: viernes y sábado por la tarde llenos; martes y miércoles por la mañana flojos."""
    h = hora.hour + hora.minute / 60
    if weekday in (4, 5):
        return 0.85 if h >= 14 else 0.55
    if weekday in (1, 2) and h < 13:
        return 0.12
    if weekday in (0, 3):
        return 0.45
    return 0.35


def generar(db: Session, settings: Settings, semanas: int = 10, semilla: int = 7, forzar: bool = False) -> int:
    existentes = db.scalar(select(func.count()).select_from(Cita).where(Cita.sintetica.is_(True))) or 0
    if existentes and not forzar:
        return 0
    rnd = random.Random(semilla)
    servicios = list(db.scalars(select(Servicio).where(Servicio.activo.is_(True))))
    recursos = list(db.scalars(select(Recurso).where(Recurso.activo.is_(True))))
    pesos = [3 if s.duracion_min <= 30 else 1 for s in servicios]
    hoy = ahora_local(settings).date()
    creadas = 0
    for dias_atras in range(1, semanas * 7 + 1):
        dia = hoy - timedelta(days=dias_atras)
        if dia.weekday() not in settings.dias_abiertos_set:
            continue
        for r in recursos:
            ocupados: set[datetime] = set()
            cursor = datetime.combine(dia, _hhmm(settings.apertura))
            cierre = datetime.combine(dia, _hhmm(settings.cierre))
            while cursor < cierre:
                if cursor not in ocupados and rnd.random() < _demanda(dia.weekday(), cursor.time()):
                    serv = rnd.choices(servicios, weights=pesos)[0]
                    fin = cursor + timedelta(minutes=serv.duracion_min)
                    bl = bloques(cursor, serv.duracion_min, settings.slot_min)
                    if fin <= cierre and not any(b in ocupados for b in bl):
                        ocupados.update(bl)
                        precio, anticipo = calcular_precio(serv, cursor)
                        n = rnd.randint(1, 60)
                        db.add(
                            Cita(
                                codigo=secrets.token_urlsafe(8), servicio_id=serv.id, recurso_id=r.id,
                                cliente_nombre=f"{rnd.choice(NOMBRES)} (ejemplo)", cliente_contacto=f"cliente{n}@ejemplo.mx",
                                inicio=cursor, fin=fin, estado="NO_SHOW" if rnd.random() < 0.13 else "COMPLETADA",
                                precio_cts=precio, anticipo_cts=anticipo, sintetica=True,
                                creado_en=cursor - timedelta(days=rnd.randint(1, 6)),
                            )
                        )
                        creadas += 1
                cursor += timedelta(minutes=settings.slot_min)
    db.commit()
    return creadas


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--semanas", type=int, default=10)
    ap.add_argument("--forzar", action="store_true", help="Agregar aunque ya exista historial sintético")
    args = ap.parse_args()
    settings = get_settings()
    engine = crear_engine(settings.database_url)
    Base.metadata.create_all(engine)
    factory = crear_session_factory(engine)
    with factory() as db:
        sembrar_demo(db)
        n = generar(db, settings, semanas=args.semanas, forzar=args.forzar)
    print(f"Citas sintéticas creadas: {n}")


if __name__ == "__main__":
    main()
