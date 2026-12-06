import asyncio
import logging
import os
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, FSInputFile, BufferedInputFile, BotCommand, BotCommandScopeChat, BotCommandScopeDefault, MenuButtonCommands
from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError, TelegramBadRequest, TelegramNetworkError, TelegramAPIError
from aiogram import BaseMiddleware
from uuid import uuid4
from storage import LeaseLost, Storage, DEFAULT_MESSAGE, REVERSE_MESSAGE
from rotation import MESSAGES, ROTATION_INTERVAL_SECONDS, TESTIMONIAL_IMAGES, SCREENSHOT_ADMIN_URL, COMMUNITY_URL

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()
store = None
ADMIN_ID = int(os.getenv('ADMIN_ID', '0'))
composer = {}
user_locks = {}
screenshot_file_ids = {}
rotation_wake = None
manual_wake = None
lease_deadline = None
lease_refresh = None
update_tasks = set()
IDLE_RECHECK = 25 * 60
LEASE_TTL = 30 * 60


async def require_live_lease(make_request, bot, method):
    # Refuse fresh Telegram requests if the confirmed ownership window closed.
    if lease_deadline is not None and time.monotonic() >= lease_deadline:
        raise LeaseLost('Worker lease expired before Telegram request')
    return await make_request(bot, method)


async def wait_for_work(event, timeout):
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except asyncio.TimeoutError:
        pass


def delivery_lock(user_id):
    return user_locks.setdefault(user_id, asyncio.Lock())
REVERSE_IMAGE = Path(__file__).resolve().parent / 'assets' / 'drew_fx_bull.png'


async def dbcall(method, *args):
    def run():
        with store.transaction():
            return getattr(store, method)(*args)
    result = await asyncio.to_thread(run)
    if method in {'started', 'enable_redirect', 'reverse', 'deactivate', 'set'} and rotation_wake:
        rotation_wake.set()
    if method in {'campaign', 'confirm_draft', 'deactivate', 'reverse'} and manual_wake:
        manual_wake.set()
    return result


class DeduplicateUpdates(BaseMiddleware):
    async def __call__(self, handler, event, data):
        task = asyncio.current_task()
        update_tasks.add(task)
        try:
            if not await dbcall('claim_update', event.update_id):
                logging.info('Ignored replayed Telegram update %s', event.update_id)
                return
            try:
                return await handler(event, data)
            except Exception:
                await dbcall('release_update', event.update_id)
                raise
        finally:
            update_tasks.discard(task)


class TrackUsers(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, 'from_user', None)
        chat = getattr(event, 'chat', None) or getattr(getattr(event, 'message', None), 'chat', None)
        if user and chat and chat.type == 'private':
            await dbcall('save_user', user)
        return await handler(event, data)


def confirmation(action, label='Confirm'):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data=action),
        InlineKeyboardButton(text='Cancel', callback_data='cancel')]])


def community_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text='Join DREW FX Community', url='https://t.me/DrewFXHub')]])


def rotation_keyboard(index):
    _, label, url = MESSAGES[index]
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, url=url)
    ]])


ADMIN_BUTTON_ACTIONS = {
    'REDIRECT': 'redirect',
    'REVERSE': 'reverse',
    'Preview All 5 Messages': 'preview',  # old keyboards still work
    'Preview Rotation': 'preview',
    'Users & Stats': 'stats',
}


def admin_keyboard():
    """Persistent Telegram reply keyboard shown beneath the admin's chat input.

    Admin authentication happens in handlers, not in the keyboard itself.
    Never attach this keyboard to a subscriber message.
    """
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text='REDIRECT'), KeyboardButton(text='REVERSE')],
            [KeyboardButton(text='Preview Rotation')],
            [KeyboardButton(text='Users & Stats')],
        ],
        resize_keyboard=True,
        is_persistent=True,
        one_time_keyboard=False,
        input_field_placeholder='DREW FX admin controls',
    )


def admin(message):
    return message.chat.type == 'private' and message.from_user and message.from_user.id == ADMIN_ID


