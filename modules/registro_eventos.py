import asyncio
import logging
import re
from datetime import datetime
from io import BytesIO

import discord
from discord import app_commands
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from core import database
from core.activity import record
from core.config import (
    EVENT_ADMIN_ROLE_ID,
    EVENT_ALLOWED_CHANNEL_IDS,
    EVENT_CATALOG_MAX_ITEMS,
    EVENT_PANEL_ROLE_NAME,
    EVENT_PARTICIPANT_LIMITS,
    EVENT_PARTICIPANT_ROLE_ID,
    EVENT_PT_ROLE_ID,
    EVENT_REJECTION_ALERT_CHANNEL_ID,
    EVENT_VERIFICATION_CHANNEL_ID,
    EVENT_VERIFIED_ROLE_ID,
    TZ_BRASILIA,
    require_staff,
)


logger = logging.getLogger(__name__)
SPATIAL_ID_PATTERN = re.compile(r"^\d{7,10}$")
DISCORD_ID_PATTERN = re.compile(r"^\d{17,20}$")
USERS_PER_PAGE = 10
PARTICIPANTS_PER_EMBED = 15
PARTICIPANTS_PAGE_SIZE = 10
RATE_LIMIT_NOTICE = (
    "⏳ Discord limitó temporalmente la solicitud. "
    "Espera unos segundos e intenta de nuevo."
)
FINAL_EMBEDS_PER_MESSAGE = 5
ROLE_REMOVAL_CONCURRENCY = 5
EDIT_USERS_PER_PAGE = 20
BLACKLIST_MAX_ITEMS = 12
STAFF_PANEL_THUMBNAIL_URL = (
    "https://pub-a09b3609b6b34dfab5c7aa7742cd1a8a.r2.dev/"
    "AgenteSUS/Thumb%20Eventos.png"
)
ADMIN_PANEL_THUMBNAIL_URL = (
    "https://pub-a09b3609b6b34dfab5c7aa7742cd1a8a.r2.dev/"
    "Purple%20jack%20Harcode/Inge%20thumb.png"
)
PARTICIPANTS_THUMBNAIL_URL = (
    "https://pub-a09b3609b6b34dfab5c7aa7742cd1a8a.r2.dev/"
    "Purple%20jack%20Harcode/participantes.png"
)
FINAL_PARTICIPANTS_THUMBNAIL_URL = (
    "https://pub-a09b3609b6b34dfab5c7aa7742cd1a8a.r2.dev/"
    "Purple%20jack%20Harcode/FInal.png"
)
EXCEL_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def has_role_id(member: discord.Member, role_id: int) -> bool:
    return any(role.id == role_id for role in member.roles)


def is_event_team(member: discord.Member) -> bool:
    return any(role.name == EVENT_PANEL_ROLE_NAME for role in member.roles)


def require_event_team():
    async def predicate(interaction: discord.Interaction):
        if isinstance(interaction.user, discord.Member) and is_event_team(interaction.user):
            return True
        await send_ephemeral(
            interaction,
            f"Solo el rol **{EVENT_PANEL_ROLE_NAME}** puede usar este comando.",
        )
        return False

    return app_commands.check(predicate)


def normalize_event_name(value: str) -> str:
    return " ".join(value.split())


def limit_label(value: int) -> str:
    return "Sin limite" if value == 0 else str(value)


def safe_excel_text(value) -> str:
    text = "" if value is None else str(value)
    if text.startswith(EXCEL_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def build_event_export(event, participants, exported_by: discord.Member) -> discord.File:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Participantes"
    sheet.freeze_panes = "A6"

    sheet["A1"] = "Lista interna de participantes"
    sheet["A1"].font = Font(size=16, bold=True, color="FFFFFF")
    sheet["A1"].fill = PatternFill("solid", fgColor="D97706")
    sheet.merge_cells("A1:H1")
    sheet["A2"] = "Evento"
    sheet["B2"] = safe_excel_text(event["event_name"])
    sheet["A3"] = "Exportado por"
    sheet["B3"] = safe_excel_text(f"{exported_by} ({exported_by.id})")
    sheet["A4"] = "Fecha de exportacion"
    sheet["B4"] = datetime.now(TZ_BRASILIA).replace(tzinfo=None)
    sheet["B4"].number_format = "dd/mm/yyyy hh:mm"

    headers = (
        "Posicion",
        "Estado",
        "Usuario de Discord",
        "Discord ID",
        "Pais",
        "Nickname",
        "ID Espacial",
        "Fecha de inscripcion",
    )
    sheet.append(headers)
    for cell in sheet[5]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="374151")
        cell.alignment = Alignment(horizontal="center")

    for participant in participants:
        registered_at = participant["registered_at"]
        if registered_at is not None and registered_at.tzinfo is not None:
            registered_at = registered_at.astimezone(TZ_BRASILIA).replace(tzinfo=None)
        sheet.append((
            participant["position"],
            "Suplente" if participant["is_overflow"] else "Principal",
            safe_excel_text(participant["discord_tag"]),
            safe_excel_text(participant["user_id"]),
            safe_excel_text(participant["country"]),
            safe_excel_text(participant["nickname"]),
            safe_excel_text(participant["external_id"]),
            registered_at,
        ))
        sheet.cell(sheet.max_row, 8).number_format = "dd/mm/yyyy hh:mm"

    sheet.auto_filter.ref = f"A5:H{max(sheet.max_row, 5)}"
    widths = (11, 13, 24, 22, 18, 24, 18, 22)
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for row in sheet.iter_rows(min_row=5):
        for cell in row:
            cell.alignment = Alignment(vertical="top")

    workbook.properties.creator = "Agente SUS"
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    output.seek(0)

    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", event["event_name"]).strip("_")
    filename = f"participantes_{safe_name[:50] or 'evento'}_{event['id']}.xlsx"
    return discord.File(output, filename=filename)


async def send_ephemeral(interaction: discord.Interaction, content=None, **kwargs):
    kwargs["ephemeral"] = True
    if interaction.response.is_done():
        return await interaction.followup.send(content, **kwargs)
    return await interaction.response.send_message(content, **kwargs)


async def retry_discord_rate_limit(operation, *, action: str):
    """Leave protocol retries to discord.py; never replay a rejected callback."""
    record('discord.participants_operation')
    try:
        return await operation()
    except discord.HTTPException as error:
        record('discord.' + str(error.status))
        logger.warning('Discord operation=%s status=%s; no additional retry', action, error.status)
        raise


async def send_rate_limit_notice(interaction: discord.Interaction, *, edit: bool):
    """Completa la respuesta para no dejar la interacción muda tras un 429."""
    try:
        if edit:
            await interaction.edit_original_response(
                content=RATE_LIMIT_NOTICE,
                embed=None,
                view=None,
            )
        elif interaction.response.is_done():
            await interaction.followup.send(RATE_LIMIT_NOTICE, ephemeral=True)
        else:
            await interaction.response.send_message(RATE_LIMIT_NOTICE, ephemeral=True)
    except (discord.HTTPException, discord.InteractionError):
        logger.warning("No se pudo avisar del limite de Discord al usuario.")


