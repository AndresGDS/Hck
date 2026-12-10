"""Tareas de fondo: respaldo de conciliación por consulta y expiración de reservas sin pago."""
import asyncio
import logging

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.ia.llm import LLMBase
from app.pey import ClientePeyBase
from app.servicios import negocio, promociones, sms as sms_svc
from app.servicios.pagos import expirar_cobros_dueno, expirar_vencidas, reconciliar_pendientes
from app.servicios.sms import SMSBase
from app.telegram.bot import Bot
from app.whatsapp.bot import BotWhatsApp

logger = logging.getLogger(__name__)


def _ciclo_reconciliacion(factory: sessionmaker[Session], settings: Settings, pey: ClientePeyBase) -> None:
    with factory() as db:
        reconciliar_pendientes(db, settings, pey)


def _ciclo_expiracion(factory: sessionmaker[Session], settings: Settings, pey: ClientePeyBase) -> None:
    with factory() as db:
        expirar_vencidas(db, settings, pey)
        expirar_cobros_dueno(db, settings, pey)


def _ciclo_sugerencias(factory: sessionmaker[Session], settings: Settings, llm: LLMBase | None) -> None:
    with factory() as db:
        negocio.refrescar(db, settings)
        creadas, aviso = promociones.generar_sugerencias(db, settings, llm)
        if creadas:
            logger.info("Se generaron %s sugerencias de promoción", len(creadas))


def _ciclo_avisos(bot: Bot) -> None:
    bot.avisar()


def _ciclo_avisos_whatsapp(bot_wa: BotWhatsApp) -> None:
    bot_wa.avisar()


def _ciclo_sms(factory: sessionmaker[Session], settings: Settings, sms: SMSBase) -> None:
    sms_svc.despachar_eventos(factory, settings, sms)


def _ciclo_polling(bot: Bot) -> None:
    """Consulta de Telegram con espera larga. Solo se usa sin webhook (desarrollo o una sola instancia)."""
    for u in bot.tg.actualizaciones(bot.siguiente_offset(), 20):
        bot.manejar(u)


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
    factory: sessionmaker[Session],
    settings: Settings,
    pey: ClientePeyBase,
    llm: LLMBase | None = None,
    bot: Bot | None = None,
    bot_wa: BotWhatsApp | None = None,
    sms: SMSBase | None = None,
) -> list[asyncio.Task]:
    extra: list[asyncio.Task] = []
    if bot is not None:
        extra.append(asyncio.create_task(_bucle("avisos-telegram", settings.intervalo_avisos_seg, _ciclo_avisos, bot)))
        if not settings.telegram_webhook_url:
            extra.append(asyncio.create_task(_bucle("polling-telegram", 2, _ciclo_polling, bot)))
    if bot_wa is not None:
        extra.append(asyncio.create_task(_bucle("avisos-whatsapp", settings.intervalo_avisos_seg, _ciclo_avisos_whatsapp, bot_wa)))
    if sms is not None:
        extra.append(asyncio.create_task(_bucle("envios-sms", settings.intervalo_sms_seg, _ciclo_sms, factory, settings, sms)))
    return extra + [
        asyncio.create_task(_bucle("reconciliacion", settings.intervalo_reconciliacion_seg, _ciclo_reconciliacion, factory, settings, pey)),
        asyncio.create_task(_bucle("expiracion", settings.intervalo_expiracion_seg, _ciclo_expiracion, factory, settings, pey)),
        asyncio.create_task(_bucle("sugerencias", settings.intervalo_sugerencias_seg, _ciclo_sugerencias, factory, settings, llm)),
    ]