@dp.message(CommandStart())
async def start(message: Message):
    if message.chat.type != 'private' or not message.from_user:
        return
    composer.pop(message.chat.id, None)
    async with delivery_lock(message.from_user.id):
        if not await dbcall('claim_start', message.from_user.id):
            logging.info('Ignored rapid repeated start request')
            return
        await dbcall('started', message.from_user, ADMIN_ID)
        if admin(message):
            await message.answer(
                '🛠 DREW FX admin controls are ready below. '
                'Use /broadcast or /editredirect for additional tools.',
                reply_markup=admin_keyboard())
            return
        if await dbcall('get', 'mode', 'normal') == 'redirect':
            # The rotation worker sends the first post once. Do not send a
            # second copy of that post in the /start handler.
            await message.answer(
                '📈 DREW FX updates are active. New posts arrive every one hour. '
                'Tap below to explore the community.',
                reply_markup=community_keyboard())
        else:
            await message.answer(DEFAULT_MESSAGE, reply_markup=community_keyboard())


@dp.message(Command('admin', 'redirect', 'reverse', 'preview', 'broadcast', 'editredirect', 'send', 'cancel', 'help', 'id'))
async def commands(message: Message):
    command = message.text.split()[0].split('@')[0].lower()
    if command == '/id':
        await message.answer(f'Your Telegram user ID: {message.from_user.id}')
        return
    if command == '/help':
        if admin(message):
            await message.answer(
                'Use the four admin buttons beneath the chat input. '
                '/broadcast creates a manual broadcast; /editredirect edits '
                'the first rotation message; /send MESSAGE broadcasts text '
                'with confirmation; /cancel closes editing.',
                reply_markup=admin_keyboard())
        else:
            await message.answer('Use /start to open the bot. /stop opts out of broadcasts.')
        return
    if not admin(message):
        await message.answer(f'Administrator only. Your Telegram user ID is {message.from_user.id}. If you own this bot, set ADMIN_ID to this number in Render, then redeploy.')
        return
    if command == '/send':
        text = message.text.partition(' ')[2].strip()
        if not text:
            await message.answer('Usage: /send MESSAGE')
            return
        await draft(message, text=text)
    else:
        await action(message, {'editredirect': 'set_redirect'}.get(command[1:], command[1:]))


async def show_admin_panel(message):
    # Reply keyboards cannot be attached by editing an old bot message.
    # Retire the old inline-only panel once, then send the new bottom keyboard.
    async with delivery_lock(ADMIN_ID):
        old_panel = await dbcall('get', 'admin_panel_message')
        if old_panel:
            try:
                await message.bot.edit_message_reply_markup(
                    chat_id=message.chat.id,
                    message_id=int(old_panel),
                    reply_markup=None)
            except TelegramAPIError:
                logging.info('Old inline admin panel was already removed')
            await dbcall('set', 'admin_panel_message', '')
        await message.answer(
            '🛠 DREW FX admin controls are available beneath the message field. '
            'Use /broadcast or /editredirect for other admin tools.',
            reply_markup=admin_keyboard())


async def admin_response(message, text, edit=False, **kwargs):
    if not edit:
        return await message.answer(text, **kwargs)
    try:
        return await message.edit_text(text, **kwargs)
    except TelegramBadRequest as error:
        if 'message is not modified' not in str(error).lower():
            raise


