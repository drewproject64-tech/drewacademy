"""Quiet queue and durable lease regression tests. No real Telegram calls."""
import asyncio
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from storage import Storage, LeaseLost
from test_storage import user


class DurableLeaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        url = os.getenv('DREW_TEST_POSTGRES') or folder.name + '/test.db'
        self.first, self.second = Storage(url), Storage(url)
        self.addCleanup(self.first.close)
        self.addCleanup(self.second.close)
        with self.first.transaction():
            self.first.execute('DELETE FROM worker_lease')

    def call(self, store, method, *args):
        with store.transaction():
            return getattr(store, method)(*args)

    def test_live_lease_is_exclusive_and_can_release(self):
        self.assertTrue(self.call(self.first, 'acquire_lease', 'a', 60))
        self.assertFalse(self.call(self.second, 'acquire_lease', 'b', 60))
        self.assertFalse(self.call(self.second, 'renew_lease', 'b', 60))
        self.call(self.second, 'release_lease', 'b')
        self.assertFalse(self.call(self.second, 'acquire_lease', 'b', 60))
        self.first.lease_owner = 'a'
        self.assertTrue(self.call(self.first, 'renew_lease', 'a', 60))
        self.call(self.first, 'release_lease', 'a')
        self.assertTrue(self.call(self.second, 'acquire_lease', 'b', 60))
        with self.assertRaises(LeaseLost):
            self.call(self.first, 'stats')

    def test_owner_can_take_over_after_expiry_but_previous_owner_is_fenced(self):
        self.assertTrue(self.call(self.first, 'acquire_lease', 'a', 0))
        self.assertFalse(self.call(self.first, 'renew_lease', 'a', 60))
        self.assertTrue(self.call(self.second, 'acquire_lease', 'b', 60))
        self.first.lease_owner = 'a'
        with self.assertRaises(LeaseLost):
            self.call(self.first, 'started', user(771))
        self.second.lease_owner = 'b'
        self.assertTrue(self.call(self.second, 'renew_lease', 'b', 60))


class WakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Storage(folder.name + '/test.db')
        self.addCleanup(self.store.close)
        self.addCleanup(setattr, bot, 'manual_wake', None)
        self.addCleanup(setattr, bot, 'rotation_wake', None)
        bot.store = self.store
        bot.rotation_wake, bot.manual_wake = asyncio.Event(), asyncio.Event()

    async def test_idle_queues_do_no_repeated_reads_and_confirmed_campaign_wakes(self):
        self.store.started(user(18))
        telegram = SimpleNamespace(send_message=AsyncMock())
        original = bot.dbcall
        with patch.object(bot, 'dbcall', AsyncMock(wraps=original)) as calls:
            tasks = [asyncio.create_task(bot.rotation_worker(telegram)),
                     asyncio.create_task(bot.worker(telegram))]
            try:
                await asyncio.sleep(1.10)
                self.assertCountEqual([c.args[0] for c in calls.await_args_list],
                                      ['next_rotation', 'next_delivery'])
                await bot.dbcall('campaign', 'test')
                await asyncio.sleep(0.15)
                telegram.send_message.assert_awaited_once_with(18, 'test')
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_queue_respects_future_timestamp_and_wakes_for_enrollment(self):
        self.store.started(user(17))
        self.store.enable_redirect()
        self.store.execute("UPDATE rotations SET due_at=? WHERE user_id=17",
                           (int(time.time()) + 3600,))
        self.store.db.commit()
        telegram = SimpleNamespace(send_message=AsyncMock())
        task = asyncio.create_task(bot.rotation_worker(telegram))
        try:
            await asyncio.sleep(0.1)
            telegram.send_message.assert_not_called()
            await bot.dbcall('started', user(18))
            await asyncio.sleep(0.15)
            telegram.send_message.assert_awaited_once()
            self.assertEqual(telegram.send_message.await_args.args[0], 18)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_expired_worker_cannot_start_telegram_requests(self):
        call = AsyncMock()
        with patch.object(bot, 'lease_deadline', time.monotonic() - 1):
            with self.assertRaises(LeaseLost):
                await bot.require_live_lease(call, None, None)
        call.assert_not_called()


class FinalCTATests(unittest.TestCase):
    def test_cta_completion_does_not_repeat_on_start_but_admin_can_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Storage(directory + '/db')
            try:
                store.set('rotation_screenshot_batch', 'test')
                with store.transaction():
                    store.execute("INSERT INTO rotation_screenshots VALUES ('test',0,'photo.jpg',?)", (b'x',))
                    store.execute("INSERT INTO rotation_screenshots VALUES ('test',1,'cta.jpg',?)", (b'x',))
                person = user(771)
                store.started(person)
                campaign = store.enable_redirect()
                self.assertTrue(store.claim_rotation(campaign, 771, 0))
                store.finish_rotation(campaign, 771, 0, 'sent')
                next_post = store.next_rotation(include_future=True)
                self.assertEqual(next_post['step'], 1)
                self.assertTrue(store.claim_rotation(campaign, 771, 1, now=next_post['due_at']))
                store.finish_rotation(campaign, 771, 1, 'sent')
                self.assertIsNone(store.next_rotation(include_future=True))
                store.started(person)
                self.assertIsNone(store.next_rotation(include_future=True))
                store.enable_redirect(restart=True)
                self.assertEqual(store.next_rotation()['step'], 0)
            finally:
                store.close()


class RolloutTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_keeps_a_paused_campaign_off_and_releases_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Storage(directory + '/db')
            store.started(user(25))
            store.enable_redirect()
            store.reverse()
            session = SimpleNamespace(middleware=lambda _middleware: None, close=AsyncMock())
            telegram = SimpleNamespace(session=session, set_my_commands=AsyncMock(),
                                       set_chat_menu_button=AsyncMock(), send_photo=AsyncMock())
            legacy = SimpleNamespace(close=AsyncMock())

            async def poll(*_args, **_kwargs):
                self.assertEqual(await bot.dbcall('get', 'mode'), 'normal')
                self.assertIsNone(await bot.dbcall('next_rotation'))
                self.assertIsNotNone(store.lease_owner)

            old = (bot.store, bot.lease_deadline, bot.lease_refresh, bot.rotation_wake, bot.manual_wake)
            try:
                with patch.dict(os.environ, BOT_TOKEN='test', DATABASE_URL='test'), \
                     patch.object(bot, 'ADMIN_ID', 99), patch.object(bot, 'Storage', return_value=store), \
                     patch.object(bot, 'Bot', return_value=telegram), \
                     patch.object(bot.dp, 'start_polling', side_effect=poll), \
                     patch.object(bot, 'acquire_worker_lease', return_value=legacy), \
                     patch.object(asyncio.get_running_loop(), 'add_signal_handler'):
                    await bot.main()
                legacy.close.assert_awaited_once()
                telegram.send_photo.assert_not_awaited()
                with Storage(directory + '/db').db as verify:
                    self.assertEqual(verify.execute('SELECT COUNT(*) FROM worker_lease').fetchone()[0], 0)
                    self.assertEqual(verify.execute("SELECT COUNT(*) FROM rotations WHERE status='pending'").fetchone()[0], 0)
                verify.close()
            finally:
                bot.store, bot.lease_deadline, bot.lease_refresh, bot.rotation_wake, bot.manual_wake = old
