"""Offline regression tests: Telegram calls are mocked; no meeting is joined.

Run: python -m unittest discover -s tests -v
Requires bot requirements except faster-whisper (audio inference is not exercised).
"""
import asyncio
import hashlib
import hmac
import json
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy  # noqa: F401 — imported before patch.dict(sys.modules) below, which
# would otherwise drop it again; a C extension can't be imported twice.

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bot'))
with tempfile.TemporaryDirectory() as log_dir:
    spec = importlib.util.spec_from_file_location('zoomy_bot', ROOT / 'bot' / 'bot.py')
    bot = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bot
    with patch.dict(os.environ, TELEGRAM_TOKEN='123:offline-test', RECORDINGS_DIR=log_dir), \
         patch.dict(sys.modules, transcriber=types.ModuleType('transcriber')):
        spec.loader.exec_module(bot)
bot.transcriber_mod.shutdown = AsyncMock()


class BotFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.store = bot.SessionStore()
        for state in (bot._history_state, bot._reschedule_state, bot._pending_summary_context,
                      bot._summary_conversations, bot._scheduled):
            state.clear()
        bot.AUTHORIZED_IDS = {7}
        self.message = types.SimpleNamespace(
            message_id=100, chat_id=7, text='', reply_text=AsyncMock(), edit_text=AsyncMock())
        self.query = types.SimpleNamespace(
            message=self.message, data='start_now', answer=AsyncMock(), edit_message_text=AsyncMock())
        self.update = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=7, username='tester', first_name='Tester'),
            effective_chat=types.SimpleNamespace(id=7, send_message=AsyncMock(return_value=self.message)),
            message=self.message, callback_query=self.query)
        self.context = types.SimpleNamespace(args=[], bot=types.SimpleNamespace(
            send_message=AsyncMock(return_value=self.message), edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock()))

    async def asyncTearDown(self):
        for mapping in (bot.store._pending, bot._history_state, bot._reschedule_state,
                        bot._pending_summary_context, bot._summary_conversations):
            for state in mapping.values():
                task = state.get('timeout_task')
                if task:
                    task.cancel()
        await asyncio.sleep(0)

    async def test_spaced_inline_meeting_id(self):
        self.context.args = ['978', '5600', '7427']
        await bot.cmd_record(self.update, self.context)
        self.assertEqual(bot.store.get_pending(7)['url'], 'https://zoom.us/j/97856007427')
        self.assertEqual(bot.store.get_pending(7)['state'], 'input_pwd')

    async def test_complete_setup_reaches_launch_once(self):
        self.context.args = ['97856007427']
        await bot.cmd_record(self.update, self.context)
        for data, handler in (
            ('skip_pwd', bot.cb_skip_pwd),
            ('use_default', bot.cb_use_default),
            ('skip_rec_name', bot.cb_skip_rec_name),
        ):
            self.query.data = data
            await bot._guard_callback(self.update, self.context)
            await handler(self.update, self.context)
        self.query.data = 'start_now'
        with patch.object(bot, '_launch_recording', new=AsyncMock()) as launch:
            await bot._guard_callback(self.update, self.context)
            await bot.cb_start_now(self.update, self.context)
            launch.assert_awaited_once()
            self.assertEqual(launch.call_args.args[3]['url'], 'https://zoom.us/j/97856007427')
            with self.assertRaises(bot.ApplicationHandlerStop):
                await bot._guard_callback(self.update, self.context)
        self.assertFalse(bot.store.has_pending(7))

    async def test_old_button_from_different_chat_is_rejected(self):
        bot._history_state[7] = dict(message_id=100, chat_id=-999)
        self.query.data = 'rt_page:0'
        with self.assertRaises(bot.ApplicationHandlerStop):
            await bot._guard_callback(self.update, self.context)

    async def test_old_setup_button_cannot_start_new_setup(self):
        bot.store.set_pending(7, dict(state='waiting_start', start_msg_id=101))
        with self.assertRaises(bot.ApplicationHandlerStop):
            await bot._guard_callback(self.update, self.context)
        self.assertTrue(bot.store.has_pending(7))
        self.query.answer.assert_awaited_once()

    async def test_current_setup_button_passes_guard(self):
        bot.store.set_pending(7, dict(state='waiting_start', start_msg_id=100))
        await bot._guard_callback(self.update, self.context)
        self.query.answer.assert_not_awaited()

    async def test_wrong_step_button_is_rejected(self):
        bot.store.set_pending(7, dict(state='input_pwd', start_msg_id=100))
        with self.assertRaises(bot.ApplicationHandlerStop):
            await bot._guard_callback(self.update, self.context)

    async def test_callback_authorization(self):
        self.update.effective_user.id = 8
        with self.assertRaises(bot.ApplicationHandlerStop):
            await bot._guard_callback(self.update, self.context)
        self.query.answer.assert_awaited_with('Unauthorized.', show_alert=True)

    async def test_old_history_delete_cannot_target_new_selection(self):
        bot._history_state[7] = dict(message_id=101, chat_id=7, selected_folder=Path('/unused'))
        self.query.data = 'rt_delete_confirm'
        with self.assertRaises(bot.ApplicationHandlerStop):
            await bot._guard_callback(self.update, self.context)

    async def test_delete_requires_confirmation_for_same_folder(self):
        bot._history_state[7] = dict(selected_folder=Path('/unused'))
        with patch.object(bot.shutil, 'rmtree') as remove:
            await bot.cb_rt_delete_confirm(self.update, self.context)
            remove.assert_not_called()

    async def test_cancel_preserves_recordings_and_schedules(self):
        task = asyncio.create_task(asyncio.sleep(3600))
        session = types.SimpleNamespace(recorder=types.SimpleNamespace(is_recording=True))
        bot.store._sessions[7] = [session]
        schedule = object()
        bot._scheduled[7] = [schedule]
        bot.store.set_pending(7, dict(state='input_pwd', pwd_msg_id=100, timeout_task=task))
        bot._summary_conversations[7] = dict(chat_id=7)
        await bot.cmd_cancel(self.update, self.context)
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled())
        self.assertFalse(bot.store.has_pending(7))
        self.assertNotIn(7, bot._summary_conversations)
        self.assertEqual(bot.store.active(7), [session])
        self.assertEqual(bot._scheduled[7], [schedule])

    async def test_record_does_not_steal_ai_input(self):
        bot._summary_conversations[7] = dict(chat_id=7)
        self.context.args = ['97856007427']
        await bot.cmd_record(self.update, self.context)
        self.assertFalse(bot.store.has_pending(7))
        self.assertIn('/cancel', self.message.reply_text.call_args.args[0])

    async def test_summary_button_does_not_steal_record_input(self):
        bot.store.set_pending(7, dict(state='input_pwd'))
        self.query.data = 'summarize_txt:token'
        with self.assertRaises(bot.ApplicationHandlerStop):
            await bot._guard_callback(self.update, self.context)

    async def test_custom_bot_name_has_timeout(self):
        bot.store.set_pending(7, dict(state='waiting_name', name_msg_id=100))
        await bot.cb_change_name(self.update, self.context)
        state = bot.store.get_pending(7)
        self.assertEqual(state['state'], 'input_name')
        self.assertFalse(state['timeout_task'].done())

    async def test_name_timeout_continues_without_cancelling_itself(self):
        bot.store.set_pending(7, dict(state='input_name', guest_name=bot.DEFAULT_GUEST_NAME))
        bot.store.update_pending(7, timeout_task=asyncio.current_task())
        with patch.object(bot.asyncio, 'sleep', new=AsyncMock()):
            await bot._name_timeout(7, self.context.bot)
        self.assertEqual(bot.store.get_pending(7)['state'], 'input_rec_name')

    async def test_review_does_not_expose_passcode(self):
        bot.store.set_pending(7, dict(url='https://zoom.us/j/97856007427?pwd=secret',
                                     platform='zoom', guest_name='Helper', prefix='Daily'))
        await bot._ask_start_or_schedule(7, self.context.bot)
        text = self.context.bot.send_message.call_args.args[1]
        self.assertIn('97856007427', text)
        self.assertIn('Daily', text)
        self.assertIn('Included', text)
        self.assertNotIn('secret', text)

    async def test_history_search_cancels_old_timeout(self):
        old = asyncio.create_task(asyncio.sleep(3600))
        bot._history_state[7] = dict(timeout_task=old)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('Daily_Team', 'Weekly'):
                folder = root / name
                folder.mkdir()
                (folder / 'recording.mp4').write_bytes(b'test')
            self.context.args = ['daily']
            with patch.object(bot, 'RECORDINGS_DIR', root):
                await bot.cmd_history(self.update, self.context)
            self.assertEqual([f.name for f in bot._history_state[7]['folders']], ['Daily_Team'])
        await asyncio.sleep(0)
        self.assertTrue(old.cancelled())
        self.assertEqual(bot._history_state[7]['message_id'], 100)

    async def test_unmatched_text_gets_recovery_instructions(self):
        self.message.text = 'hello'
        await bot.msg_handler(self.update, self.context)
        self.assertIn('/record', self.message.reply_text.call_args.args[0])

    async def test_history_actions_have_back_button_and_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            media = folder / 'meeting.mp4'
            media.write_bytes(b'test')
            state = dict(selected_folder=folder, selected_file=media, page=2)
            await bot._show_history_actions(self.message, state)
            kwargs = self.message.edit_text.call_args.kwargs
            callbacks = [b.callback_data for row in kwargs['reply_markup'].inline_keyboard for b in row]
            self.assertIn('rt_page:2', callbacks)
            self.assertEqual(kwargs['parse_mode'], 'HTML')

    async def test_concurrent_confirmation_is_expiring_state(self):
        bot.store._sessions[7] = [types.SimpleNamespace(
            session_num=1, url='https://zoom.us/j/97856007427',
            recorder=types.SimpleNamespace(is_recording=True, recording_prefix='Daily'))]
        self.message.reply_text.return_value = self.message
        self.context.args = ['97856007427']
        await bot.cmd_record(self.update, self.context)
        state = bot.store.get_pending(7)
        self.assertEqual(state['state'], 'confirm_session')
        self.assertEqual(state['confirm_msg_id'], 100)
        self.assertFalse(state['timeout_task'].done())

    async def test_help_and_ongoing_are_registered(self):
        app = Mock()
        builder = Mock()
        builder.token.return_value.post_init.return_value.post_stop.return_value.build.return_value = app
        with patch.object(bot.Application, 'builder', return_value=builder):
            bot.main()
        commands = set()
        for call in app.add_handler.call_args_list:
            handler = call.args[0]
            if isinstance(handler, bot.CommandHandler):
                commands.update(handler.commands)
        self.assertTrue({'start', 'help', 'cancel', 'ongoing'} <= commands)

    async def test_youtube_upload_success_reports_link_and_deletion_date(self):
        bot._pending_youtube_retry.clear()
        marker = {'url': 'https://youtu.be/abc', 'privacy': 'unlisted', 'status': 'processed',
                  'uploaded_at': '2026-10-28T00:00:00+00:00'}
        with patch.object(bot.youtube_mod, 'upload_recording', AsyncMock(return_value=marker)):
            await bot._youtube_upload_task(self.context.bot, 7, Path('/rec/Meet_1/Meet_1.mp4'), 'Session 1')
        text = self.context.bot.send_message.call_args.args[1]
        self.assertIn('https://youtu.be/abc', text)
        self.assertIn('04 Nov 2026', text)  # upload date + 7 days
        self.assertEqual(bot._pending_youtube_retry, {})

    async def test_youtube_upload_failure_offers_retry_and_promises_no_delete(self):
        bot._pending_youtube_retry.clear()
        with patch.object(bot.youtube_mod, 'upload_recording', AsyncMock(side_effect=RuntimeError('boom'))):
            await bot._youtube_upload_task(self.context.bot, 7, Path('/rec/Meet_1/Meet_1.mp4'), 'Session 1')
        call = self.context.bot.send_message.call_args
        self.assertIn('NOT be auto-deleted', call.args[1])
        button = call.kwargs['reply_markup'].inline_keyboard[0][0]
        token = button.callback_data.split(':', 1)[1]
        self.assertEqual(bot._pending_youtube_retry[token], '/rec/Meet_1/Meet_1.mp4')

    async def test_youtube_retry_callback_is_registered_and_single_use(self):
        app = Mock()
        builder = Mock()
        builder.token.return_value.post_init.return_value.post_stop.return_value.build.return_value = app
        with patch.object(bot.Application, 'builder', return_value=builder):
            bot.main()
        patterns = [c.args[0].pattern.pattern for c in app.add_handler.call_args_list
                    if isinstance(c.args[0], bot.CallbackQueryHandler) and c.args[0].pattern]
        self.assertIn(r'^yt_retry:', patterns)

        self.query.data = 'yt_retry:gone'
        await bot.cb_yt_retry(self.update, self.context)
        self.query.answer.assert_awaited_once()
        self.assertTrue(self.query.answer.call_args.kwargs.get('show_alert'))

    async def test_zoomy_ready_is_sent_to_owner_on_start(self):
        app = types.SimpleNamespace(bot=types.SimpleNamespace(send_message=AsyncMock()))
        with patch.object(bot, '_spawn_transcription_worker'), \
             patch.object(bot, '_restore_schedules', AsyncMock()), \
             patch.object(bot, '_cleanup_stale_wavs'), \
             patch.object(bot, '_spawn_background', lambda coro: coro.close()):
            await bot._post_init(app)
        app.bot.send_message.assert_awaited_once_with(bot.OWNER_TELEGRAM_ID, '\u2705 Zoomy Ready')

    async def test_ready_message_failure_does_not_break_startup(self):
        app = types.SimpleNamespace(bot=types.SimpleNamespace(send_message=AsyncMock(side_effect=OSError('down'))))
        with patch.object(bot, '_spawn_transcription_worker'), \
             patch.object(bot, '_restore_schedules', AsyncMock()), \
             patch.object(bot, '_cleanup_stale_wavs'), \
             patch.object(bot, '_spawn_background', lambda coro: coro.close()):
            await bot._post_init(app)

    async def test_shutdown_stops_live_recordings_and_waits_for_them(self):
        finished = []

        async def stop():
            finished.append('stop')

        async def run():
            await asyncio.sleep(0)
            finished.append('finalized')

        task = asyncio.create_task(run())
        recorder = types.SimpleNamespace(is_recording=True, stop=stop)
        bot.store._sessions[7] = [types.SimpleNamespace(session_num=1, recorder=recorder, task=task)]
        bot._shutting_down = False
        try:
            await bot._post_stop(None)
            self.assertTrue(bot._shutting_down)
            self.assertEqual(finished, ['stop', 'finalized'])
        finally:
            bot._shutting_down = False

    def _live(self):
        recorder = types.SimpleNamespace(live_segments=lambda: None, output_path=None)
        live = bot.live_mod.LiveTranscriber(recorder, default_model='medium', language='id', label='t')
        live.session_num, live.name, live.chat_id, live.prompt_msg_id = 1, 'rapat', 7, 100
        bot._live_tx['tok'] = live
        self.addCleanup(bot._live_tx.clear)
        return live

    async def test_live_mode_choice_marks_the_button_and_is_changeable(self):
        live = self._live()
        self.query.data = 'livetx:large:tok'
        await bot.cb_live_tx(self.update, self.context)
        self.assertEqual(live.mode, 'large-v3')
        _, kwargs = self.query.edit_message_text.call_args
        labels = [b.text for row in kwargs['reply_markup'].inline_keyboard for b in row]
        self.assertIn('✓ 🎙 Live Large', labels)
        self.query.data = 'livetx:end:tok'
        await bot.cb_live_tx(self.update, self.context)
        self.assertEqual(live.mode, 'end')
        self.assertEqual(live.end_action(), 'prompt')

    async def test_live_mode_choice_is_refused_once_locked(self):
        live = self._live()
        live.locked, live.mode = True, 'medium'
        self.query.data = 'livetx:skip:tok'
        await bot.cb_live_tx(self.update, self.context)
        self.assertEqual(live.mode, 'medium')
        self.assertTrue(self.query.answer.call_args.kwargs.get('show_alert'))
        self.query.edit_message_text.assert_not_called()

    async def test_live_mode_choice_after_recording_ended(self):
        self.query.data = 'livetx:medium:gone'
        await bot.cb_live_tx(self.update, self.context)
        self.assertIn('ended', self.query.answer.call_args.args[0])

    async def test_shutdown_with_no_recordings_is_a_noop(self):
        bot._shutting_down = False
        try:
            await bot._post_stop(None)
            self.assertTrue(bot._shutting_down)
        finally:
            bot._shutting_down = False

    async def test_peek_sends_a_small_jpeg_with_a_generous_upload_timeout(self):
        recorder = types.SimpleNamespace(
            display=':99', recording_prefix='Daily', current_url='https://zoom.us/j/1',
            elapsed_str=lambda: '1m', file_size_str=lambda: '1 MB')
        session = types.SimpleNamespace(session_num=1, recorder=recorder)
        sent = types.SimpleNamespace(send_photo=AsyncMock(return_value='msg'), send_message=AsyncMock())

        def fake_ffmpeg(cmd, **kw):
            Path(cmd[-1]).write_bytes(b'jpeg')
            return types.SimpleNamespace(returncode=0, stderr=b'')

        with patch.object(bot.subprocess, 'run', side_effect=fake_ffmpeg) as run:
            result = await bot._send_peek(session, 7, sent)
        self.assertEqual(result, 'msg')
        cmd = run.call_args.args[0]
        self.assertTrue(cmd[-1].endswith('.jpg'))
        self.assertIn('-q:v', cmd)
        self.assertGreaterEqual(sent.send_photo.call_args.kwargs['write_timeout'], 30)

    def test_recorder_writes_fragmented_mp4_so_a_killed_ffmpeg_leaves_a_playable_file(self):
        recorder = bot.ZoomRecorder(display=':99', sink='virtual_99.monitor')
        with tempfile.TemporaryDirectory() as d, \
             patch.object(bot.subprocess, 'Popen') as popen:
            recorder._start_ffmpeg(str(Path(d) / 'x.mp4'), 0)
            cmd = popen.call_args.args[0]
            recorder._ffmpeg_log.close()
        flags = cmd[cmd.index('-movflags') + 1]
        self.assertIn('frag_keyframe', flags)
        self.assertIn('empty_moov', flags)
        self.assertNotIn('faststart', flags)

    def _leave_page(self, confirm_click=None, leave_click=None):
        button = lambda click: types.SimpleNamespace(  # noqa: E731
            click=click or AsyncMock(), wait_for=AsyncMock())
        leave, confirm = button(leave_click), button(confirm_click)
        page = types.SimpleNamespace(
            is_closed=lambda: False,
            mouse=types.SimpleNamespace(move=AsyncMock()),
            locator=Mock(return_value=types.SimpleNamespace(first=leave)),
            get_by_role=Mock(return_value=types.SimpleNamespace(first=confirm)),
        )
        return page, leave, confirm

    async def test_leave_meeting_clicks_leave_then_leave_meeting(self):
        recorder = bot.ZoomRecorder(display=':99', sink='virtual_99.monitor')
        page, leave, confirm = self._leave_page()
        self.assertTrue(await recorder._leave_meeting(page))
        leave.click.assert_awaited_once()
        confirm.click.assert_awaited_once()

    async def test_leave_meeting_only_ever_matches_the_exact_leave_meeting_button(self):
        recorder = bot.ZoomRecorder(display=':99', sink='virtual_99.monitor')
        page, _, _ = self._leave_page()
        await recorder._leave_meeting(page)
        pattern = page.get_by_role.call_args.kwargs['name']
        self.assertTrue(pattern.match('Leave Meeting'))
        for other in ('End Meeting for All', 'End Meeting', 'Leave', 'Leave Meeting for all'):
            self.assertIsNone(pattern.match(other), other)

    async def test_leave_meeting_failure_falls_back_without_raising(self):
        recorder = bot.ZoomRecorder(display=':99', sink='virtual_99.monitor')
        page, _, confirm = self._leave_page(leave_click=AsyncMock(side_effect=TimeoutError('no button')))
        self.assertFalse(await recorder._leave_meeting(page))
        confirm.click.assert_not_awaited()

    async def test_leave_meeting_skips_a_closed_page(self):
        recorder = bot.ZoomRecorder(display=':99', sink='virtual_99.monitor')
        page, leave, _ = self._leave_page()
        page.is_closed = lambda: True
        self.assertFalse(await recorder._leave_meeting(page))
        leave.click.assert_not_awaited()

    async def test_watch_loop_wakes_immediately_on_stop(self):
        recorder = bot.ZoomRecorder(display=':99', sink='virtual_99.monitor')
        page = types.SimpleNamespace(
            is_closed=lambda: False, url='https://app.zoom.us/wc/1/join',
            evaluate=AsyncMock(return_value=''))
        with patch.object(recorder, '_handle_breakout_invite', AsyncMock()), \
             patch.object(recorder, '_dismiss_blocking_dialogs', AsyncMock()):
            task = asyncio.create_task(recorder._watch_meeting(page))
            await asyncio.sleep(0.1)
            self.assertFalse(task.done())
            started = asyncio.get_running_loop().time()
            await recorder.stop()
            await asyncio.wait_for(task, timeout=1)
            self.assertLess(asyncio.get_running_loop().time() - started, 1)


class HermesHandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rec = Path(self.tmp.name)
        self.folder = self.rec / 'Rapat IKASANDI_20261130'
        self.folder.mkdir()
        self.txt = self.folder / 'Rapat IKASANDI.txt'
        self.txt.write_text('halo', encoding='utf-8')
        (self.folder / '.metadata.json').write_text(json.dumps({
            'recording_name': 'Rapat IKASANDI',
            'url': 'https://us06web.zoom.us/j/81021628209?pwd=SECRETPASS',
            'duration_seconds': 3600, 'started_at': '2026-11-30T09:00:00',
            'transcript': {'model': 'medium'}}), encoding='utf-8')
        self.patches = [
            patch.object(bot.hermes_mod, 'HERMES_WEBHOOK_URL', 'http://hermes.test/webhooks/zoomy'),
            patch.object(bot.hermes_mod, 'HERMES_WEBHOOK_SECRET', 's3cret'),
            patch.object(bot.hermes_mod, 'RECORDINGS_DIR', self.rec),
            patch.object(bot.hermes_mod, 'HERMES_HOST_RECORDINGS_DIR', '/host/rec'),
        ]
        for p in self.patches:
            p.start()
        bot._pending_summary_choice.clear()
        self.sent = types.SimpleNamespace(message_id=55)
        self.bot = types.SimpleNamespace(
            send_message=AsyncMock(return_value=self.sent), edit_message_reply_markup=AsyncMock())

    async def asyncTearDown(self):
        for state in bot._pending_summary_choice.values():
            if state.get('timeout_task'):
                state['timeout_task'].cancel()
        await asyncio.sleep(0)
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_payload_uses_host_paths_and_never_the_passcode(self):
        payload = bot.hermes_mod.meeting_payload(self.txt, 'button')
        self.assertEqual(payload['transcript_txt'], '/host/rec/Rapat IKASANDI_20261130/Rapat IKASANDI.txt')
        self.assertEqual(payload['zoom_meeting_id'], '81021628209')
        self.assertNotIn('SECRETPASS', json.dumps(payload))

    async def test_post_is_signed_the_way_hermes_verifies_it(self):
        captured = {}

        async def fake_post(self_client, url, content, headers):
            captured.update(url=url, body=content, headers=headers)
            return types.SimpleNamespace(status_code=202, json=lambda: {'delivery_id': 'd1'})

        with patch.object(bot.hermes_mod.httpx.AsyncClient, 'post', fake_post):
            await bot.hermes_mod.send_meeting(self.txt, 'button')
        h = captured['headers']
        expected = hmac.new(b's3cret', h['X-Webhook-Timestamp'].encode() + b'.' + captured['body'],
                            hashlib.sha256).hexdigest()
        self.assertEqual(h['X-Webhook-Signature-V2'], expected)
        self.assertEqual(bot.hermes_mod.read_marker(self.folder)['delivery_id'], 'd1')

    async def test_owner_gets_choice_and_timeout_hands_off_to_hermes(self):
        with patch.object(bot, 'OWNER_TELEGRAM_ID', 7), patch.object(bot, 'HERMES_AUTO_SECS', 0), \
             patch.object(bot.hermes_mod, 'send_meeting', AsyncMock(return_value={'youtube_url': ''})) as send:
            await bot._announce_transcript(self.bot, 7, self.txt, 'Session 1', 'medium', 'Transcript saved')
            rows = self.bot.send_message.call_args_list[0].kwargs['reply_markup'].inline_keyboard
            self.assertTrue(rows[1][0].callback_data.startswith('sumc_hermes:'))
            for _ in range(5):
                await asyncio.sleep(0)
        send.assert_awaited_once_with(self.txt, 'auto')
        self.assertEqual(bot._pending_summary_choice, {})
        self.assertIn('Diteruskan ke Hermes (otomatis)', self.bot.send_message.call_args.args[1])

    async def test_teammate_keeps_zoomy_summary_button(self):
        with patch.object(bot, 'OWNER_TELEGRAM_ID', 7):
            await bot._announce_transcript(self.bot, 8, self.txt, 'Session 1', 'medium', 'Transcript saved')
        datas = [b.callback_data for row in self.bot.send_message.call_args.kwargs['reply_markup'].inline_keyboard
                 for b in row]
        self.assertFalse(any(d.startswith('sumc_') for d in datas))
        self.assertEqual(bot._pending_summary_choice, {})

    async def test_failed_handoff_offers_retry_choice(self):
        with patch.object(bot.hermes_mod, 'send_meeting',
                          AsyncMock(side_effect=bot.hermes_mod.HermesError('down'))):
            await bot._handoff_to_hermes(self.bot, 7, self.txt, 'button')
        call = self.bot.send_message.call_args
        self.assertIn('Gagal mengirim ke Hermes', call.args[1])
        token = call.kwargs['reply_markup'].inline_keyboard[0][0].callback_data.split(':', 1)[1]
        self.assertIn(token, bot._pending_summary_choice)

    async def test_youtube_link_is_sent_only_when_hermes_is_waiting_for_it(self):
        post = AsyncMock(return_value={})
        with patch.object(bot.hermes_mod, '_post', post):
            self.assertFalse(await bot.hermes_mod.notify_youtube(self.folder))  # never sent to Hermes
            (self.folder / '.hermes.json').write_text(json.dumps({'youtube_url': ''}))
            (self.folder / '.youtube.json').write_text(json.dumps({'video_id': 'v', 'url': 'https://youtu.be/v'}))
            self.assertTrue(await bot.hermes_mod.notify_youtube(self.folder))
            self.assertFalse(await bot.hermes_mod.notify_youtube(self.folder))  # already told
        post.assert_awaited_once_with(
            {'event': 'youtube_ready', 'folder': self.folder.name, 'youtube_url': 'https://youtu.be/v'})


if __name__ == '__main__':
    unittest.main()