async def action(message, name, edit=False, from_keyboard=False):
    if name == 'redirect':
        batch, count = await dbcall('rotation_source')
        if batch and not count:
            await admin_response(message, 'No screenshots are ready. Rotation was not restarted.', edit=edit)
            return
        composer.pop(message.chat.id, None)
        if edit or from_keyboard:
            # Admin keyboard tap and legacy inline button both start immediately.
            # The admin gets the same stage-zero message immediately; everyone
            # else is picked up by the persistent worker.
            campaign = await dbcall('enable_redirect', ADMIN_ID, True)
            first_result = await deliver_admin_first(message.bot)
            await admin_response(message,
                f'✅ Rotation #{campaign} started at message 1. '
                f'Admin first-message delivery: {first_result}. '
                'Active subscribers are queued now; remaining stages follow '
                'at one-hour intervals. REVERSE stops the rotation.',
                edit=edit, reply_markup=None)
        else:
            await admin_response(message,
                'Start or RESTART the DREW FX rotation from post 1? '
                'The admin receives message 1 immediately and all other active '
                'users are queued immediately. If already running, this restarts '
                'the schedule for everyone.',
                reply_markup=confirmation('confirm_redirect', 'Start rotation'))
    elif name == 'reverse':
        composer.pop(message.chat.id, None)
        await dbcall('reverse')
        await admin_response(message, 'Normal mode restored. The one-hour forex rotation is stopped; previously sent posts remain. Manual broadcasts are unaffected.', edit=edit)
    elif name in ('broadcast', 'set_redirect'):
        if name == 'set_redirect' and (await dbcall('rotation_source'))[0]:
            await admin_response(message, 'Screenshot rotation does not use a custom first message.', edit=edit)
            return
        composer[message.chat.id] = name
        await admin_response(message, 'Send the text, photo, video or other single message to use. /cancel to cancel.' +
                             (' It will be broadcast to saved users.' if name == 'broadcast' else ' It will replace the first rotation message after the next REVERSE → REDIRECT. Other rotation posts remain in English.'), edit=edit)
    elif name == 'preview':
        composer.pop(message.chat.id, None)
        if edit:
            await admin_response(message, 'Sending a private rotation preview to the admin now. Subscriber schedules are unchanged.', edit=True, reply_markup=None)
        await preview_rotation(message)
    elif name == 'stats':
        await admin_response(message, await dbcall('stats'), edit=edit, reply_markup=None)
    elif name == 'cancel':
        composer.pop(message.chat.id, None)
        await dbcall('set', 'draft', '')
        await admin_response(message, 'Composer cancelled.', edit=edit, reply_markup=None)
    elif name == 'admin':
        await show_admin_panel(message)
    else:
        logging.info('Ignored unknown admin action')


@dp.callback_query()
async def callback(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID or not query.message or query.message.chat.type != 'private':
        await query.answer('Administrator only.', show_alert=True)
        return
    await query.answer()
    if query.data == 'confirm_redirect':
        campaign = await dbcall('enable_redirect', ADMIN_ID, True)
        first_result = await deliver_admin_first(query.message.bot)
        await admin_response(query.message,
            f'✅ Rotation #{campaign} started at message 1. '
            f'Admin first-message delivery: {first_result}. '
            'Active users are queued now; subsequent stages are one hour apart.',
            edit=True, reply_markup=None)
    elif query.data and query.data.startswith('send_draft:'):
        campaign = await dbcall('confirm_draft', query.data.split(':', 1)[1], ADMIN_ID)
        if campaign is None:
            await query.message.answer('This preview has expired. Compose a new message.')
            return
        await admin_response(query.message, f'Broadcast #{campaign} queued.', edit=True, reply_markup=None)
    else:
        await action(query.message, query.data, edit=True)


@dp.message(Command('stop'))
async def stop(message: Message):
    if message.chat.type == 'private':
        await dbcall('save_user', message.from_user)
        await dbcall('deactivate', message.chat.id)
        await message.answer('Broadcasts stopped. /start opts in again.')


@dp.message()
async def compose(message: Message):
    if message.chat.type != 'private' or not message.from_user:
        return
    if not admin(message):
        await dbcall('save_user', message.from_user)
        return
    # Handle the four persistent keyboard labels before any pending composer.
    # This prevents e.g. REDIRECT from being mistaken for broadcast text.
    if message.text and message.text.strip() in ADMIN_BUTTON_ACTIONS:
        await action(message, ADMIN_BUTTON_ACTIONS[message.text.strip()],
                     from_keyboard=True)
        return
    mode = composer.pop(message.chat.id, None)
    if not mode:
        return
    if message.media_group_id:
        composer[message.chat.id] = mode
        await message.answer('Please send one message or one photo, rather than an album.')
        return
    # Preview verifies that Telegram can copy this content before queueing it.
    try:
        preview = await message.bot.copy_message(message.chat.id, message.chat.id, message.message_id)
    except TelegramBadRequest:
        composer[message.chat.id] = mode
        await message.answer('This message cannot be copied. Send text, a photo or a video.')
        return
    if mode == 'set_redirect':
        await dbcall('set', 'redirect_chat', message.chat.id)
        await dbcall('set', 'redirect_message', preview.message_id)
        await message.answer('Redirect message saved for the next activation. If redirect is already enabled, use REVERSE first, then REDIRECT.', reply_markup=None)
    else:
        await draft(message, source_chat=message.chat.id, source_message=preview.message_id)


async def draft(message, text=None, source_chat=None, source_message=None):
    import json
    nonce = uuid4().hex[:16]
    await dbcall('set', 'draft', json.dumps({'nonce': nonce, 'text': text, 'chat': source_chat, 'message': source_message}))
    if text:
        await message.answer(text)
    await message.answer('Preview ready. Send this message to active saved users?',
                         reply_markup=confirmation('send_draft:' + nonce, 'Send broadcast'))


async def send_payload(bot, row):
    if row['source_chat'] is not None:
        await bot.copy_message(row['user_id'], row['source_chat'], row['source_message'])
    elif row['text'] == REVERSE_MESSAGE:
        keyboard = community_keyboard()
        text = REVERSE_MESSAGE.format(name=row['first_name'] or 'Friend')
        if REVERSE_IMAGE.is_file():
            await bot.send_photo(row['user_id'], FSInputFile(REVERSE_IMAGE), caption=text, reply_markup=keyboard)
        else:
            await bot.send_message(row['user_id'], text, reply_markup=keyboard)
    else:
        await bot.send_message(row['user_id'], row['text'])


class ScreenshotUnavailable(Exception):
    """A configured screenshot is unavailable; never substitute a text post."""


def screenshot_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='Message Admin', url=SCREENSHOT_ADMIN_URL),
        InlineKeyboardButton(text='Join Channel', url=COMMUNITY_URL),
    ]])


