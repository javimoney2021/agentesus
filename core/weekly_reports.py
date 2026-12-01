"""Calendar and Excel rules, independent of Discord and DB credentials."""
import io
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

BRT = ZoneInfo('America/Sao_Paulo')
MANAGEMENT_ROLE = 1464644504903614629
EXPORT_CHANNEL = 1489642824818491563
AREAS = {
    'eventos': ('Eventos', 1241815781453594678, (
        ('Evento', 'Nombre del Evento', False, 20),
        ('Total Inscritos', 'Ej: 15', True, 20),
        ('Ganadores Escogidos', 'Ej: 5', True, 20),
        ('Fecha del Evento', 'Ej: Martes 8 de Octubre', False, 20),
        ('Nota', 'Novedades o inconvenientes en el evento...', False, 60),
    )),
    'feedback': ('Feedback', 1241815397964058684, (
        ('Feedbacks Totales', 'Ej: 15', True, 20),
        ('Tickets Atendidos', 'Ej: 8', True, 20),
        ('Bugs Reportados', 'Ej: 4', True, 20),
        ('Inicio de la Semana', 'Ej: Domingo 3 de Mayo', False, 20),
    )),
    'reportes': ('Reportes', 1402112307324260495, (
        ('Tickets Atendidos', 'Ej: 8', True, 20),
        ('Reportes Recolectados', 'Ej: 4', True, 20),
        ('Reportes Invalidos', 'Ej: 6', True, 20),
        ('Inicio de la Semana', 'Ej: Domingo 7 de Abril', False, 20),
    )),
}


def week_start(now):
    local = now.astimezone(BRT)
    return local.date() - timedelta(days=local.weekday())


def latest_due(now):
    local = now.astimezone(BRT)
    due = datetime.combine(week_start(local), time(7), BRT)
    return due if due <= local else due - timedelta(days=7)


def export_period(due):
    """Group weeks by the calendar month in which their Sunday falls."""
    last_week = week_start(due) - timedelta(days=7)
    sunday = last_week + timedelta(days=6)
    first_day = sunday.replace(day=1)
    first_week = first_day - timedelta(days=first_day.weekday())
    return first_week, last_week


def can_access(role_ids, area):
    return MANAGEMENT_ROLE in role_ids or AREAS[area][1] in role_ids


def can_submit(role_ids, now):
    return MANAGEMENT_ROLE in role_ids or now.astimezone(BRT).weekday() in (5, 6)


def validate_payload(area, values):
    fields = AREAS[area][2]
    if len(values) != len(fields):
        raise ValueError('Formulario incompleto.')
    payload = {}
    for (label, _, numeric, maximum), raw in zip(fields, values):
        value = str(raw).strip()
        if not value or len(value) > maximum:
            raise ValueError(f'{label}: completa el campo con hasta {maximum} caracteres.')
        if numeric:
            if not value.isascii() or not value.isdecimal():
                raise ValueError(f'{label}: utiliza un numero entero no negativo.')
            # Store as text: Excel cannot exactly represent integers longer than 15 digits.
        payload[label] = value
    return payload


def safe_text(value):
    text = str(value)
    text = ''.join(c for c in text if ord(c) >= 32 or c in '\t\n\r')
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def build_workbook(rows):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for area, (title, _, fields) in AREAS.items():
        sheet = workbook.create_sheet(title)
        headers = ['Moderador', 'Usuario Discord', 'ID Discord', 'Fecha de carga BRT',
                   'Semana (lunes)'] + [field[0] for field in fields]
        sheet.append(headers)
        entries = sorted((r for r in rows if r['area'] == area),
                         key=lambda r: (r['display_name'].casefold(), r['user_id'], r['submitted_at']))
        for entry in entries:
            sheet.append([
                safe_text(entry['display_name']), safe_text(entry['username']),
                str(entry['user_id']),
                entry['submitted_at'].astimezone(BRT).replace(tzinfo=None),
                entry['week_start'].isoformat(),
                *[safe_text(entry['payload'].get(f[0], '')) for f in fields],
            ])
        for cell in sheet[1]:
            cell.font = Font(name='Arial Black', size=14, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='237A43')
            cell.alignment = Alignment(wrap_text=True, vertical='center')
        sheet.row_dimensions[1].height = 60
        for row in sheet.iter_rows(min_row=2):
            sheet.row_dimensions[row[0].row].height = 54
            for cell in row:
                cell.font = Font(name='Arial Black', size=10)
                cell.alignment = Alignment(wrap_text=True, vertical='top')
            row[3].number_format = 'dd/mm/yyyy hh:mm'
        for column in range(1, len(headers) + 1):
            sheet.column_dimensions[get_column_letter(column)].width = 26.3
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    output.seek(0)
    return output
