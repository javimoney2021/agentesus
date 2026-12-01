"""Role-scoped forms and a durable, low-traffic weekly export worker."""
import asyncio
import logging
from datetime import datetime, time, timedelta, timezone

import discord
from discord import app_commands, ui

from core.config import GUILD_ID
from core.report_store import get_export_rows, locked_reports, purge_reports, save_report
from core.weekly_reports import (
    AREAS, BRT, EXPORT_CHANNEL, MANAGEMENT_ROLE, build_workbook,
    can_access, can_submit, export_period, latest_due, validate_payload, week_start,
)

logger = logging.getLogger(__name__)
DB_ERROR = '❌ Hubo un problema con la Base de Datos, Intenta Cargar tu Reporte Nuevamente!'
THUMBNAIL = ('https://pub-a09b3609b6b34dfab5c7aa7742cd1a8a.r2.dev/'
             'AgenteSUS/note.png')


class ExportSafetyError(RuntimeError):
    """Only fixed, non-sensitive diagnostics may be included in this error."""


def role_ids(interaction):
    return {role.id for role in getattr(interaction.user, 'roles', ())}


async def private_message(interaction, text):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def check_area(interaction, area):
    if not interaction.guild or interaction.guild_id != int(GUILD_ID or 0):
        await private_message(interaction, 'Este comando solo esta disponible en el servidor autorizado.')
        return False
    if not can_access(role_ids(interaction), area):
        await private_message(interaction, f'Unicamente el <@&{AREAS[area][1]}> tiene acceso a este botón.')
        return False
    return True


class ReportModal(ui.Modal):
    def __init__(self, owner_id, area):
        super().__init__(title=f'Reporte Semanal - {AREAS[area][0]}', timeout=300)
        self.owner_id = owner_id
        self.area = area
        self.processing = False
        for label, placeholder, _, maximum in AREAS[area][2]:
            self.add_item(ui.TextInput(label=label, placeholder=placeholder,
                                       min_length=1, max_length=maximum, required=True))

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner_id:
            return await private_message(interaction, 'Este formulario pertenece a otro miembro.')
        if not await check_area(interaction, self.area):
            return
        now = datetime.now(BRT)
        if not can_submit(role_ids(interaction), now):
            return await private_message(
                interaction, 'Los reportes semanales se reciben Sabados y Domingos, '
                f'Comunicate el <@&{MANAGEMENT_ROLE}> Para reportar el atraso...')
        if self.processing:
            return await private_message(interaction, 'Este reporte ya se esta procesando.')
        try:
            payload = validate_payload(self.area, [item.value for item in self.children])
        except ValueError as error:
            return await private_message(interaction, str(error))
        self.processing = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            saved = await save_report(interaction.guild_id, interaction.user, self.area,
                                      week_start(now), now, payload)
        except Exception as error:
            self.processing = False
            logger.warning('No se guardo reporte semanal: tipo=%s', type(error).__name__)
            return await interaction.edit_original_response(content=DB_ERROR)
        text = ('☑️ Tu Reporte Semanal Fue cargado exitosamente...!' if saved else
                'Ya cargaste un reporte de esta area para la semana actual. No se guardaron duplicados.')
        await interaction.edit_original_response(content=text)


class ReportPanel(ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=120)
        self.owner_id = owner_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await private_message(interaction, 'Este panel pertenece a otro miembro.')
            return False
        return True

    async def open_area(self, interaction, area):
        if await check_area(interaction, area):
            await interaction.response.send_modal(ReportModal(self.owner_id, area))

    @ui.button(label='Eventos', style=discord.ButtonStyle.primary)
    async def eventos(self, interaction, button):
        await self.open_area(interaction, 'eventos')

    @ui.button(label='Feedback', style=discord.ButtonStyle.success)
    async def feedback(self, interaction, button):
        await self.open_area(interaction, 'feedback')

    @ui.button(label='Reportes', style=discord.ButtonStyle.danger)
    async def reportes(self, interaction, button):
        await self.open_area(interaction, 'reportes')