async def send_screenshot(bot, user_id, batch, position):
    key = batch, position
    file_id = screenshot_file_ids.get(key)
    if file_id:
        return await bot.send_photo(chat_id=user_id, photo=file_id,
                                    reply_markup=screenshot_keyboard())
    source = await dbcall('rotation_photo', batch, position)
    if source is None:
        raise ScreenshotUnavailable(f'Missing rotation screenshot at position {position}')
    filename, payload = source
    message = await bot.send_photo(chat_id=user_id,
                                   photo=BufferedInputFile(payload, filename=filename),
                                   reply_markup=screenshot_keyboard())
    if message.photo:
        screenshot_file_ids[key] = message.photo[-1].file_id
    return message


async def send_rotation_payload(bot, row, source=None):
    """Configured screenshot batches send only photos, with no text fallback."""
    batch, count = source if source is not None else await dbcall('rotation_source')
    if batch:
        if not count:
            raise ScreenshotUnavailable('No screenshots in the active rotation batch')
        return await send_screenshot(bot, row['user_id'], batch, row['step'] % count)
    step = row['step']
    text, _label, _url = MESSAGES[step]
    if step == 0:
        # Preserve the admin's optional custom first redirect message.
        source_chat = await dbcall('get', 'redirect_chat')
        source_message = await dbcall('get', 'redirect_message')
        if source_chat and source_message:
            try:
                await bot.copy_message(row['user_id'], int(source_chat), int(source_message))
                return
            except TelegramBadRequest:
                # The old source message may have been deleted by the admin.
                logging.warning('Custom first post unavailable; sending built-in introduction.')
    if step in TESTIMONIAL_IMAGES:
        # The original screenshots are stored in GitHub under assets/ and are
        # shipped with the bot. Send a single Telegram photo + English caption,
        # rather than separate photo and text messages.
        photo_path = Path(__file__).resolve().parent / 'assets' / TESTIMONIAL_IMAGES[step]
        if photo_path.is_file():
            await bot.send_photo(
                chat_id=row['user_id'],
                photo=FSInputFile(photo_path),
                caption=text,
                reply_markup=rotation_keyboard(step),
            )
            return
        logging.error('Testimonial image not found: %s; sending caption alone', photo_path)
    await bot.send_message(row['user_id'], text, reply_markup=rotation_keyboard(step))