def participants_embed(event, participants, page: int) -> discord.Embed:
    total_pages = max(1, -(-len(participants) // PARTICIPANTS_PAGE_SIZE))
    start = page * PARTICIPANTS_PAGE_SIZE
    chunk = participants[start:start + PARTICIPANTS_PAGE_SIZE]
    lines = [
        f"**{row['position']}.** <@{row['user_id']}> | "
        f"{row['nickname']} | ID: {row['external_id']} | Pais: {row['country']}"
        + (" ❎" if row["is_overflow"] else "")
        for row in chunk
    ]
    embed = discord.Embed(
        title=f"Participantes - {event['event_name']}",
        description="\n".join(lines),
        color=discord.Color.blue(),
    )
    embed.set_thumbnail(url=PARTICIPANTS_THUMBNAIL_URL)
    embed.set_footer(
        text=(
            f"Total de inscritos: {len(participants)} | "
            f"Página {page + 1}/{total_pages}"
        )
    )
    return embed


def opening_embed(description: str, confirmation: bool = False) -> discord.Embed:
    return discord.Embed(
        title=(
            "APERTURA DE EVENTO CONFIRMACIÓN"
            if confirmation
            else "APERTURA DE EVENTO"
        ),
        description=description,
        color=discord.Color.orange(),
    )


def registration_open_embed(event_name: str) -> discord.Embed:
    embed = discord.Embed(
        title=f"{event_name} - Registro Abierto",
        description=(
            "<:ygoldstar:1004555717610590258> El Evento comenzara dentro de poco...\n\n"
            "Presiona el botón **Registrarse** y aparta tu lugar."
        ),
        color=discord.Color.gold(),
    )
    embed.set_footer(text="Cada usuario puede registrarse una sola vez.")
    return embed


def registration_closed_embed(event_name: str) -> discord.Embed:
    embed = discord.Embed(
        title=f"{event_name} - Registro Cerrado",
        description="**Registro Cerrado, El evento esta por iniciar...!**",
        color=discord.Color.dark_gray(),
    )
    embed.set_footer(text="Cada usuario puede registrarse una sola vez.")
    return embed


def staff_panel_embed(active_event) -> discord.Embed:
    if active_event:
        status = "Abiertas" if active_event["status"] == "open" else "Cerradas"
        description = (
            f"Eventos Activos: **{active_event['event_name']}**\n"
            f"Inscripciones: **{status}**\n"
            f"Limite de participantes: **{limit_label(active_event['participant_limit'])}**"
        )
    else:
        description = "Eventos Activos: *No hay eventos activos*"

    embed = discord.Embed(
        title="Panel de Gerenciamiento de Eventos ES",
        description=description,
        color=discord.Color.blue(),
    )
    embed.set_thumbnail(url=STAFF_PANEL_THUMBNAIL_URL)
    embed.set_footer(text="Escoja una opción abajo...")
    return embed


def admin_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="Administración de Eventos",
        description="Selecciona una opción de gestión.",
        color=discord.Color.orange(),
    )
    embed.set_thumbnail(url=ADMIN_PANEL_THUMBNAIL_URL)
    return embed


def blacklist_panel_embed(rows) -> discord.Embed:
    visible_rows = rows[:BLACKLIST_MAX_ITEMS]
    if visible_rows:
        lines = []
        for position, row in enumerate(visible_rows, start=1):
            user_label = (
                f"<@{row['user_id']}>"
                if row["user_id"]
                else "*Usuario no vinculado*"
            )
            lines.append(
                f"**{position}.** {user_label} | "
                f"ID Espacial: **{row['external_id']}**"
            )
        description = "\n".join(lines)
    else:
        description = "*No hay usuarios añadidos a la blacklist.*"

    embed = discord.Embed(
        title="Blacklist de Eventos",
        description=description,
        color=discord.Color.red(),
    )
    embed.set_footer(text=f"Registros: {len(rows)}/{BLACKLIST_MAX_ITEMS}")
    return embed


class OwnerView(discord.ui.View):
    def __init__(self, owner_id: int, *, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await send_ephemeral(interaction, "Este panel pertenece a otro usuario.")
        return False


class AdminOwnerView(OwnerView):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if (
            isinstance(interaction.user, discord.Member)
            and has_role_id(interaction.user, EVENT_ADMIN_ROLE_ID)
        ):
            return True
        await send_ephemeral(interaction, "Ya no posees el rol autorizado para administrar eventos.")
        return False


class EventSelect(discord.ui.Select):
    def __init__(self, manager: "RegistroEventos", owner_id: int, events):
        self.manager = manager
        self.owner_id = owner_id
        options = [
            discord.SelectOption(label=row["name"][:100], value=str(row["id"]))
            for row in events
        ]
        super().__init__(
            placeholder="Selecciona un evento",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        event_id = int(self.values[0])
        event_name = next(
            option.label for option in self.options if option.value == self.values[0]
        )
        await interaction.response.edit_message(
            embed=opening_embed("Seleccione el limite de participantes"),
            view=LimitSelectionView(
                self.manager, self.owner_id, event_id, event_name
            ),
        )


class EventSelectionView(OwnerView):
    def __init__(self, manager: "RegistroEventos", owner_id: int, events):
        super().__init__(owner_id)
        self.add_item(EventSelect(manager, owner_id, events))


class LimitSelect(discord.ui.Select):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        event_id: int,
        event_name: str,
    ):
        self.manager = manager
        self.owner_id = owner_id
        self.event_id = event_id
        self.event_name = event_name
        options = [
            discord.SelectOption(label=limit_label(value), value=str(value))
            for value in EVENT_PARTICIPANT_LIMITS
        ]
        super().__init__(
            placeholder="Selecciona el limite",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        participant_limit = int(self.values[0])
        description = (
            f"Evento: **{self.event_name}**\n"
            f"Limite Participantes: **{limit_label(participant_limit)}**"
        )
        await interaction.response.edit_message(
            embed=opening_embed(description, confirmation=True),
            view=OpeningConfirmationView(
                self.manager,
                self.owner_id,
                self.event_id,
                self.event_name,
                participant_limit,
            ),
        )


class LimitSelectionView(OwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        event_id: int,
        event_name: str,
    ):
        super().__init__(owner_id)
        self.add_item(
            LimitSelect(manager, owner_id, event_id, event_name)
        )


class OpeningConfirmationView(OwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        event_id: int,
        event_name: str,
        participant_limit: int,
    ):
        super().__init__(owner_id)
        self.manager = manager
        self.event_id = event_id
        self.event_name = event_name
        self.participant_limit = participant_limit

    @discord.ui.button(label="Confirmar", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.confirm_opening(
            interaction,
            self.event_id,
            self.event_name,
            self.participant_limit,
        )

    @discord.ui.button(label="Empezar de nuevo", style=discord.ButtonStyle.primary)
    async def restart(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.restart_opening(interaction, self.owner_id)


class RegistrationView(discord.ui.View):
    def __init__(self, manager: "RegistroEventos", *, disabled: bool = False):
        super().__init__(timeout=None)
        self.manager = manager
        self.register.disabled = disabled
        if disabled:
            self.register.style = discord.ButtonStyle.secondary

    @discord.ui.button(
        label="Registrarse",
        style=discord.ButtonStyle.primary,
        custom_id="event_registration:register:v2",
    )
    async def register(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.begin_registration(interaction)


class ExistingProfileView(OwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        profile,
        overflow_warning: bool,
    ):
        super().__init__(owner_id)
        self.manager = manager
        self.profile = profile
        self.overflow_warning = overflow_warning

    @discord.ui.button(label="Continuar", style=discord.ButtonStyle.success)
    async def continue_registration(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.defer(ephemeral=True)
        await self.manager.complete_registration(
            interaction,
            self.profile,
            delete_source_on_success=True,
        )

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Inscripción cancelada.", embed=None, view=None)


class OverflowNewProfileView(OwnerView):
    def __init__(self, manager: "RegistroEventos", owner_id: int):
        super().__init__(owner_id)
        self.manager = manager

    @discord.ui.button(label="Continuar", style=discord.ButtonStyle.success)
    async def continue_registration(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.send_modal(RegistrationModal(self.manager))

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Inscripción cancelada.", view=None)


class RegistrationModal(discord.ui.Modal, title="Inscripción al Evento"):
    nickname = discord.ui.TextInput(
        label="Nickname",
        min_length=2,
        max_length=32,
        required=True,
    )
    spatial_id = discord.ui.TextInput(
        label="ID Espacial",
        placeholder="Entre 7 y 10 numeros",
        min_length=7,
        max_length=10,
        required=True,
    )
    country = discord.ui.TextInput(
        label="Pais",
        min_length=2,
        max_length=40,
        required=True,
    )

    def __init__(self, manager: "RegistroEventos"):
        super().__init__()
        self.manager = manager
        self.retain_profile = discord.ui.Checkbox(default=False)
        self.add_item(discord.ui.Label(
            text="Guardar perfil para próximos eventos",
            description=(
                "Si no lo seleccionas, el perfil se eliminará al finalizar el evento."
            ),
            component=self.retain_profile,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        spatial_id = self.spatial_id.value.strip()
        nickname = self.nickname.value.strip()
        country = self.country.value.strip()
        if not SPATIAL_ID_PATTERN.fullmatch(spatial_id):
            await send_ephemeral(
                interaction,
                "La ID Espacial debe contener solamente entre 7 y 10 numeros.",
            )
            return
        if len(nickname) < 2 or len(country) < 2:
            await send_ephemeral(
                interaction,
                "Nickname y Pais deben contener al menos 2 caracteres visibles.",
            )
            return

        profile = {
            "nickname": nickname,
            "external_id": spatial_id,
            "country": country,
            "retain_profile": self.retain_profile.value,
        }
        await self.manager.complete_registration(interaction, profile)


class StaffPanelView(discord.ui.View):
    def __init__(self, manager: "RegistroEventos"):
        super().__init__(timeout=None)
        self.manager = manager

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            interaction.guild
            and isinstance(interaction.user, discord.Member)
            and is_event_team(interaction.user)
        ):
            return True
        await send_ephemeral(
            interaction,
            f"Solo el rol **{EVENT_PANEL_ROLE_NAME}** puede usar este panel.",
        )
        return False

    @discord.ui.button(
        label="👨‍👦‍👦 Ver Participantes",
        style=discord.ButtonStyle.primary,
        custom_id="event_staff:participants:v2",
    )
    async def participants(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.show_participants(interaction)

    @discord.ui.button(
        label="🔒 Cerrar Inscripciones",
        style=discord.ButtonStyle.secondary,
        custom_id="event_staff:close:v2",
    )
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.close_registration(interaction)

    @discord.ui.button(
        label="📍 Finalizar Evento",
        style=discord.ButtonStyle.danger,
        custom_id="event_staff:finish:v2",
    )
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.request_finish_confirmation(interaction)

    @discord.ui.button(
        label="⚙️ ADM",
        style=discord.ButtonStyle.success,
        custom_id="event_staff:admin:v2",
    )
    async def admin(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.open_admin(interaction)


class FinishConfirmationView(OwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        event_id: int,
        event_name: str,
        panel_message: discord.Message,
    ):
        super().__init__(owner_id)
        self.manager = manager
        self.event_id = event_id
        self.event_name = event_name
        self.panel_message = panel_message

    @discord.ui.button(label="Finalizar y exportar", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.finish_event(
            interaction,
            self.event_id,
            self.panel_message,
        )

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="Finalización cancelada.", embed=None, view=None
        )


class AdminMenuView(AdminOwnerView):
    def __init__(self, manager: "RegistroEventos", owner_id: int):
        super().__init__(owner_id)
        self.manager = manager

    @discord.ui.button(label="Agregar Evento", style=discord.ButtonStyle.success)
    async def add_event(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddEventModal(self.manager))

    @discord.ui.button(label="Remover Evento", style=discord.ButtonStyle.danger)
    async def remove_event(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.open_remove_event(interaction, self.owner_id)

    @discord.ui.button(label="Registros DB", style=discord.ButtonStyle.primary)
    async def database_records(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.manager.open_database_records(interaction, self.owner_id)

    @discord.ui.button(label="Editar registro", style=discord.ButtonStyle.secondary)
    async def edit_record(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.open_edit_records(interaction, self.owner_id)

    @discord.ui.button(label="Eliminar Registro", style=discord.ButtonStyle.danger)
    async def delete_record(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.open_delete_records(interaction, self.owner_id)

    @discord.ui.button(label="Blacklist", style=discord.ButtonStyle.danger, row=1)
    async def blacklist(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.open_blacklist_panel(interaction, self.owner_id)


class AddEventModal(discord.ui.Modal, title="Agregar Evento"):
    event_name = discord.ui.TextInput(
        label="Nombre del Evento",
        min_length=2,
        max_length=80,
        required=True,
    )

    def __init__(self, manager: "RegistroEventos"):
        super().__init__()
        self.manager = manager

    async def on_submit(self, interaction: discord.Interaction):
        await self.manager.add_catalog_event(interaction, self.event_name.value)


class BlacklistManagementView(AdminOwnerView):
    def __init__(self, manager: "RegistroEventos", owner_id: int):
        super().__init__(owner_id)
        self.manager = manager

    @discord.ui.button(label="Añadir", style=discord.ButtonStyle.success)
    async def add_entry(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            EventBlacklistModal(self.manager, self.owner_id)
        )

    @discord.ui.button(label="Remover", style=discord.ButtonStyle.danger)
    async def remove_entry(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.open_blacklist_removal(interaction, self.owner_id)

    @discord.ui.button(label="Atrás", style=discord.ButtonStyle.secondary)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.return_to_admin_panel(interaction, self.owner_id)


class EventBlacklistModal(discord.ui.Modal, title="Añadir a Blacklist"):
    discord_id = discord.ui.TextInput(
        label="Discord ID",
        placeholder="ID numerica del usuario",
        min_length=17,
        max_length=20,
        required=True,
    )
    spatial_id = discord.ui.TextInput(
        label="ID Espacial",
        placeholder="Entre 7 y 10 numeros",
        min_length=7,
        max_length=10,
        required=True,
    )

    def __init__(self, manager: "RegistroEventos", owner_id: int):
        super().__init__()
        self.manager = manager
        self.owner_id = owner_id

    async def on_submit(self, interaction: discord.Interaction):
        await self.manager.add_blacklist_entry(
            interaction,
            self.owner_id,
            self.discord_id.value,
            self.spatial_id.value,
        )


class BlacklistRemoveSelect(discord.ui.Select):
    def __init__(self, manager: "RegistroEventos", owner_id: int, rows):
        self.manager = manager
        self.owner_id = owner_id
        options = []
        for row in rows[:BLACKLIST_MAX_ITEMS]:
            user_label = (
                f"Discord ID: {row['user_id']}"
                if row["user_id"]
                else "Usuario no vinculado"
            )
            options.append(
                discord.SelectOption(
                    label=user_label[:100],
                    description=f"ID Espacial: {row['external_id']}"[:100],
                    value=row["external_id"],
                )
            )
        super().__init__(
            placeholder="Selecciona un usuario para remover",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.manager.remove_blacklist_entry(
            interaction,
            self.owner_id,
            self.values[0],
        )


class BlacklistRemoveView(AdminOwnerView):
    def __init__(self, manager: "RegistroEventos", owner_id: int, rows):
        super().__init__(owner_id)
        self.manager = manager
        self.add_item(BlacklistRemoveSelect(manager, owner_id, rows))

    @discord.ui.button(label="Atrás", style=discord.ButtonStyle.secondary, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.open_blacklist_panel(interaction, self.owner_id)


class RemoveEventSelect(discord.ui.Select):
    def __init__(self, manager: "RegistroEventos", owner_id: int, events):
        self.manager = manager
        self.owner_id = owner_id
        options = [
            discord.SelectOption(label=row["name"][:100], value=str(row["id"]))
            for row in events
        ]
        super().__init__(
            placeholder="Selecciona el evento a remover",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        event_id = int(self.values[0])
        event_name = next(
            option.label for option in self.options if option.value == self.values[0]
        )
        embed = discord.Embed(
            title="Confirmar eliminación",
            description=f"¿Deseas remover **{event_name}** del catálogo?",
            color=discord.Color.red(),
        )
        await interaction.response.edit_message(
            embed=embed,
            view=RemoveEventConfirmationView(
                self.manager, self.owner_id, event_id, event_name
            ),
        )


class RemoveEventSelectionView(AdminOwnerView):
    def __init__(self, manager: "RegistroEventos", owner_id: int, events):
        super().__init__(owner_id)
        self.add_item(RemoveEventSelect(manager, owner_id, events))


class RemoveEventConfirmationView(AdminOwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        event_id: int,
        event_name: str,
    ):
        super().__init__(owner_id)
        self.manager = manager
        self.event_id = event_id
        self.event_name = event_name

    @discord.ui.button(label="Confirmar", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.remove_catalog_event(
            interaction, self.event_id, self.event_name
        )

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="Eliminación cancelada.", embed=None, view=None
        )


class EditEventUserModal(discord.ui.Modal):
    def __init__(self, manager: "RegistroEventos", profile):
        super().__init__(title="Editar Registro DB")
        self.manager = manager
        self.user_id = profile["user_id"]
        self.nickname = discord.ui.TextInput(
            label="Nickname",
            default=profile["nickname"],
            min_length=2,
            max_length=32,
            required=True,
        )
        self.spatial_id = discord.ui.TextInput(
            label="ID Espacial",
            default=profile["external_id"],
            min_length=7,
            max_length=10,
            required=True,
        )
        self.country = discord.ui.TextInput(
            label="Pais",
            default=profile["country"],
            min_length=2,
            max_length=40,
            required=True,
        )
        self.add_item(self.nickname)
        self.add_item(self.spatial_id)
        self.add_item(self.country)

    async def on_submit(self, interaction: discord.Interaction):
        await self.manager.edit_event_user_profile(
            interaction,
            self.user_id,
            self.nickname.value,
            self.spatial_id.value,
            self.country.value,
        )


class EditEventUserSelect(discord.ui.Select):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        page: int,
        options: list[discord.SelectOption],
    ):
        self.manager = manager
        self.owner_id = owner_id
        self.page = page
        super().__init__(
            placeholder="Selecciona el registro a editar",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        value = self.values[0]
        if value.startswith("page:"):
            await self.manager.show_edit_records_page(
                interaction,
                self.owner_id,
                int(value.split(":", 1)[1]),
            )
            return
        await self.manager.open_edit_record_modal(interaction, int(value))


class EditEventUserSelectionView(AdminOwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        page: int,
        options: list[discord.SelectOption],
    ):
        super().__init__(owner_id)
        self.add_item(EditEventUserSelect(manager, owner_id, page, options))


class DeleteEventUserSelect(discord.ui.Select):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        options: list[discord.SelectOption],
    ):
        self.manager = manager
        self.owner_id = owner_id
        super().__init__(
            placeholder="Selecciona el registro a eliminar",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        value = self.values[0]
        if value.startswith("page:"):
            await self.manager.show_delete_records_page(
                interaction,
                self.owner_id,
                int(value.split(":", 1)[1]),
            )
            return
        await self.manager.open_delete_record_confirmation(
            interaction,
            self.owner_id,
            int(value),
        )


class DeleteEventUserSelectionView(AdminOwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        options: list[discord.SelectOption],
    ):
        super().__init__(owner_id)
        self.add_item(DeleteEventUserSelect(manager, owner_id, options))


class DeleteEventUserConfirmationView(AdminOwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        user_id: int,
        display_name: str,
    ):
        super().__init__(owner_id)
        self.manager = manager
        self.user_id = user_id
        self.display_name = display_name

    @discord.ui.button(label="Confirmar", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.delete_event_user_record(
            interaction,
            self.user_id,
            self.display_name,
        )

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="Eliminación cancelada.", embed=None, view=None
        )


class EventUsersPaginator(AdminOwnerView):
    def __init__(
        self,
        manager: "RegistroEventos",
        owner_id: int,
        page: int,
        total: int,
    ):
        super().__init__(owner_id)
        self.manager = manager
        self.page = page
        self.total = total
        self.previous.disabled = page <= 0
        self.next.disabled = (page + 1) * USERS_PER_PAGE >= total

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.change_database_page(interaction, self.owner_id, self.page - 1)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.change_database_page(interaction, self.owner_id, self.page + 1)


class ParticipantsPaginator(OwnerView):
    def __init__(self, owner_id: int, event, participants, page: int = 0):
        super().__init__(owner_id)
        self.event = event
        self.participants = participants
        self.page = page
        self.total_pages = max(1, -(-len(participants) // PARTICIPANTS_PAGE_SIZE))
        self.navigation_lock = asyncio.Lock()
        self.previous.disabled = page <= 0
        self.next.disabled = page >= self.total_pages - 1

    async def change_page(self, interaction: discord.Interaction, page: int):
        if page < 0 or page >= self.total_pages:
            return

        if self.navigation_lock.locked():
            try:
                await interaction.response.defer()
            except discord.HTTPException:
                pass
            return

        async with self.navigation_lock:
            view = ParticipantsPaginator(
                self.owner_id,
                self.event,
                self.participants,
                page,
            )
            try:
                # Un solo request: edita el mensaje del componente sin defer previo.
                await retry_discord_rate_limit(
                    lambda: interaction.response.edit_message(
                        embed=participants_embed(self.event, self.participants, page),
                        view=view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    ),
                    action="cambiar página de participantes",
                )
            except discord.HTTPException as error:
                logger.warning(
                    "No se pudo cambiar la página de participantes (HTTP %s).",
                    error.status,
                )
                await send_rate_limit_notice(interaction, edit=False)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, self.page - 1)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, self.page + 1)


class RegistroEventos:
    def __init__(self, bot):
        self.bot = bot
        self.registration_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self.participant_panel_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self.finishing_guilds: set[int] = set()
        self.background_tasks: set[asyncio.Task] = set()

    def database_ready(self) -> bool:
        return database.is_ready()

    async def require_database(self, interaction: discord.Interaction) -> bool:
        if self.database_ready():
            return True
        await send_ephemeral(interaction, "La base de datos no esta disponible.")
        return False

    async def require_event_admin(self, interaction: discord.Interaction) -> bool:
        if (
            isinstance(interaction.user, discord.Member)
            and has_role_id(interaction.user, EVENT_ADMIN_ROLE_ID)
        ):
            return True
        await send_ephemeral(
            interaction,
            "No posees el rol autorizado para entrar en la administración de eventos.",
        )
        return False

    async def send_registration_rejection_alert(
        self,
        guild: discord.Guild,
        member: discord.Member,
        external_id: str | None,
        reason: str,
    ):
        spatial_id = external_id or "No registrada"
        if reason == "eventos_pt":
            restriction = "con el rol **Eventos PT**"
        else:
            restriction = "en lista negra"
        content = (
            f"El {member.mention} con ID Espacial **{spatial_id}** {restriction} "
            "intentó inscribirse a un evento. "
            "¡Su inscripción fue rechazada con éxito!"
        )
        try:
            channel = (
                self.bot.get_channel(EVENT_REJECTION_ALERT_CHANNEL_ID)
                or await self.bot.fetch_channel(EVENT_REJECTION_ALERT_CHANNEL_ID)
            )
            await channel.send(
                content,
                allowed_mentions=discord.AllowedMentions(
                    users=True,
                    roles=False,
                    everyone=False,
                ),
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
            logger.exception(
                "No se pudo enviar el aviso de inscripción rechazada para %s",
                member.id,
            )

    async def open_registration(self, interaction: discord.Interaction):
        if not interaction.guild or interaction.channel_id not in EVENT_ALLOWED_CHANNEL_IDS:
            channels = " ".join(f"<#{channel_id}>" for channel_id in EVENT_ALLOWED_CHANNEL_IDS)
            await send_ephemeral(
                interaction,
                f"Este comando solo puede usarse en: {channels}",
            )
            return
        if not await self.require_database(interaction):
            return

        active = await database.get_active_event(interaction.guild.id)
        if active:
            await send_ephemeral(
                interaction,
                f"Ya existe un evento activo: **{active['event_name']}**. "
                "Debes finalizarlo antes de abrir otro.",
            )
            return

        events = await database.list_event_catalog(interaction.guild.id)
        if not events:
            await send_ephemeral(
                interaction,
                "No hay eventos configurados. Agrega uno desde **Adm** en /panel_eventos.",
            )
            return

        await interaction.response.send_message(
            embed=opening_embed("Selecciona un Evento de la Lista"),
            view=EventSelectionView(self, interaction.user.id, events),
            ephemeral=True,
        )

    async def restart_opening(self, interaction: discord.Interaction, owner_id: int):
        if not interaction.guild or not await self.require_database(interaction):
            return
        events = await database.list_event_catalog(interaction.guild.id)
        if not events:
            await interaction.response.edit_message(
                content="Ya no hay eventos configurados.", embed=None, view=None
            )
            return
        await interaction.response.edit_message(
            embed=opening_embed("Selecciona un Evento de la Lista"),
            view=EventSelectionView(self, owner_id, events),
        )

    async def confirm_opening(
        self,
        interaction: discord.Interaction,
        event_id: int,
        event_name: str,
        participant_limit: int,
    ):
        if not interaction.guild or interaction.channel_id not in EVENT_ALLOWED_CHANNEL_IDS:
            await send_ephemeral(interaction, "El canal de apertura ya no es valido.")
            return
        if not await self.require_database(interaction):
            return
        if not isinstance(interaction.channel, discord.abc.Messageable):
            await send_ephemeral(interaction, "No se pudo identificar el canal del evento.")
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        status, event = await database.create_active_event(
            interaction.guild.id,
            event_id,
            participant_limit,
            interaction.channel_id,
            interaction.user.id,
        )
        if status == "active":
            await interaction.edit_original_response(
                content=f"Ya existe un evento activo: **{event['event_name']}**.",
                embed=None,
                view=None,
            )
            return
        if status != "created":
            await interaction.edit_original_response(
                content="El evento seleccionado ya no existe.", embed=None, view=None
            )
            return

        message = None
        try:
            message = await interaction.channel.send(
                embed=registration_open_embed(event_name),
                view=RegistrationView(self),
            )
            await database.set_event_message(event["id"], message.id)
        except Exception:
            logger.exception("No se pudo publicar o persistir el panel del evento")
            if message is not None:
                try:
                    await message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    logger.exception("No se pudo retirar el panel huérfano del evento")
            try:
                await database.delete_event(event["id"])
            except Exception:
                logger.exception("No se pudo revertir la apertura del evento %s", event["id"])
            await interaction.edit_original_response(
                content="No se pudo publicar el panel. La apertura fue revertida.",
                embed=None,
                view=None,
            )
            return

        await interaction.edit_original_response(
            content=f"Panel de registro de **{event_name}** publicado.",
            embed=None,
            view=None,
        )

    async def begin_registration(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await send_ephemeral(interaction, "Este registro solo funciona dentro del servidor.")
            return
        if not await self.require_database(interaction):
            return

        context = await database.get_registration_context(
            interaction.guild.id,
            interaction.user.id,
        )
        cooldown = context["cooldown"]
        if cooldown:
            available_at = int(cooldown["can_register_at"].timestamp())
            await send_ephemeral(
                interaction,
                "Solicitaste eliminar tus datos. Podrás registrar un nuevo perfil "
                f"<t:{available_at}:R>, el <t:{available_at}:F>.",
            )
            return

        profile = context["profile"]
        if has_role_id(interaction.user, EVENT_PT_ROLE_ID):
            await send_ephemeral(
                interaction,
                "Seu registro não pode ser realizado. Região incorreta.",
            )
            await self.send_registration_rejection_alert(
                interaction.guild,
                interaction.user,
                profile["external_id"] if profile else None,
                "eventos_pt",
            )
            return

        verified_role = interaction.guild.get_role(EVENT_VERIFIED_ROLE_ID)
        if verified_role is None or verified_role not in interaction.user.roles:
            await send_ephemeral(
                interaction,
                "Es necesario estar verificado en el servidor para participar en "
                f"Eventos de la Comunidad: <#{EVENT_VERIFICATION_CHANNEL_ID}>",
            )
            return

        event = context["event"]
        if not event or event["status"] != "open":
            await send_ephemeral(interaction, "Las inscripciones de este evento estan cerradas.")
            return
        if (
            interaction.channel_id != event["registration_channel_id"]
            or interaction.message is None
            or interaction.message.id != event["registration_message_id"]
        ):
            await send_ephemeral(
                interaction,
                "Este panel ya no corresponde al evento activo.",
            )
            return
        if context["registration"]:
            await send_ephemeral(interaction, "Ya estas registrado en este evento.")
            return

        blacklist_entry = context["blacklist"]
        if blacklist_entry:
            await send_ephemeral(interaction, "NO PUEDES PARTICIPAR EN ESTE EVENTO!")
            await self.send_registration_rejection_alert(
                interaction.guild,
                interaction.user,
                (
                    profile["external_id"]
                    if profile
                    else blacklist_entry["external_id"]
                ),
                "blacklist",
            )
            return

        count = context["participant_count"]
        overflow = event["participant_limit"] > 0 and count >= event["participant_limit"]

        if profile:
            description = (
                "Ya posees un registro con los siguientes datos:\n\n"
                f"**Nickname:** {profile['nickname']}\n"
                f"**ID Espacial:** {profile['external_id']}\n"
                f"**Pais:** {profile['country']}\n\n"
                "¿Deseas continuar con la inscripción?"
            )
            if overflow:
                description += "\n\n" + self.overflow_text()
            embed = discord.Embed(
                title="Confirmar Inscripción",
                description=description,
                color=discord.Color.orange(),
            )
            await interaction.response.send_message(
                embed=embed,
                view=ExistingProfileView(
                    self, interaction.user.id, profile, overflow
                ),
                ephemeral=True,
            )
            return

        if overflow:
            await interaction.response.send_message(
                self.overflow_text(),
                view=OverflowNewProfileView(self, interaction.user.id),
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(RegistrationModal(self))

    @staticmethod
    def overflow_text() -> str:
        return (
            "La lista principal de participantes esta llena. ¿Deseas registrarte de "
            "todas formas? Seras considerado en caso falte algun jugador de la lista inicial..."
        )

    async def complete_registration(
        self,
        interaction: discord.Interaction,
        profile,
        *,
        delete_source_on_success: bool = False,
    ):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await send_ephemeral(interaction, "No se pudo identificar al miembro.")
            return
        if not await self.require_database(interaction):
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        key = (interaction.guild.id, interaction.user.id)
        lock = self.registration_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                await self._complete_registration(
                    interaction,
                    profile,
                    delete_source_on_success=delete_source_on_success,
                )
        finally:
            if not lock.locked():
                self.registration_locks.pop(key, None)

    async def _complete_registration(
        self,
        interaction: discord.Interaction,
        profile,
        *,
        delete_source_on_success: bool,
    ):
        guild = interaction.guild
        member = interaction.user
        verified_role = guild.get_role(EVENT_VERIFIED_ROLE_ID)
        participant_role = guild.get_role(EVENT_PARTICIPANT_ROLE_ID)

        if has_role_id(member, EVENT_PT_ROLE_ID):
            await interaction.followup.send(
                "Seu registro não pode ser realizado. Região incorreta.",
                ephemeral=True,
            )
            await self.send_registration_rejection_alert(
                guild,
                member,
                profile["external_id"] if profile else None,
                "eventos_pt",
            )
            return

        if verified_role is None or verified_role not in member.roles:
            await interaction.followup.send(
                "Ya no posees el rol de verificación requerido.", ephemeral=True
            )
            return
        if participant_role is None:
            await interaction.followup.send(
                "El rol de participante no esta disponible. La inscripción no fue guardada.",
                ephemeral=True,
            )
            return

        event = await database.get_active_event(guild.id)
        if not event or event["status"] != "open":
            await interaction.followup.send(
                "Las inscripciones de este evento estan cerradas.", ephemeral=True
            )
            return

        effective_external_id = profile["external_id"]
        nickname = profile["nickname"]
        external_id = profile["external_id"]
        country = profile["country"]

        had_role = participant_role in member.roles
        if not had_role:
            try:
                await member.add_roles(
                    participant_role,
                    reason=f"Inscripción al evento: {event['event_name']}",
                )
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("No se pudo asignar el rol de evento a %s", member.id)
                await interaction.followup.send(
                    "No se pudo otorgar el rol de participante. La inscripción no fue guardada.",
                    ephemeral=True,
                )
                return

        try:
            status, result = await database.register_event_participant(
                guild.id,
                member.id,
                str(member),
                nickname,
                external_id,
                country,
                profile.get("retain_profile", True),
            )
        except Exception:
            logger.exception("Fallo al guardar una inscripción de evento")
            if not had_role:
                await self.remove_role_safely(member, participant_role)
            await interaction.followup.send(
                "No se pudo guardar la inscripción. El cambio de rol fue revertido.",
                ephemeral=True,
            )
            return

        if status == "registered":
            success_message = await interaction.followup.send(
                f"Inscripción al Evento **{result['event']['event_name']}** Exitosa, "
                "Asegúrate de llegar Puntual. 🎉",
                ephemeral=True,
                wait=True,
            )
            if delete_source_on_success:
                try:
                    await interaction.delete_original_response()
                except (discord.NotFound, discord.HTTPException):
                    pass
            self.schedule_message_deletion(success_message, 10)
            return

        if status == "duplicate":
            await interaction.followup.send("Ya estas registrado en este evento.", ephemeral=True)
            return

        if status == "cooldown":
            if not had_role:
                await self.remove_role_safely(member, participant_role)
            available_at = int(result["can_register_at"].timestamp())
            await interaction.followup.send(
                "Tu periodo de enfriamiento por eliminación de datos sigue activo. "
                f"Podrás registrar un perfil <t:{available_at}:R>.",
                ephemeral=True,
            )
            return

        if not had_role:
            await self.remove_role_safely(member, participant_role)
        if status == "blacklisted":
            await self.send_registration_rejection_alert(
                guild,
                member,
                effective_external_id,
                "blacklist",
            )
            if delete_source_on_success:
                try:
                    await interaction.delete_original_response()
                except (discord.NotFound, discord.HTTPException):
                    pass
        messages = {
            "blacklisted": "NO PUEDES PARTICIPAR EN ESTE EVENTO!",
            "external_id_duplicate": "Esa ID Espacial ya pertenece a otro usuario.",
            "closed": "Las inscripciones de este evento estan cerradas.",
            "no_event": "El evento ya no esta activo.",
        }
        await interaction.followup.send(
            messages.get(status, "No se pudo completar la inscripción."), ephemeral=True
        )

    def schedule_message_deletion(self, message, delay: float):
        task = asyncio.create_task(self.delete_message_later(message, delay))
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    @staticmethod
    async def delete_message_later(message, delay: float):
        await asyncio.sleep(delay)
        try:
            await message.delete()
        except (discord.NotFound, discord.HTTPException):
            pass

    @staticmethod
    async def remove_role_safely(member: discord.Member, role: discord.Role) -> bool:
        try:
            await member.remove_roles(role, reason="Reversión de inscripción de evento")
            return True
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("No se pudo retirar el rol de evento a %s", member.id)
            return False

    async def show_staff_panel(self, interaction: discord.Interaction):
        if not interaction.guild or not await self.require_database(interaction):
            return
        active = await database.get_active_event(interaction.guild.id)
        await interaction.response.send_message(
            embed=staff_panel_embed(active),
            view=StaffPanelView(self),
            ephemeral=True,
        )

    async def show_participants(self, interaction: discord.Interaction):
        if not interaction.guild or not await self.require_database(interaction):
            return

        key = (interaction.guild.id, interaction.user.id)
        lock = self.participant_panel_locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            await send_ephemeral(
                interaction,
                "La lista de participantes ya se está preparando. Espera un momento.",
            )
            return

        await lock.acquire()
        try:
            await retry_discord_rate_limit(
                lambda: interaction.response.defer(ephemeral=True, thinking=True),
                action="preparar lista de participantes",
            )
            event = await database.get_active_event(interaction.guild.id)
            if not event:
                await retry_discord_rate_limit(
                    lambda: interaction.edit_original_response(
                        content="No hay eventos activos.",
                        embed=None,
                        view=None,
                    ),
                    action="informar que no hay eventos activos",
                )
                return

            participants = await database.get_event_participants(event["id"])
            if not participants:
                await retry_discord_rate_limit(
                    lambda: interaction.edit_original_response(
                        content="Este evento aun no tiene participantes.",
                        embed=None,
                        view=None,
                    ),
                    action="informar que no hay participantes",
                )
                return

            await retry_discord_rate_limit(
                lambda: interaction.edit_original_response(
                    embed=participants_embed(event, participants, 0),
                    view=ParticipantsPaginator(interaction.user.id, event, participants),
                    allowed_mentions=discord.AllowedMentions.none(),
                ),
                action="mostrar participantes",
            )
        except discord.HTTPException as error:
            logger.warning(
                "No se pudo responder con participantes (HTTP %s).",
                error.status,
            )
            retry_after = getattr(error, "retry_after", None)
            if retry_after:
                try:
                    await asyncio.sleep(min(float(retry_after), 3.0))
                except (TypeError, ValueError):
                    pass
            await send_rate_limit_notice(
                interaction,
                edit=interaction.response.is_done(),
            )
        except Exception:
            logger.exception("No se pudo preparar la lista de participantes.")
            try:
                await interaction.edit_original_response(
                    content="No se pudo consultar la lista de participantes. Intenta de nuevo.",
                    embed=None,
                    view=None,
                )
            except discord.HTTPException:
                pass
        finally:
            lock.release()
            self.participant_panel_locks.pop(key, None)

    async def close_registration(self, interaction: discord.Interaction):
        if not interaction.guild or not await self.require_database(interaction):
            return
        event = await database.get_active_event(interaction.guild.id)
        if not event:
            await send_ephemeral(interaction, "No hay eventos activos.")
            return
        if event["status"] == "closed":
            await send_ephemeral(interaction, "Las inscripciones ya estan cerradas.")
            return

        await interaction.response.defer(ephemeral=True)
        closed_event = await database.close_active_event(interaction.guild.id)
        panel_updated = await self.update_registration_message(closed_event, closed=True)
        try:
            await interaction.message.edit(
                embed=staff_panel_embed(closed_event), view=StaffPanelView(self)
            )
        except (discord.NotFound, discord.HTTPException):
            pass

        suffix = "" if panel_updated else " No se pudo actualizar el mensaje público."
        await interaction.followup.send(
            f"Inscripciones de **{closed_event['event_name']}** cerradas.{suffix}",
            ephemeral=True,
        )

    async def update_registration_message(self, event, *, closed: bool) -> bool:
        channel_id = event["registration_channel_id"]
        message_id = event["registration_message_id"]
        if channel_id not in EVENT_ALLOWED_CHANNEL_IDS or not message_id:
            return False
        try:
            channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
            message = await channel.fetch_message(message_id)
            await message.edit(
                embed=(
                    registration_closed_embed(event["event_name"])
                    if closed
                    else registration_open_embed(event["event_name"])
                ),
                view=RegistrationView(self, disabled=closed),
            )
            return True
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
            logger.exception("No se pudo actualizar el panel público del evento %s", event["id"])
            return False

    async def request_finish_confirmation(self, interaction: discord.Interaction):
        if not interaction.guild or not await self.require_database(interaction):
            return
        event = await database.get_active_event(interaction.guild.id)
        if not event:
            await send_ephemeral(interaction, "No hay eventos activos.")
            return
        if event["status"] != "closed":
            await send_ephemeral(interaction, "Primero debes cerrar las inscripciones antes de finalizar el evento.")
            return
        if interaction.message is None:
            await send_ephemeral(interaction, "No se pudo identificar el panel de eventos.")
            return

        embed = discord.Embed(
            title="Confirmar Finalización",
            description=(
                f"¿Deseas finalizar **{event['event_name']}**?\n\n"
                "Recibirás un Excel privado, se publicará "
                "la lista final de menciones y se retirarán los cargos después de 5 segundos."
            ),
            color=discord.Color.red(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=FinishConfirmationView(
                self,
                interaction.user.id,
                event["id"],
                event["event_name"],
                interaction.message,
            ),
            ephemeral=True,
        )

    async def finish_event(
        self,
        interaction: discord.Interaction,
        expected_event_id: int,
        panel_message: discord.Message,
    ):
        if (
            not interaction.guild
            or not isinstance(interaction.user, discord.Member)
            or not is_event_team(interaction.user)
        ):
            await send_ephemeral(
                interaction,
                f"Solo el rol **{EVENT_PANEL_ROLE_NAME}** puede finalizar eventos.",
            )
            return
        if not await self.require_database(interaction):
            return

        event = await database.get_active_event(interaction.guild.id)
        if not event or event["id"] != expected_event_id:
            await interaction.response.edit_message(
                content="Este evento ya no está activo.", embed=None, view=None
            )
            return
        if event["status"] != "closed":
            await send_ephemeral(interaction, "Primero debes cerrar las inscripciones antes de finalizar el evento.")
            return
        if interaction.guild.id in self.finishing_guilds:
            await send_ephemeral(interaction, "Este evento ya se esta finalizando.")
            return

        self.finishing_guilds.add(interaction.guild.id)
        try:
            await self._finish_event(interaction, event, panel_message)
        finally:
            self.finishing_guilds.discard(interaction.guild.id)

    async def _finish_event(
        self,
        interaction: discord.Interaction,
        event,
        panel_message: discord.Message,
    ):
        await interaction.response.defer(ephemeral=True)

        if event["status"] == "open":
            event = await database.close_active_event(interaction.guild.id)
            if event is None:
                event = await database.get_active_event(interaction.guild.id)
        if not event:
            await interaction.edit_original_response(
                content="El evento ya no está activo.", embed=None, view=None
            )
            return

        await self.update_registration_message(event, closed=True)
        participants = await database.get_event_participants(event["id"])

        try:
            export_file = await asyncio.to_thread(
                build_event_export,
                event,
                participants,
                interaction.user,
            )
            await interaction.edit_original_response(
                content=(
                    "Exportación interna generada. El archivo es visible únicamente para ti; "
                    "descárgalo y trátalo como información confidencial del staff."
                ),
                embed=None,
                view=None,
                attachments=[export_file],
            )
        except Exception:
            logger.exception("No se pudo generar o entregar la exportación del evento %s", event["id"])
            await interaction.edit_original_response(
                content=(
                    "No se pudo generar o entregar el Excel privado. El evento quedó cerrado, "
                    "pero no se publicaron resultados ni se limpiaron las inscripciones; puedes reintentar."
                ),
                embed=None,
                view=None,
                attachments=[],
            )
            return

        try:
            if participants:
                embeds = []
                for start in range(0, len(participants), PARTICIPANTS_PER_EMBED):
                    chunk = participants[start:start + PARTICIPANTS_PER_EMBED]
                    lines = [
                        f"**{row['position']}.** <@{row['user_id']}>"
                        for row in chunk
                    ]
                    embed = discord.Embed(
                        title=f"Registro Final - {event['event_name']}",
                        description="\n".join(lines),
                        color=discord.Color.gold(),
                    )
                    embed.set_thumbnail(url=FINAL_PARTICIPANTS_THUMBNAIL_URL)
                    embed.set_footer(text=f"Total de participantes: {len(participants)}")
                    embeds.append(embed)

                for start in range(0, len(embeds), FINAL_EMBEDS_PER_MESSAGE):
                    await interaction.channel.send(
                        embeds=embeds[start:start + FINAL_EMBEDS_PER_MESSAGE]
                    )
            else:
                await interaction.channel.send(
                    f"**{event['event_name']}** finalizó sin participantes registrados."
                )
        except (discord.Forbidden, discord.HTTPException, AttributeError):
            logger.exception("No se pudo publicar la lista final del evento %s", event["id"])
            await interaction.edit_original_response(
                content=(
                    "No se pudo publicar la lista final. El evento quedó cerrado, pero no "
                    "se retiraron cargos ni se limpiaron inscripciones."
                ),
                embed=None,
                view=None,
            )
            return

        await asyncio.sleep(5)
        role = interaction.guild.get_role(EVENT_PARTICIPANT_ROLE_ID)
        if role is None:
            role_failures = len(participants)
        elif participants:
            semaphore = asyncio.Semaphore(ROLE_REMOVAL_CONCURRENCY)

            async def remove_participant_role(user_id: int) -> bool:
                member = interaction.guild.get_member(user_id)
                async with semaphore:
                    if member is None:
                        try:
                            member = await interaction.guild.fetch_member(user_id)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            return False
                    if role not in member.roles:
                        return True
                    return await self.remove_role_safely(member, role)

            results = await asyncio.gather(
                *(remove_participant_role(row["user_id"]) for row in participants)
            )
            role_failures = sum(1 for removed in results if not removed)
        else:
            role_failures = 0

        try:
            await database.delete_event(event["id"])
        except Exception:
            logger.exception("No se pudo limpiar el evento finalizado %s", event["id"])
            await interaction.edit_original_response(
                content=(
                    "Los cargos fueron procesados, pero no se pudo limpiar el evento en la DB. "
                    "Puedes intentar **Finalizar Evento** nuevamente."
                ),
                embed=None,
                view=None,
            )
            return

        for key, lock in list(self.registration_locks.items()):
            if key[0] == interaction.guild.id and not lock.locked():
                self.registration_locks.pop(key, None)
        try:
            await panel_message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

        summary = (
            f"Evento **{event['event_name']}** finalizado y lista activa limpiada. "
            "El Excel interno permanece adjunto únicamente en esta respuesta efímera."
        )
        if role_failures:
            summary += f" No se pudo retirar el rol a {role_failures} participante(s)."
        await interaction.edit_original_response(content=summary, embed=None, view=None)

    async def open_admin(self, interaction: discord.Interaction):
        if not await self.require_event_admin(interaction):
            return
        await interaction.response.send_message(
            embed=admin_panel_embed(),
            view=AdminMenuView(self, interaction.user.id),
            ephemeral=True,
        )

    async def return_to_admin_panel(
        self,
        interaction: discord.Interaction,
        owner_id: int,
    ):
        await interaction.response.edit_message(
            embed=admin_panel_embed(),
            view=AdminMenuView(self, owner_id),
        )

    async def open_blacklist_panel(
        self,
        interaction: discord.Interaction,
        owner_id: int,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return
        rows = await database.get_event_blacklist(interaction.guild.id)
        await interaction.response.edit_message(
            embed=blacklist_panel_embed(rows),
            view=BlacklistManagementView(self, owner_id),
        )

    async def open_blacklist_removal(
        self,
        interaction: discord.Interaction,
        owner_id: int,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return
        rows = await database.get_event_blacklist(interaction.guild.id)
        if not rows:
            await send_ephemeral(interaction, "No hay usuarios en la blacklist.")
            return

        embed = discord.Embed(
            title="Remover de Blacklist",
            description="Selecciona el usuario que deseas remover.",
            color=discord.Color.red(),
        )
        await interaction.response.edit_message(
            embed=embed,
            view=BlacklistRemoveView(self, owner_id, rows),
        )

    async def add_catalog_event(self, interaction: discord.Interaction, raw_name: str):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return
        name = normalize_event_name(raw_name)
        if len(name) < 2:
            await send_ephemeral(interaction, "El nombre del evento es demasiado corto.")
            return
        status, row = await database.add_event_catalog(
            interaction.guild.id,
            name,
            name.casefold(),
            interaction.user.id,
            EVENT_CATALOG_MAX_ITEMS,
        )
        messages = {
            "created": f"Evento **{name}** agregado al catálogo.",
            "duplicate": "Ya existe un evento con ese nombre.",
            "full": f"El catálogo alcanzó su limite de {EVENT_CATALOG_MAX_ITEMS} eventos.",
        }
        await send_ephemeral(interaction, messages.get(status, "No se pudo agregar el evento."))

    async def add_blacklist_entry(
        self,
        interaction: discord.Interaction,
        owner_id: int,
        raw_discord_id: str,
        raw_spatial_id: str,
    ):
        if (
            not interaction.guild
            or interaction.user.id != owner_id
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return

        discord_id = raw_discord_id.strip()
        spatial_id = raw_spatial_id.strip()
        if not DISCORD_ID_PATTERN.fullmatch(discord_id):
            await send_ephemeral(
                interaction,
                "El Discord ID debe contener entre 17 y 20 numeros.",
            )
            return
        if not SPATIAL_ID_PATTERN.fullmatch(spatial_id):
            await send_ephemeral(
                interaction,
                "La ID Espacial debe contener entre 7 y 10 numeros.",
            )
            return

        user_id = int(discord_id)
        member = interaction.guild.get_member(user_id)
        if member is None:
            try:
                member = await interaction.guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        if member is None:
            await send_ephemeral(
                interaction,
                "No se encontró un miembro del servidor con ese Discord ID.",
            )
            return

        status, row = await database.add_event_blacklist(
            interaction.guild.id,
            member.id,
            spatial_id,
            interaction.user.id,
            BLACKLIST_MAX_ITEMS,
        )
        if status == "full":
            await send_ephemeral(interaction, "BLACKLIST LLENO Lim 12")
            return
        if status == "duplicate":
            await send_ephemeral(
                interaction,
                "Ese Discord ID o ID Espacial ya está en la blacklist.",
            )
            return

        rows = await database.get_event_blacklist(interaction.guild.id)
        await interaction.response.edit_message(
            embed=blacklist_panel_embed(rows),
            view=BlacklistManagementView(self, owner_id),
        )

    async def remove_blacklist_entry(
        self,
        interaction: discord.Interaction,
        owner_id: int,
        external_id: str,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return

        removed = await database.remove_event_blacklist(
            interaction.guild.id,
            external_id,
        )
        rows = await database.get_event_blacklist(interaction.guild.id)
        embed = blacklist_panel_embed(rows)
        if removed is None:
            embed.description = (
                "La entrada seleccionada ya no existía.\n\n"
                f"{embed.description}"
            )
        await interaction.response.edit_message(
            embed=embed,
            view=BlacklistManagementView(self, owner_id),
        )

    async def open_edit_records(self, interaction: discord.Interaction, owner_id: int):
        await self.show_edit_records_page(interaction, owner_id, 0)

    async def show_edit_records_page(
        self,
        interaction: discord.Interaction,
        owner_id: int,
        page: int,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return

        total = await database.get_event_user_count(interaction.guild.id)
        if total == 0:
            await interaction.response.edit_message(
                content="No hay registros para editar.", embed=None, view=None
            )
            return

        max_page = max(0, (total - 1) // EDIT_USERS_PER_PAGE)
        page = min(max(page, 0), max_page)
        rows = await database.get_event_users_page(
            interaction.guild.id,
            EDIT_USERS_PER_PAGE,
            page * EDIT_USERS_PER_PAGE,
        )
        options = []
        for row in rows:
            member = interaction.guild.get_member(row["user_id"])
            if member is not None:
                discord_nick = member.nick or member.name
            else:
                discord_nick = row["discord_tag"]
            options.append(
                discord.SelectOption(
                    label=str(discord_nick)[:100],
                    value=str(row["user_id"]),
                    description=(
                        f"{row['nickname']} | ID {row['external_id']}"
                    )[:100],
                )
            )

        if page > 0:
            options.append(
                discord.SelectOption(
                    label="Volver a los 20 registros anteriores",
                    value=f"page:{page - 1}",
                )
            )
        if (page + 1) * EDIT_USERS_PER_PAGE < total:
            options.append(
                discord.SelectOption(
                    label="Ver los siguientes 20 registros",
                    value=f"page:{page + 1}",
                )
            )

        embed = discord.Embed(
            title="Editar registro",
            description=(
                "Selecciona un usuario por su nickname de Discord.\n"
                f"Página **{page + 1}/{max_page + 1}**"
            ),
            color=discord.Color.orange(),
        )
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=EditEventUserSelectionView(
                self,
                owner_id,
                page,
                options,
            ),
        )

    async def open_edit_record_modal(
        self,
        interaction: discord.Interaction,
        user_id: int,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return
        profile = await database.get_event_user(interaction.guild.id, user_id)
        if not profile:
            await send_ephemeral(interaction, "Ese registro ya no existe.")
            return
        await interaction.response.send_modal(EditEventUserModal(self, profile))

    async def edit_event_user_profile(
        self,
        interaction: discord.Interaction,
        user_id: int,
        raw_nickname: str,
        raw_spatial_id: str,
        raw_country: str,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return

        nickname = raw_nickname.strip()
        spatial_id = raw_spatial_id.strip()
        country = raw_country.strip()
        if len(nickname) < 2 or len(country) < 2:
            await send_ephemeral(
                interaction,
                "Nickname y Pais deben contener al menos 2 caracteres visibles.",
            )
            return
        if not SPATIAL_ID_PATTERN.fullmatch(spatial_id):
            await send_ephemeral(
                interaction,
                "La ID Espacial debe contener solamente entre 7 y 10 numeros.",
            )
            return

        status, profile = await database.update_event_user_profile(
            interaction.guild.id,
            user_id,
            nickname,
            spatial_id,
            country,
        )
        messages = {
            "updated": f"Registro de <@{user_id}> actualizado correctamente.",
            "external_id_duplicate": "Esa ID Espacial ya pertenece a otro usuario.",
            "missing": "El registro ya no existe.",
        }
        await send_ephemeral(
            interaction,
            messages.get(status, "No se pudo actualizar el registro."),
        )

    async def open_delete_records(self, interaction: discord.Interaction, owner_id: int):
        await self.show_delete_records_page(interaction, owner_id, 0)

    async def show_delete_records_page(
        self,
        interaction: discord.Interaction,
        owner_id: int,
        page: int,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return

        total = await database.get_event_user_count(interaction.guild.id)
        if total == 0:
            await interaction.response.edit_message(
                content="No hay registros para eliminar.", embed=None, view=None
            )
            return

        max_page = max(0, (total - 1) // EDIT_USERS_PER_PAGE)
        page = min(max(page, 0), max_page)
        rows = await database.get_event_users_page(
            interaction.guild.id,
            EDIT_USERS_PER_PAGE,
            page * EDIT_USERS_PER_PAGE,
        )
        options = []
        for row in rows:
            member = interaction.guild.get_member(row["user_id"])
            if member is not None:
                discord_nick = member.nick or member.name
            else:
                discord_nick = row["discord_tag"]
            options.append(
                discord.SelectOption(
                    label=str(discord_nick)[:100],
                    value=str(row["user_id"]),
                    description=(
                        f"{row['nickname']} | ID {row['external_id']}"
                    )[:100],
                )
            )

        if page > 0:
            options.append(
                discord.SelectOption(
                    label="Volver a los 20 registros anteriores",
                    value=f"page:{page - 1}",
                )
            )
        if (page + 1) * EDIT_USERS_PER_PAGE < total:
            options.append(
                discord.SelectOption(
                    label="Ver los siguientes 20 registros",
                    value=f"page:{page + 1}",
                )
            )

        embed = discord.Embed(
            title="Eliminar Registro",
            description=(
                "Selecciona un usuario por su nickname de Discord.\n"
                f"Página **{page + 1}/{max_page + 1}**"
            ),
            color=discord.Color.red(),
        )
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=DeleteEventUserSelectionView(self, owner_id, options),
        )

    async def open_delete_record_confirmation(
        self,
        interaction: discord.Interaction,
        owner_id: int,
        user_id: int,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return
        await interaction.response.defer(ephemeral=True)
        profile = await database.get_event_user(interaction.guild.id, user_id)
        if not profile:
            await interaction.edit_original_response(
                content="Ese registro ya no existe.", embed=None, view=None
            )
            return

        member = interaction.guild.get_member(user_id)
        display_name = (
            member.nick or member.name
            if member is not None
            else profile["discord_tag"]
        )
        active_event = await database.get_active_event(interaction.guild.id)
        active_registration = (
            await database.get_event_registration(active_event["id"], user_id)
            if active_event
            else None
        )
        active_warning = ""
        if active_registration:
            active_warning = (
                f"\n\n⚠️ También se eliminará su inscripción de "
                f"**{active_event['event_name']}** y se retirará el cargo de participante."
            )
        embed = discord.Embed(
            title="Confirmar Eliminación de Registro",
            description=(
                f"¿Deseas eliminar permanentemente el registro de **{display_name}**?\n\n"
                f"Nickname: **{profile['nickname']}**\n"
                f"ID Espacial: **{profile['external_id']}**\n"
                f"Pais: **{profile['country']}**"
                f"{active_warning}"
            ),
            color=discord.Color.red(),
        )
        await interaction.edit_original_response(
            embed=embed,
            view=DeleteEventUserConfirmationView(
                self,
                owner_id,
                user_id,
                str(display_name),
            ),
        )

    async def delete_event_user_record(
        self,
        interaction: discord.Interaction,
        user_id: int,
        display_name: str,
    ):
        if (
            not interaction.guild
            or not await self.require_event_admin(interaction)
            or not await self.require_database(interaction)
        ):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            status, result = await database.delete_event_user_profile(
                interaction.guild.id,
                user_id,
            )
        except Exception:
            logger.exception("No se pudo eliminar el registro de evento de %s", user_id)
            await interaction.edit_original_response(
                content="No se pudo eliminar el registro de la DB.",
                embed=None,
                view=None,
            )
            return

        if status == "deleted":
            affected_events = result["affected_events"]
            message = f"Registro de **{display_name}** eliminado de la DB."
            role_warning = ""
            if affected_events:
                message += " Su inscripción fue retirada de la lista del evento activo."
                role = interaction.guild.get_role(EVENT_PARTICIPANT_ROLE_ID)
                member = interaction.guild.get_member(user_id)
                if member is None:
                    try:
                        member = await interaction.guild.fetch_member(user_id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        member = None
                if role is None:
                    role_warning = " No se encontró el rol de participante para retirarlo."
                elif member is not None and role in member.roles:
                    removed = await self.remove_role_safely(member, role)
                    if not removed:
                        role_warning = " No se pudo retirar el rol de participante."
            message += role_warning
        elif status == "missing":
            message = "El registro ya no existe."
        else:
            message = "No se pudo eliminar el registro."

        await interaction.edit_original_response(
            content=message,
            embed=None,
            view=None,
        )

    async def open_remove_event(self, interaction: discord.Interaction, owner_id: int):
        if not interaction.guild or not await self.require_database(interaction):
            return
        events = await database.list_event_catalog(interaction.guild.id)
        if not events:
            await interaction.response.edit_message(
                content="No hay eventos guardados para remover.", embed=None, view=None
            )
            return
        embed = discord.Embed(
            title="Remover Evento",
            description="Selecciona un evento del catálogo.",
            color=discord.Color.orange(),
        )
        await interaction.response.edit_message(
            embed=embed,
            view=RemoveEventSelectionView(self, owner_id, events),
        )

    async def remove_catalog_event(
        self, interaction: discord.Interaction, event_id: int, event_name: str
    ):
        if not interaction.guild or not await self.require_database(interaction):
            return
        status, row = await database.remove_event_catalog(interaction.guild.id, event_id)
        messages = {
            "deleted": f"Evento **{event_name}** removido del catálogo.",
            "active": "No puedes remover el evento mientras esté activo.",
            "missing": "El evento ya no existe en el catálogo.",
        }
        await interaction.response.edit_message(
            content=messages.get(status, "No se pudo remover el evento."),
            embed=None,
            view=None,
        )

    async def open_database_records(self, interaction: discord.Interaction, owner_id: int):
        if not interaction.guild or not await self.require_database(interaction):
            return
        total = await database.get_event_user_count(interaction.guild.id)
        embed = await self.database_records_embed(interaction.guild.id, 0, total)
        await interaction.response.edit_message(
            embed=embed,
            view=EventUsersPaginator(self, owner_id, 0, total),
        )

    async def change_database_page(
        self, interaction: discord.Interaction, owner_id: int, page: int
    ):
        if not interaction.guild or not await self.require_database(interaction):
            return
        total = await database.get_event_user_count(interaction.guild.id)
        max_page = max(0, (total - 1) // USERS_PER_PAGE)
        page = min(max(page, 0), max_page)
        embed = await self.database_records_embed(interaction.guild.id, page, total)
        await interaction.response.edit_message(
            embed=embed,
            view=EventUsersPaginator(self, owner_id, page, total),
        )

    async def database_records_embed(self, guild_id: int, page: int, total: int):
        rows = await database.get_event_users_page(
            guild_id, USERS_PER_PAGE, page * USERS_PER_PAGE
        )
        total_pages = max(1, (total + USERS_PER_PAGE - 1) // USERS_PER_PAGE)
        embed = discord.Embed(
            title="Registros DB",
            color=discord.Color.blue(),
        )
        if not rows:
            embed.description = "No hay perfiles registrados."
        else:
            for row in rows:
                embed.add_field(
                    name=f"{row['nickname']} | {row['external_id']}",
                    value=(
                        f"Usuario: <@{row['user_id']}> (`{row['user_id']}`)\n"
                        f"Pais: {row['country']}"
                    ),
                    inline=False,
                )
        embed.set_footer(text=f"Página {page + 1}/{total_pages} | {total} registros")
        return embed


def setup(bot):
    registro_eventos = RegistroEventos(bot)
    bot.add_view(RegistrationView(registro_eventos))
    bot.add_view(StaffPanelView(registro_eventos))

    @bot.tree.command(
        name="abrir_registro",
        description="(Staff) Configura y publica el registro de un evento.",
    )
    @require_staff()
    async def abrir_registro(interaction: discord.Interaction):
        await registro_eventos.open_registration(interaction)

    @bot.tree.command(
        name="panel_eventos",
        description="(Equipo de Eventos) Abre el panel de gerenciamiento.",
    )
    @require_event_team()
    async def panel_eventos(interaction: discord.Interaction):
        await registro_eventos.show_staff_panel(interaction)
