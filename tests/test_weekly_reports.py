from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import importlib.util
import io
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from openpyxl import load_workbook

from core.weekly_reports import (
    AREAS, BRT, MANAGEMENT_ROLE, build_workbook, can_access, can_submit,
    export_period, latest_due, validate_payload, week_start,
)


def load_ui():
    # Import real Discord UI without reading .env or connecting to services.
    config = ModuleType('core.config')
    config.GUILD_ID = '123'
    store = ModuleType('core.report_store')
    for name in ('get_export_rows', 'locked_reports', 'purge_reports', 'save_report'):
        setattr(store, name, AsyncMock())
    spec = importlib.util.spec_from_file_location('weekly_ui_test', 'modules/reportes_semanales.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'core.config': config, 'core.report_store': store}):
        spec.loader.exec_module(module)
    return module


ui_module = load_ui()


class CalendarTests(unittest.TestCase):
    def test_weekend_and_management_bypass(self):
        saturday = datetime(2026, 12, 5, tzinfo=BRT)
        self.assertTrue(can_submit(set(), saturday))
        self.assertTrue(can_submit(set(), saturday + timedelta(days=1, hours=23, minutes=59, seconds=59)))
        self.assertFalse(can_submit(set(), saturday - timedelta(seconds=1)))
        self.assertFalse(can_submit(set(), saturday + timedelta(days=2)))
        self.assertTrue(can_submit({MANAGEMENT_ROLE}, saturday + timedelta(days=2)))

    def test_area_roles_are_independent(self):
        for area, (_, role, _) in AREAS.items():
            self.assertTrue(can_access({role}, area))
            self.assertTrue(can_access({MANAGEMENT_ROLE}, area))
            self.assertFalse(can_access(set(), area))

    def test_due_boundary_and_offline_recovery(self):
        monday = datetime(2026, 12, 7, 7, tzinfo=BRT)
        self.assertEqual(latest_due(monday), monday)
        self.assertEqual(latest_due(monday - timedelta(seconds=1)), monday - timedelta(days=7))
        self.assertEqual(latest_due(monday + timedelta(days=3)), monday)

    def test_month_accumulates_and_resets(self):
        first, last = export_period(datetime(2026, 12, 28, 7, tzinfo=BRT))
        self.assertEqual(first.isoformat(), '2026-11-30')
        self.assertEqual(last.isoformat(), '2026-12-21')
        first, last = export_period(datetime(2027, 1, 4, 7, tzinfo=BRT))
        self.assertEqual(first.isoformat(), '2026-12-28')
        self.assertEqual(first, last)

    def test_validation(self):
        self.assertEqual(validate_payload('feedback', ['15', '8', '4', 'Domingo 3 de Mayo'])['Tickets Atendidos'], '8')
        for bad in ('-1', '2.5', '=SUM(A1)', 'abc', '９'):
            with self.assertRaises(ValueError):
                validate_payload('feedback', [bad, '8', '4', 'Domingo'])
        with self.assertRaises(ValueError):
            validate_payload('eventos', ['x' * 21, '1', '1', 'Domingo', 'Nota'])
        self.assertEqual(len(validate_payload('eventos', ['A', '1', '1', 'Domingo', 'x' * 60])['Nota']), 60)

    def test_excel_styles_identity_and_formula_safety(self):
        now = datetime(2026, 12, 6, 12, tzinfo=BRT)
        rows = [{'area': 'feedback', 'display_name': name, 'username': '=malicious',
                 'user_id': 123456789012345678, 'submitted_at': now,
                 'week_start': week_start(now),
                 'payload': validate_payload('feedback', ['15', '8', '4', 'Domingo'])}
                for name in ['Zeta', 'Ana']]
        data = build_workbook(rows)
        book = load_workbook(io.BytesIO(data.getvalue()))
        self.assertEqual(book.sheetnames, ['Eventos', 'Feedback', 'Reportes'])
        sheet = book['Feedback']
        self.assertEqual(sheet['A2'].value, 'Ana')
        self.assertEqual(sheet['B2'].data_type, 's')
        self.assertEqual(sheet['B2'].value, "'=malicious")
        self.assertEqual(sheet['C2'].value, '123456789012345678')
        self.assertEqual(sheet['A1'].font.name, 'Arial Black')
        self.assertEqual(sheet['A1'].font.sz, 14)
        self.assertEqual(sheet['A2'].font.sz, 10)
        self.assertEqual(sheet.freeze_panes, 'A2')
        self.assertAlmostEqual(sheet.column_dimensions['A'].width, 26.3)
        book.close()
        data.close()


class FormTests(unittest.IsolatedAsyncioTestCase):
    def interaction(self, roles):
        return SimpleNamespace(user=SimpleNamespace(id=7, roles=[SimpleNamespace(id=r) for r in roles]),
                               guild=object(), guild_id=123,
                               response=SimpleNamespace(is_done=lambda: False,
                                                        send_message=AsyncMock(), defer=AsyncMock()),
                               edit_original_response=AsyncMock())

    async def test_views_and_modal_limits(self):
        panel = ui_module.ReportPanel(7)
        self.assertEqual(panel.timeout, 120)
        self.assertEqual([b.label for b in panel.children], ['Eventos', 'Feedback', 'Reportes'])
        for area, (_, _, fields) in AREAS.items():
            modal = ui_module.ReportModal(7, area)
            self.assertEqual([f.max_length for f in modal.children], [f[3] for f in fields])

    async def test_role_rechecked_on_submit(self):
        interaction = self.interaction([])
        with patch.object(ui_module, 'save_report', AsyncMock()) as save:
            await ui_module.ReportModal(7, 'feedback').on_submit(interaction)
        save.assert_not_awaited()
        self.assertIn('1241815397964058684', interaction.response.send_message.call_args.args[0])

    async def test_db_failure_does_not_confirm_success(self):
        modal = ui_module.ReportModal(7, 'feedback')
        for field, value in zip(modal.children, ['15', '8', '4', 'Domingo']):
            field._value = value
        interaction = self.interaction([MANAGEMENT_ROLE])
        with patch.object(ui_module, 'save_report', AsyncMock(side_effect=RuntimeError())):
            await modal.on_submit(interaction)
        self.assertEqual(interaction.edit_original_response.call_args.kwargs['content'], ui_module.DB_ERROR)

    async def test_weekday_rejected_only_on_submission(self):
        interaction = self.interaction([AREAS['feedback'][1]])
        now = SimpleNamespace(now=lambda _: datetime(2026, 12, 4, 23, 59, tzinfo=BRT))
        with patch.object(ui_module, 'datetime', now), \
             patch.object(ui_module, 'save_report', AsyncMock()) as save:
            await ui_module.ReportModal(7, 'feedback').on_submit(interaction)
        save.assert_not_awaited()
        self.assertIn('Sabados y Domingos', interaction.response.send_message.call_args.args[0])

    async def test_management_submission_succeeds_on_weekday(self):
        modal = ui_module.ReportModal(7, 'feedback')
        for field, value in zip(modal.children, ['15', '8', '4', 'Domingo']):
            field._value = value
        interaction = self.interaction([MANAGEMENT_ROLE])
        now = SimpleNamespace(now=lambda _: datetime(2026, 12, 4, tzinfo=BRT))
        with patch.object(ui_module, 'datetime', now), \
             patch.object(ui_module, 'save_report', AsyncMock(return_value=True)) as save:
            await modal.on_submit(interaction)
        save.assert_awaited_once()
        self.assertIn('exitosamente', interaction.edit_original_response.call_args.kwargs['content'])

    async def test_purge_rechecks_management_and_owner(self):
        view = ui_module.PurgeConfirmation(7)
        self.assertFalse(await view.interaction_check(self.interaction([])))
        self.assertTrue(await view.interaction_check(self.interaction([MANAGEMENT_ROLE])))
        other = self.interaction([MANAGEMENT_ROLE])
        other.user.id = 9
        self.assertFalse(await view.interaction_check(other))

    async def test_duplicate_submission_is_not_success(self):
        modal = ui_module.ReportModal(7, 'feedback')
        for field, value in zip(modal.children, ['15', '8', '4', 'Domingo']):
            field._value = value
        interaction = self.interaction([MANAGEMENT_ROLE])
        with patch.object(ui_module, 'save_report', AsyncMock(return_value=False)):
            await modal.on_submit(interaction)
        self.assertIn('No se guardaron duplicados', interaction.edit_original_response.call_args.kwargs['content'])


class ExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.due = latest_due(datetime.now(BRT))
        self.conn = SimpleNamespace(execute=AsyncMock(), fetchval=AsyncMock(return_value=self.due),
                                    fetchrow=AsyncMock(return_value=None))

        @asynccontextmanager
        async def transaction():
            yield

        self.conn.transaction = transaction

        @asynccontextmanager
        async def locked(_):
            yield self.conn

        self.lock_patch = patch.object(ui_module, 'locked_reports', locked)
        self.lock_patch.start()
        self.channel = SimpleNamespace(
            guild=SimpleNamespace(id=123, me=object(), filesize_limit=8_000_000),
            permissions_for=lambda _: SimpleNamespace(view_channel=True, send_messages=True,
                                                       attach_files=True, read_message_history=True),
            send=AsyncMock(return_value=SimpleNamespace(id=99)),
        )
        self.bot = SimpleNamespace(get_channel=lambda _: self.channel, user=SimpleNamespace(id=1))
        self.type_patch = patch.object(ui_module.discord, 'TextChannel', SimpleNamespace)
        self.type_patch.start()

    async def asyncTearDown(self):
        self.type_patch.stop()
        self.lock_patch.stop()

    async def test_empty_period_sends_notice_without_workbook(self):
        with patch.object(ui_module, 'get_export_rows', AsyncMock(return_value=[])), \
             patch.object(ui_module, 'build_workbook') as build:
            following = await ui_module.WeeklyExportWorker(self.bot).export_due()
        build.assert_not_called()
        self.assertNotIn('file', self.channel.send.call_args.kwargs)
        self.assertIn('No hubo reportes', self.channel.send.call_args.args[0])
        self.assertEqual(following, self.due + timedelta(days=7))

    async def test_future_delivery_does_not_touch_discord(self):
        self.conn.fetchval.return_value = datetime.now(BRT) + timedelta(days=3)
        await ui_module.WeeklyExportWorker(self.bot).export_due()
        self.channel.send.assert_not_awaited()

    async def test_interrupted_delivery_is_reconciled(self):
        self.conn.fetchrow.return_value = {'message_id': None, 'attempted_at': datetime.now(BRT)}

        async def history(**kwargs):
            yield SimpleNamespace(id=77, author=SimpleNamespace(id=1),
                                  content=f'Referencia: SUS-STAFF-{self.due.astimezone(BRT).date().isoformat()}')

        self.channel.history = history
        await ui_module.WeeklyExportWorker(self.bot).export_due()
        self.channel.send.assert_not_awaited()

    async def test_send_failure_does_not_advance_schedule(self):
        self.channel.send.side_effect = ConnectionError()
        with patch.object(ui_module, 'get_export_rows', AsyncMock(return_value=[])):
            with self.assertRaises(ConnectionError):
                await ui_module.WeeklyExportWorker(self.bot).export_due()
        updates = [c for c in self.conn.execute.call_args_list if 'UPDATE weekly_report_schedule' in c.args[0]]
        self.assertEqual(updates, [])

    async def test_uncertain_history_does_not_resend(self):
        self.conn.fetchrow.return_value = {'message_id': None, 'attempted_at': datetime.now(BRT)}

        async def history(**kwargs):
            for _ in range(100):
                yield SimpleNamespace(id=77, author=SimpleNamespace(id=9), content='unrelated')

        self.channel.history = history
        with self.assertRaises(ui_module.ExportSafetyError):
            await ui_module.WeeklyExportWorker(self.bot).export_due()
        self.channel.send.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