async def preview_rotation(message):
    """Admin-only diagnostic preview; does not mutate anyone's schedule."""
    source = await dbcall('rotation_source')
    _batch, count = source
    if not count:
        await message.answer('No screenshots are ready to preview.')
        return
    await message.answer(f'🔎 ADMIN PREVIEW: {count} rotation posts follow. '
                         'This preview is private and does not restart the campaign.')
    succeeded = 0
    for step in range(count):
        row = {'user_id': ADMIN_ID, 'step': step}
        if _batch and step:
            await asyncio.sleep(1)
        try:
            try:
                await send_rotation_payload(message.bot, row, source)
            except TelegramRetryAfter as error:
                if not _batch or error.retry_after > 60:
                    raise
                await asyncio.sleep(error.retry_after + 1)
                await send_rotation_payload(message.bot, row, source)
        except TelegramRetryAfter:
            await message.answer(f'⚠️ Preview step {step + 1} rate-limited. '
                                 f'Retry the preview later.')
            break
        except (TelegramAPIError, ScreenshotUnavailable) as error:
            logging.exception('Admin preview failed for stage %s', step)
            await message.answer(f'⚠️ Preview step {step + 1} failed: '
                                 f'{type(error).__name__}. Check Render logs.')
        else:
            succeeded += 1
    await message.answer(f'Preview complete: {succeeded}/{count} messages sent. '
                         'Subscriber schedules were not changed.')


async def deliver_rotation_row(bot, row):
    """One claimed delivery; admin fast path and background worker share this."""
    async with delivery_lock(row['user_id']):
        if not await dbcall('claim_rotation', row['campaign'], row['user_id'], row['step']):
            return 'already claimed by worker'
        try:
            await send_rotation_payload(bot, row)
        except TelegramRetryAfter as error:
            await dbcall('finish_rotation', row['campaign'], row['user_id'],
                         row['step'], 'pending', float(error.retry_after) + 1)
            logging.warning('Rotation rate limit: campaign=%s step=%s',
                            row['campaign'], row['step'])
            return 'rate-limited; retry scheduled'
        except TelegramForbiddenError:
            await dbcall('finish_rotation', row['campaign'], row['user_id'],
                         row['step'], 'blocked')
            logging.warning('Rotation recipient blocked bot: campaign=%s step=%s',
                            row['campaign'], row['step'])
            return 'blocked by Telegram'
        except (TelegramBadRequest, ScreenshotUnavailable) as error:
            logging.warning('Rotation permanent failure: campaign=%s step=%s error=%s',
                            row['campaign'], row['step'], type(error).__name__)
            await dbcall('finish_rotation', row['campaign'], row['user_id'],
                         row['step'], 'failed')
            return 'delivery failed; check logs'
        except (TelegramNetworkError, OSError):
            logging.warning('Uncertain rotation delivery: campaign=%s step=%s',
                            row['campaign'], row['step'])
            # A timeout can occur after Telegram accepts the message.
            # Advance rather than risk duplicated posts to a subscriber.
            await dbcall('finish_rotation', row['campaign'], row['user_id'],
                         row['step'], 'sent')
            return 'unconfirmed network response'
        else:
            await dbcall('finish_rotation', row['campaign'], row['user_id'],
                         row['step'], 'sent')
            logging.info('Rotation delivered: campaign=%s step=%s',
                         row['campaign'], row['step'] + 1)
            return 'sent'


async def deliver_admin_first(bot):
    row = await dbcall('rotation_for_user', ADMIN_ID)
    if row is None:
        return 'already in progress or not registered'
    return await deliver_rotation_row(bot, row)


