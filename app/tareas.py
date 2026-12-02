"""Tareas de fondo: respaldo de conciliación por consulta y expiración de reservas sin pago."""
import asyncio
import logging

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.ia.llm import LLMBase
from app.pey import ClientePeyBase
from app.servicios import negocio, promociones
from app.servicios.pagos import expirar_vencidas, reconciliar_pendientes

logger = logging.getLogger(__name__)


def _ciclo_reconciliacion(factory: sessionmaker[Session], settings: Settings, pey: ClientePeyBase) -> None:
    with factory() as db:
        reconciliar_pendientes(db, settings, pey)


def _ciclo_expiracion(factory: sessionmaker[Session], settings: Settings, pey: ClientePeyBase) -> None:
    with factory() as db:
        expirar_vencidas(db, settings, pey)


def _ciclo_sugerencias(factory: sessionmaker[Session], settings: Settings, llm: LLMBase | None) -> None:
    with factory() as db:
        negocio.refrescar(db, settings)
        creadas, aviso = promociones.generar_sugerencias(db, settings, llm)
        if creadas:
            logger.info("Se generaron %s sugerencias de promoción", len(creadas))


async def _bucle(nombre: str, intervalo: int, fn, *args) -> None:
    while True:
        try:
            await asyncio.to_thread(fn, *args)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error en la tarea de fondo %s", nombre)
        await asyncio.sleep(intervalo)


def iniciar_tareas(
    factory: sessionmaker[Session], settings: Settings, pey: ClientePeyBase, llm: LLMBase | None = None
) -> list[asyncio.Task]:
    return [
        asyncio.create_task(_bucle("reconciliacion", settings.intervalo_reconciliacion_seg, _ciclo_reconciliacion, factory, settings, pey)),
        asyncio.create_task(_bucle("expiracion", settings.intervalo_expiracion_seg, _ciclo_expiracion, factory, settings, pey)),
        asyncio.create_task(_bucle("sugerencias", settings.intervalo_sugerencias_seg, _ciclo_sugerencias, factory, settings, llm)),
    ]
