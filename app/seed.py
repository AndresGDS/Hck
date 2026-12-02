from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Recurso, Servicio


def sembrar_demo(db: Session) -> None:
    """Catálogo de demostración con precios pequeños (las pruebas con dinero real cobran de verdad)."""
    if db.scalar(select(func.count()).select_from(Servicio)) == 0:
        db.add_all(
            [
                Servicio(nombre="Corte", duracion_min=30, precio_cts=2000, anticipo_pct=50),
                Servicio(nombre="Barba", duracion_min=30, precio_cts=1500, anticipo_pct=50),
                Servicio(nombre="Corte y barba", duracion_min=60, precio_cts=3000, anticipo_pct=40),
                Servicio(nombre="Color", duracion_min=90, precio_cts=6000, anticipo_pct=40),
            ]
        )
    if db.scalar(select(func.count()).select_from(Recurso)) == 0:
        db.add_all([Recurso(nombre="Silla 1"), Recurso(nombre="Silla 2")])
    db.commit()