async def rotation_worker(bot):
    """Independent persistent per-user scheduler, 1 hour between deliveries."""
    while True:
        try:
            if rotation_wake is not None:
                rotation_wake.clear()
            row = await dbcall('next_rotation', None, True)
            delay = row['due_at'] - time.time() if row else None
            if delay is None or delay > 0:
                if rotation_wake is None:
                    await asyncio.sleep(min(delay, 0.5) if delay is not None else 0.5)
                else:
                    await wait_for_work(rotation_wake, delay)
                continue
            await deliver_rotation_row(bot, row)
            await asyncio.sleep(0.1)
        except LeaseLost:
            raise
        except Exception:
            logging.exception('Rotation worker error')
            await asyncio.sleep(5)


async def worker(bot):
    while True:
        try:
            if manual_wake is not None:
                manual_wake.clear()
            row = await dbcall('next_delivery')
            if not row:
                if manual_wake is None:
                    await asyncio.sleep(1)
                else:
                    await manual_wake.wait()
                continue
            async with delivery_lock(row['user_id']):
                if not await dbcall('claim_delivery', row['id'], row['user_id']):
                    continue
                try:
                    await send_payload(bot, row)
                except TelegramRetryAfter as error:
                    await dbcall('finish', row['id'], row['user_id'], 'pending')
                    await asyncio.sleep(error.retry_after + 1)
                except TelegramForbiddenError:
                    await dbcall('finish', row['id'], row['user_id'], 'blocked')
                except TelegramBadRequest:
                    logging.warning('Permanent delivery failure for campaign %s', row['id'])
                    await dbcall('finish', row['id'], row['user_id'], 'failed')
                except (TelegramNetworkError, OSError):
                    await dbcall('finish', row['id'], row['user_id'], 'pending')
                    await asyncio.sleep(5)
                else:
                    await dbcall('finish', row['id'], row['user_id'], 'sent')
            await asyncio.sleep(0.1)
        except LeaseLost:
            raise
        except Exception:
            # An uncertain send/commit remains 'sending' for restart recovery,
            # rather than repeatedly sending the same post in a tight loop.
            logging.exception('Delivery worker error')
            await asyncio.sleep(5)