class PurgeConfirmation(ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=120)
        self.owner_id = owner_id
        self.processing = False

    async def interaction_check(self, interaction):
        valid = (interaction.user.id == self.owner_id
                 and interaction.guild_id == int(GUILD_ID or 0)
                 and MANAGEMENT_ROLE in role_ids(interaction))
        if not valid:
            await private_message(interaction, 'Esta accion requiere al titular del panel y el rol de Gerencia.')
        return valid

    @ui.button(label='Eliminar reportes', style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.processing:
            return await private_message(interaction, 'La eliminacion ya esta en proceso.')
        self.processing = True
        await interaction.response.defer(ephemeral=True)
        try:
            await purge_reports(interaction.guild_id)
        except Exception as error:
            self.processing = False
            logger.warning('Purga de reportes fallida: tipo=%s', type(error).__name__)
            return await private_message(interaction, DB_ERROR)
        self.stop()
        await interaction.edit_original_response(content='Reportes almacenados eliminados. Los Excel ya enviados no se eliminan.', view=None)

    @ui.button(label='Cancelar', style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if self.processing:
            return await private_message(interaction, 'La eliminacion ya esta en proceso.')
        self.stop()
        await interaction.response.edit_message(content='Eliminacion cancelada.', view=None)


class WeeklyExportWorker:
    def __init__(self, bot):
        self.bot = bot
        self.task = None

    def start(self):
        self.task = asyncio.create_task(self.run(), name='weekly_staff_export')

    async def close(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def run(self):
        await self.bot.wait_until_ready()
        retry = 60
        while not self.bot.is_closed():
            await self.bot.wait_until_ready()
            try:
                next_due = await self.export_due()
            except Exception as error:
                # No payloads, credential-bearing URLs or HTTP response bodies.
                logger.warning('Exportacion semanal pendiente: tipo=%s; reintento en %ss',
                               type(error).__name__, retry)
                if isinstance(error, ExportSafetyError):
                    logger.warning('Exportacion semanal bloqueada: %s', error)
                await asyncio.sleep(retry)
                retry = min(retry * 2, 1800)
            else:
                retry = 60
                delay = (next_due - datetime.now(timezone.utc)).total_seconds()
                await asyncio.sleep(max(1, delay))

    async def export_due(self):
        guild_id = int(GUILD_ID)
        now = datetime.now(BRT)
        async with locked_reports(guild_id) as conn:
            await conn.execute('''
                INSERT INTO weekly_report_schedule (guild_id, next_due) VALUES ($1,$2)
                ON CONFLICT (guild_id) DO NOTHING
            ''', guild_id, latest_due(now))
            due = await conn.fetchval('SELECT next_due FROM weekly_report_schedule WHERE guild_id=$1', guild_id)
            if due > now:
                return due
            channel = self.bot.get_channel(EXPORT_CHANNEL)
            if channel is None:
                channel = await self.bot.fetch_channel(EXPORT_CHANNEL)
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild_id:
                raise ExportSafetyError('El canal de exportacion no es de texto o no pertenece al servidor configurado.')
            permissions = channel.permissions_for(channel.guild.me)
            if not (permissions.view_channel and permissions.send_messages
                    and permissions.attach_files and permissions.read_message_history):
                raise ExportSafetyError('Faltan permisos de ver canal, enviar mensajes, adjuntar archivos o leer historial.')
            marker = f'SUS-STAFF-{due.astimezone(BRT).date().isoformat()}'
            receipt = await conn.fetchrow('''
                SELECT * FROM weekly_report_deliveries WHERE guild_id=$1 AND due_at=$2
            ''', guild_id, due)
            message_id = receipt['message_id'] if receipt else None
            if receipt and not message_id:
                # Reconcile a send interrupted before saving its receipt, never blindly resend.
                seen = 0
                async for message in channel.history(
                    limit=100, oldest_first=True,
                    after=receipt['attempted_at'] - timedelta(seconds=10),
                ):
                    seen += 1
                    if message.author.id == self.bot.user.id and message.content.endswith(marker):
                        message_id = message.id
                        break
                if not message_id and seen == 100:
                    raise ExportSafetyError('Entrega incierta: se superaron 100 mensajes de historial. No se reenvia; requiere revision manual.')
            if not message_id:
                first_week, last_week = export_period(due.astimezone(BRT))
                cutoff = datetime.combine(week_start(due.astimezone(BRT)), time.min, BRT)
                rows = await get_export_rows(conn, guild_id, first_week, last_week, cutoff)
                workbook = await asyncio.to_thread(build_workbook, rows) if rows else None
                file = None
                try:
                    if workbook:
                        if workbook.getbuffer().nbytes > channel.guild.filesize_limit:
                            raise ExportSafetyError('El Excel supera el limite de archivos del servidor.')
                        file = discord.File(workbook, filename=f'Reportes_SUS_{due.astimezone(BRT):%Y-%m-%d}.xlsx')
                    await conn.execute('''
                        INSERT INTO weekly_report_deliveries (guild_id, due_at)
                        VALUES ($1,$2) ON CONFLICT (guild_id,due_at) DO NOTHING
                    ''', guild_id, due)
                    text = (f'Estimado <@&{MANAGEMENT_ROLE}> Se adjunta el Relatorio Semanal De Moderadores!'
                            if rows else f'Estimado <@&{MANAGEMENT_ROLE}> No hubo reportes para exportar en este periodo.')
                    kwargs = {'file': file} if file else {}
                    message = await channel.send(
                        f'{text}\nReferencia: {marker}',
                        allowed_mentions=discord.AllowedMentions(
                            everyone=False, users=False,
                            roles=[discord.Object(id=MANAGEMENT_ROLE)], replied_user=False),
                        **kwargs,
                    )
                    message_id = message.id
                finally:
                    if file:
                        file.close()
                    if workbook:
                        workbook.close()
            next_due = due + timedelta(days=7)
            async with conn.transaction():
                await conn.execute('''
                    UPDATE weekly_report_deliveries SET message_id=$3 WHERE guild_id=$1 AND due_at=$2
                ''', guild_id, due, message_id)
                await conn.execute('UPDATE weekly_report_schedule SET next_due=$2 WHERE guild_id=$1', guild_id, next_due)
            logger.info('Reporte semanal entregado: periodo=%s mensaje=%s', due.date(), message_id)
            return next_due


def setup(bot):
    @bot.tree.command(name='reporte_semanal_sus', description='Sube tu reporte de Staff Semanal.')
    @app_commands.guild_only()
    async def report_panel(interaction: discord.Interaction):
        if interaction.guild_id != int(GUILD_ID or 0):
            return await private_message(interaction, 'Servidor no autorizado.')
        if not any(can_access(role_ids(interaction), area) for area in AREAS):
            return await private_message(interaction, 'Este panel es exclusivo de los roles de Staff de Eventos, Feedback, Reportes o Gerencia.')
        embed = discord.Embed(
            title='Gerenciamiento de Reportes Semanales - SuperSus SA',
            description='Selecciona tu area correspondiente para cargar tu reporte semanal.\n\n👀 Verifica que todo esté correcto antes de enviarlo.',
            color=discord.Color.green(),
        )
        embed.set_thumbnail(url=THUMBNAIL)
        await interaction.response.send_message(embed=embed, view=ReportPanel(interaction.user.id), ephemeral=True)

    @bot.tree.command(name='purgar_tablas_reportes', description='Elimina los reportes semanales almacenados. Solo Gerencia.')
    @app_commands.guild_only()
    async def purge(interaction: discord.Interaction):
        if interaction.guild_id != int(GUILD_ID or 0) or MANAGEMENT_ROLE not in role_ids(interaction):
            return await private_message(interaction, f'Unicamente el <@&{MANAGEMENT_ROLE}> tiene acceso a este comando.')
        await interaction.response.send_message(
            '¿Eliminar permanentemente todos los reportes semanales del servidor? '
            'No afecta otras tablas ni elimina archivos Excel ya enviados.',
            view=PurgeConfirmation(interaction.user.id), ephemeral=True,
        )

    return WeeklyExportWorker(bot)
