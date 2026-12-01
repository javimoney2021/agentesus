import asyncio
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.config import DB_HEARTBEAT_HOURS, GUILD_ID, TOKEN, intents
from core.database import (
    cleanup_expired_data_deletion_cooldowns,
    heartbeat_db,
    init_db,
)
from modules import datos, posts, registro_eventos, reportes_semanales
from core.activity import DiscordErrorSummary, record, report

logger = logging.getLogger(__name__)
aiven_logger = logging.getLogger('AIVEN')


class MyBot(commands.Bot):
    def announce_operational(self):
        if self.is_ready() and self.db_ready and not self.operational_announced:
            self.operational_announced = True
            print("🤖 Bot Agente SUS Conectado y Funcionando....!")

    async def setup_hook(self):
        self.operational_announced = False
        self.db_ready = await init_db()
        self.next_db_check = 0
        self.db_retry_seconds = 60

        datos.setup(self)
        posts.setup(self)
        registro_eventos.setup(self)
        self.weekly_report_worker = reportes_semanales.setup(self)
        if GUILD_ID:
            self.weekly_report_worker.start()

        self.database_heartbeat_task.start()
        self.database_cleanup_task.start()
        self.activity_task.start()
        self.database_status_task.start()

        if not GUILD_ID:
            print("❌ Falta GUILD_ID en las variables de entorno. No sincronizo comandos.")
            return

        guild = discord.Object(id=int(GUILD_ID))
        self.tree.copy_global_to(guild=guild)

        synced = await self.tree.sync(guild=guild)
        print(f"✅ Comandos sincronizados en tu servidor (guild): {len(synced)}")

        if len(synced) == 0:
            cmds = [c.name for c in self.tree.get_commands()]
            print("🧾 Comandos cargados en el árbol:", cmds)
            print("👉 Si esta lista sale vacía, tus comandos no están registrándose antes del sync.")

    @tasks.loop(minutes=1)
    async def database_heartbeat_task(self):
        if time.monotonic() < self.next_db_check:
            return
        try:
            self.db_ready = await heartbeat_db()
        except Exception as error:
            self.db_ready = False
            logger.warning('Recuperacion DB: %s', type(error).__name__)
        if self.db_ready:
            self.db_retry_seconds = 60
            self.next_db_check = time.monotonic() + DB_HEARTBEAT_HOURS * 3600
            logger.info('PostgreSQL disponible; siguiente check en %sh', DB_HEARTBEAT_HOURS)
            self.announce_operational()
        else:
            self.next_db_check = time.monotonic() + self.db_retry_seconds
            self.db_retry_seconds = min(1800, self.db_retry_seconds * 2)

    @tasks.loop(hours=24)
    async def database_cleanup_task(self):
        if not self.db_ready:
            return
        try:
            await asyncio.wait_for(cleanup_expired_data_deletion_cooldowns(), 30)
            record('db.cleanup')
        except Exception as error:
            logger.warning('Limpieza DB: %s', type(error).__name__)

    @tasks.loop(minutes=15)
    async def activity_task(self):
        report()

    @tasks.loop(hours=12)
    async def database_status_task(self):
        aiven_logger.info('Salud_DB_READY=%s', self.db_ready)

    @database_cleanup_task.before_loop
    async def before_cleanup(self):
        await self.wait_until_ready()
        await asyncio.sleep(30)

    async def close(self):
        worker = getattr(self, 'weekly_report_worker', None)
        if worker:
            await worker.close()
        for task in (self.database_heartbeat_task, self.database_cleanup_task,
                     self.activity_task, self.database_status_task):
            task.cancel()
        await super().close()

    @database_heartbeat_task.before_loop
    async def before_database_heartbeat(self):
        await self.wait_until_ready()
        await asyncio.sleep(10)


bot = MyBot(
    command_prefix=commands.when_mentioned,
    help_command=None,
    intents=intents,
)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    record('discord.command_failed')
    if isinstance(error, app_commands.CommandInvokeError):
        error = error.original
    if isinstance(error, app_commands.CheckFailure):
        return

    logger.error('Comando fallido: %s', type(error).__name__, exc_info=error)
    message = (
        "❌ Ocurrió un error inesperado. Intenta de nuevo más tarde."
    )
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


@bot.event
async def on_ready():
    if bot.db_ready:
        bot.announce_operational()
    else:
        logger.warning('Discord conectado; esperando conexion con PostgreSQL para confirmar funcionamiento.')


@bot.event
async def on_resumed():
    record('gateway.resume')


@bot.event
async def on_disconnect():
    record('gateway.disconnect')


@bot.listen('on_interaction')
async def count_interaction(interaction):
    record('discord.interaction_received')


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    logging.getLogger('discord').addHandler(DiscordErrorSummary())
    bot.run(TOKEN, log_handler=None)