async def acquire_worker_lease(database_url, stop_event):
    """Use a separate PostgreSQL session to serialize Render rollouts."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    connection = conninfo_to_dict(database_url)
    # Neon transaction pooling cannot retain session advisory locks.
    connection['host'] = connection.get('host', '').replace('-pooler.', '.')
    connection.update(sslmode='require', connect_timeout='15')
    conn = await psycopg.AsyncConnection.connect(**connection, autocommit=True)
    try:
        while not stop_event.is_set():
            cursor = await conn.execute('SELECT pg_try_advisory_lock(8860598557)')
            if (await cursor.fetchone())[0]:
                logging.info('Exclusive bot worker lease acquired.')
                return conn
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
        raise asyncio.CancelledError
    except BaseException:
        await conn.close()
        raise


async def acquire_durable_lease(owner, stop_event):
    global lease_deadline, lease_refresh
    while not stop_event.is_set():
        began = time.monotonic()
        if await dbcall('acquire_lease', owner, LEASE_TTL):
            # Infer a conservative local deadline from when the request started.
            lease_deadline = began + LEASE_TTL - 5
            lease_refresh = began + IDLE_RECHECK
            store.lease_owner = owner
            logging.info('Exclusive durable worker lease acquired.')
            return
        await wait_for_work(stop_event, 10)
    raise asyncio.CancelledError


async def watch_lease(owner):
    global lease_deadline, lease_refresh
    while True:
        await asyncio.sleep(max(0, lease_refresh - time.monotonic()))
        began = time.monotonic()
        try:
            if not await dbcall('renew_lease', owner, LEASE_TTL):
                raise LeaseLost('Unable to renew exclusive worker lease')
        except LeaseLost:
            raise
        except Exception:
            if time.monotonic() + 10 >= lease_deadline:
                raise
            logging.warning('Worker lease refresh failed; retrying in 10 seconds.')
            lease_refresh = time.monotonic() + 10
        else:
            lease_deadline = began + LEASE_TTL - 5
            lease_refresh = began + IDLE_RECHECK
            # A shared maintenance wake catches out-of-process changes without
            # giving the two queues separate idle database polling clocks.
            rotation_wake.set()
            manual_wake.set()


async def main():
    global store, rotation_wake, manual_wake
    token = os.getenv('BOT_TOKEN')
    if not token or ADMIN_ID <= 0:
        raise RuntimeError('Set BOT_TOKEN and ADMIN_ID (your numeric Telegram user ID)')
    database_url = os.getenv('DATABASE_URL')
    if not database_url:
        raise RuntimeError('Set DATABASE_URL to the Neon PostgreSQL connection string')
    store = await asyncio.to_thread(Storage, database_url)
    logging.info('Neon database initialized; user registry and queue ready.')
    dp.update.outer_middleware(DeduplicateUpdates())
    dp.message.outer_middleware(TrackUsers())
    dp.callback_query.outer_middleware(TrackUsers())
    if not REVERSE_IMAGE.is_file():
        logging.warning('Upload assets/drew_fx_bull.png to include the reverse broadcast image; sending text until available.')
    for step, filename in TESTIMONIAL_IMAGES.items():
        path = Path(__file__).resolve().parent / 'assets' / filename
        if not path.is_file():
            logging.error('Rotation step %s will use text fallback: missing %s', step, path)
    bot = Bot(token=token)
    bot.session.middleware(require_live_lease)
    await bot.set_my_commands([BotCommand(command='start', description='Open Drew FX'),
                               BotCommand(command='help', description='Help'),
                               BotCommand(command='stop', description='Stop broadcasts')], scope=BotCommandScopeDefault())
    await bot.set_my_commands([BotCommand(command='admin', description='Show admin keyboard'),
                               BotCommand(command='start', description='Open bot'),
                               BotCommand(command='preview', description='Preview all rotation messages'),
                               BotCommand(command='broadcast', description='Compose a broadcast'),
                               BotCommand(command='editredirect', description='Edit first rotation message'),
                               BotCommand(command='cancel', description='Cancel composer')], scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    await bot.set_chat_menu_button(chat_id=ADMIN_ID, menu_button=MenuButtonCommands())
    logging.info('Admin-only command menu configured.')
    import signal
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)
    rotation_wake, manual_wake = asyncio.Event(), asyncio.Event()
    owner = uuid4().hex
    tasks = []
    # Only wait on the legacy advisory lock during the first rollout, so this
    # version cannot overlap the old (advisory-lock-only) worker. Never keep
    # an advisory-lock session open while idle on Neon.
    try:
        legacy = await acquire_worker_lease(database_url, stop_event)
        retrying = False
        try:
            if await dbcall('get', 'durable_worker_enabled') != '1':
                await acquire_durable_lease(owner, stop_event)
                await dbcall('set', 'durable_worker_enabled', '1')
            else:
                retrying = True
        finally:
            await legacy.close()
        if retrying:
            await acquire_durable_lease(owner, stop_event)

        await dbcall('recover_deliveries')
        task = asyncio.create_task(worker(bot))
        rotation_task = asyncio.create_task(rotation_worker(bot))
        polling = asyncio.create_task(dp.start_polling(bot, handle_signals=False, close_bot_session=False))
        shutdown = asyncio.create_task(stop_event.wait())
        heartbeat = asyncio.create_task(watch_lease(owner))
        tasks = [task, rotation_task, polling, shutdown, heartbeat]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for finished in done:
            if finished is not shutdown:
                finished.result()
    finally:
        # Stop intake and new claims before releasing ownership.
        for running in tasks:
            running.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        active_updates = list(update_tasks)
        for active in active_updates:
            active.cancel()
        await asyncio.gather(*active_updates, return_exceptions=True)
        try:
            # Keep the transaction fence enabled for any executor work that
            # outlived cancellation. It must not run as an unowned worker.
            if store.lease_owner == owner:
                await dbcall('release_lease', owner)
        except LeaseLost:
            logging.info('Worker lease already expired during shutdown.')
        finally:
            await asyncio.to_thread(store.close)
            await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())



