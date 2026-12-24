"""
Telegram <-> VK Bridge Bot (мультипарный, с надёжной доставкой)

Возможности:
- Несколько пар чатов ВК <-> Telegram одновременно.
- Управление парами из Telegram и VK; права задаются списками администраторов.
- Надёжная пересылка: каждое сообщение сначала сохраняется в устойчивую очередь на диске
  (persist-first) и удаляется из неё только после успешной доставки.
  При ошибках/простое API сообщения повторяются с экспоненциальной задержкой,
  при перезапуске бота недоставленные сообщения подхватываются из очереди.
- Пересылка текста, фото, документов, видео, аудио/голосовых, стикеров, ссылок.
"""

import asyncio
import io
import logging
import os
import time
from typing import Optional, Set

import aiohttp
from aiogram import Bot, Dispatcher, types, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from vk_api import VkApi
from vk_api.longpoll import VkLongPoll, VkEventType
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.upload import VkUpload
from vk_api.utils import get_random_id

from config import Config
from storage import ChatStore, PairingTokenStore, QueueStore
from warhammer import ATTACK_PATTERN, roll_attack_text

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

MAX_FILE_SIZE_TG = 50 * 1024 * 1024  # лимит Bot API на скачивание/загрузку
MAX_MESSAGE_LENGTH_TG = 4096
PAIR_TOKEN_TTL_SECONDS = 30 * 60
TELEGRAM_MEDIA_GROUP_DELAY_SECONDS = 1


def _split_telegram_text(text: str) -> list:
    """Разбить текст на части, не превышающие лимит Telegram в UTF-16 единицах."""
    chunks = []
    while text:
        units = 0
        end = 0
        for end, char in enumerate(text, start=1):
            char_units = 2 if ord(char) > 0xFFFF else 1
            if units + char_units > MAX_MESSAGE_LENGTH_TG:
                end -= 1
                break
            units += char_units
        else:
            end = len(text)

        if end < len(text):
            boundary = max(text.rfind('\n', 0, end), text.rfind(' ', 0, end))
            if boundary > 0:
                end = boundary + 1

        chunks.append(text[:end])
        text = text[end:]
    return chunks


class BridgeBot:
    def __init__(self, config: Config):
        self.config = config

        # Хранилища (persist на диск)
        self.chats = ChatStore(config.CHAT_MAPPINGS_FILE)
        self.queue = QueueStore(config.QUEUE_DIR)
        self.pair_tokens = PairingTokenStore()

        # Telegram
        telegram_session = AiohttpSession(proxy=config.TELEGRAM_PROXY or None)
        self.tg_bot = Bot(token=config.TELEGRAM_BOT_TOKEN, session=telegram_session)
        self.tg_dp = Dispatcher()

        # VK (синхронный vk_api — вызываем через to_thread)
        self.vk_session = VkApi(token=config.VK_TOKEN)
        self.vk = self.vk_session.get_api()
        self.vk_upload = VkUpload(self.vk_session)
        if config.VK_GROUP_ID:
            self.vk_longpoll = VkBotLongPoll(
                self.vk_session, group_id=config.VK_GROUP_ID)
            logger.info("Используется VK Bot Long Poll сообщества %s", config.VK_GROUP_ID)
        else:
            self.vk_longpoll = VkLongPoll(self.vk_session)
            logger.info("Используется пользовательский VK Long Poll")

        self.http_session: Optional[aiohttp.ClientSession] = None

        # Дедупликация (id уже обработанных входящих сообщений)
        self._seen_tg: Set[str] = set()
        self._seen_vk: Set[str] = set()
        self._seen_order = []  # для усечения
        self._tg_media_groups = {}
        self._tg_media_group_tasks = {}

        self._register_handlers()

    # ==================== Утилиты ====================

    def _remember(self, store: Set[str], order: list, key: str, maxlen: int = 5000) -> bool:
        """True, если ключ новый. Ограничивает размер множества."""
        if key in store:
            return False
        store.add(key)
        order.append(key)
        if len(order) > maxlen:
            for old in order[:maxlen // 2]:
                store.discard(old)
            del order[:maxlen // 2]
        return True

    def _is_admin(self, user_id: int) -> bool:
        return user_id in self.config.ADMIN_USER_IDS

    def _is_vk_admin(self, user_id: int) -> bool:
        return user_id in self.config.VK_ADMIN_USER_IDS


    # ==================== Запуск ====================

    async def start(self):
        self.http_session = aiohttp.ClientSession()
        logger.info(f"Загружено пар чатов: {len(self.chats.list_mappings())}, "
                    f"в очереди на доставку: {self.queue.stats()['pending']}")
        await asyncio.gather(
            self._run_telegram(),
            self._run_vk_listener(),
            self._run_queue_worker(),
        )

    async def stop(self):
        if self.http_session:
            await self.http_session.close()
        await self.tg_bot.session.close()

    # ==================== ADMIN COMMANDS (Telegram) ====================

    def _register_handlers(self):
        dp = self.tg_dp
        dp.message.register(self.cmd_start, Command('start'))
        dp.message.register(self.cmd_help, Command('help'))
        dp.message.register(self.cmd_pairs, Command('pairs'))
        dp.message.register(self.cmd_pair, Command('pair'))
        dp.message.register(self.cmd_legacy_addpair, Command('addpair'))
        dp.message.register(self.cmd_legacy_addpair, Command('addpair-force'))
        dp.message.register(self.cmd_delpair, Command('delpair'))
        dp.message.register(self.cmd_status, Command('status'))
        dp.message.register(self.cmd_queue, Command('queue'))
        dp.message.register(self.cmd_delqueue, Command('delqueue'))
        dp.message.register(self.cmd_retry, Command('retry'))
        dp.message.register(self.cmd_roll, Command('roll'))
        dp.message.register(self.cmd_roll, F.text.regexp(ATTACK_PATTERN))
        # Пересылка: любые сообщения в привязанных чатах
        dp.message.register(self.handle_telegram_message,
                            F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP, ChatType.PRIVATE}))
        dp.edited_message.register(self.handle_telegram_edit,
                                   F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP, ChatType.PRIVATE}))

    async def cmd_start(self, message: types.Message):
        await self.cmd_help(message)

    async def cmd_help(self, message: types.Message):
        is_adm = self._is_admin(message.from_user.id) if message.from_user else False
        lines = [
            "🔗 TG↔VK Bridge. Бот пересылает сообщения между связанными чатами.",
            "",
            "Команды:",
            "Формат броска: 60А! 2+ rr1 c5+ 3+ rr0 c6+ 3+ rr-0",
            "rr1 — переброс единиц; rr0 — провалов; rr-0 — успешных; cN+ — крит на N+; ! — таблица бросков на попадание",
            "Пример простой атаки: 20А 3+ 3+ 2+ (или /roll 20А 3+ 3+ 2+)",
            "/pairs — список подключённых пар чатов",
        ]
        if is_adm:
            lines += [
                "/pair — создать одноразовый токен для привязки текущего Telegram-чата к беседе VK",
                "/delpair <tg_chat_id | vk_chat_id> — отвязать пару",
                "/status — состояние бота и очередь доставки",
                "/queue [страница] — просмотреть очередь доставки",
                "/delqueue <id> — удалить сообщение из очереди",
                "/retry — немедленно повторить все недоставленные сообщения",
            ]
        else:
            lines.append("(Управление парами доступно только администраторам)")
        await message.answer("\n".join(lines))

    async def cmd_roll(self, message: types.Message, command: CommandObject = None):
        text = command.args if command else message.text
        try:
            await message.answer(roll_attack_text(text or ''))
        except ValueError as error:
            await message.answer(str(error))

    async def cmd_pairs(self, message: types.Message):
        await message.answer(self._format_pairs(message.chat.id))

    def _format_pairs(self, active_tg_chat_id: Optional[int] = None) -> str:
        mappings = self.chats.list_mappings()
        if not mappings:
            return "Пары чатов не подключены."
        lines = ["📋 Подключённые пары:"]
        for i, mapping in enumerate(mappings, 1):
            active = ('🟢' if active_tg_chat_id == mapping['telegram_chat_id'] else '⚪️') \
                if active_tg_chat_id is not None else "•"
            lines.append(f"{active} {i}. «{mapping.get('name', '')}»\n"
                         f"   TG: {mapping['telegram_chat_id']} ↔ VK: {mapping['vk_chat_id']}")
        return "\n".join(lines)

    async def cmd_pair(self, message: types.Message):
        if not self._is_admin(message.from_user.id):
            await message.answer("⛔ Только для администраторов.")
            return
        if self.chats.find_by_tg(message.chat.id):
            await message.answer("Этот Telegram-чат уже сопряжён. Сначала удалите существующую пару.")
            return
        chat_name = message.chat.title or str(message.chat.id)
        token = self.pair_tokens.create(
            message.chat.id, chat_name, PAIR_TOKEN_TTL_SECONDS)
        await message.answer(
            f"Токен сопряжения: {token}\n"
            "Отправьте его отдельным сообщением в нужную беседу VK в течение 30 минут. "
            "Токен одноразовый.")

    async def cmd_legacy_addpair(self, message: types.Message):
        await message.answer("Прямая привязка по ID отключена. "
                             "Используйте /pair, затем отправьте выданный токен в беседу VK.")

    async def cmd_delpair(self, message: types.Message, command: CommandObject):
        if not self._is_admin(message.from_user.id):
            await message.answer("⛔ Только для администраторов.")
            return
        args = (command.args or '').split()
        if not args or not args[0].lstrip('-').isdigit():
            await message.answer("Формат: /delpair <tg_chat_id или vk_chat_id>")
            return
        v = int(args[0])
        ok, msg = await self.chats.remove(tg_chat_id=v, vk_chat_id=v)
        await message.answer(("✅ " if ok else "❌ ") + msg)

    async def cmd_status(self, message: types.Message):
        if not self._is_admin(message.from_user.id):
            await message.answer("⛔ Только для администраторов.")
            return
        st = self.queue.stats()
        lines = [
            "📊 Статус:",
            f"Пар чатов: {len(self.chats.list_mappings())}",
            f"Очередь доставки: {st['pending']}",
        ]
        if st.get('oldest'):
            age = int(time.time() - st['oldest'])
            lines.append(f"Старейшее в очереди: {age} сек.")
        await message.answer("\n".join(lines))

    async def cmd_queue(self, message: types.Message, command: CommandObject):
        if not self._is_admin(message.from_user.id):
            await message.answer("⛔ Только для администраторов.")
            return
        args = (command.args or '').split()
        if len(args) > 1 or (args and not args[0].isdigit()):
            await message.answer("Формат: /queue [номер страницы]")
            return
        page = int(args[0]) if args else 1
        await message.answer(self._format_queue_page(page))

    async def cmd_delqueue(self, message: types.Message, command: CommandObject):
        if not self._is_admin(message.from_user.id):
            await message.answer("⛔ Только для администраторов.")
            return
        args = (command.args or '').split()
        if len(args) != 1 or not self._is_valid_queue_id(args[0]):
            await message.answer("Формат: /delqueue <id сообщения>")
            return
        removed = await self._delete_queue_item(args[0])
        if removed:
            await message.answer(f"🗑 Сообщение {args[0]} удалено из очереди.")
        else:
            await message.answer(f"❌ Сообщение {args[0]} не найдено в очереди.")

    def _format_queue_page(self, page: int) -> str:
        items = self.queue.all_items()
        if not items:
            return "📭 Очередь доставки пуста."

        page_size = 10
        page_count = (len(items) + page_size - 1) // page_size
        if page < 1 or page > page_count:
            return f"Такой страницы нет. Всего страниц: {page_count}."

        directions = {'tg_to_vk': 'TG → VK', 'vk_to_tg': 'VK → TG'}
        start = (page - 1) * page_size
        lines = [
            f"📬 Очередь доставки: {len(items)}; страница {page}/{page_count}",
        ]
        for index, item in enumerate(items[start:start + page_size], start + 1):
            payload = item.get('payload') or {}
            text = ' '.join((payload.get('text') or '').split())
            if not text:
                text = "только вложения" if payload.get('attachments') else "без текста"
            if len(text) > 80:
                text = text[:79] + "…"

            pair_name = item.get('pair_name') or "без названия"
            if len(pair_name) > 40:
                pair_name = pair_name[:39] + "…"
            lines.append(
                f"{index}. ID {item['id']} | "
                f"{directions.get(item.get('direction'), item.get('direction', '?'))} | "
                f"попыток: {item.get('attempts', 0)}"
            )
            lines.append(f"   Пара: {pair_name}; {text}")
            error = ' '.join((item.get('last_error') or '').split())
            if error:
                lines.append(f"   Ошибка: {error[:100]}")

        if page < page_count:
            lines.append(f"Следующая страница: /queue {page + 1}")
        if page > 1:
            lines.append(f"Предыдущая страница: /queue {page - 1}")
        return "\n".join(lines)

    @staticmethod
    def _is_valid_queue_id(message_id: str) -> bool:
        return (
            len(message_id) == 12
            and all(char in '0123456789abcdefABCDEF' for char in message_id)
        )

    async def _delete_queue_item(self, message_id: str) -> bool:
        item = await self.queue.remove(message_id.lower())
        if item is None:
            return False
        self._cleanup_payload_files(item)
        return True

    async def cmd_retry(self, message: types.Message):
        if not self._is_admin(message.from_user.id):
            await message.answer("⛔ Только для администраторов.")
            return
        count = 0
        for mid in list(self.queue.items.keys()):
            await self.queue.set_next_try(mid, 0)
            count += 1
        await message.answer(f"🔄 Повтор для {count} сообщений поставлен в очередь.")

    # ==================== TG -> VK ====================

    async def handle_telegram_message(self, message: types.Message):
        tg_chat_id = message.chat.id
        vk_peer = self.chats.get_vk_peer(tg_chat_id)
        if vk_peer is None:
            return
        # Не пересылать команды бота/служебку
        if message.text and message.text.startswith('/'):
            return
        if getattr(message, 'sender_bot', False):
            return
        key = f"tg:{tg_chat_id}:{message.message_id}"
        if not self._remember(self._seen_tg, self._seen_order, key):
            return

        pair = self.chats.find_by_tg(tg_chat_id) or {}
        media_group_id = getattr(message, 'media_group_id', None)
        if media_group_id:
            group_key = (tg_chat_id, media_group_id)
            self._tg_media_groups.setdefault(group_key, []).append(message)
            task = self._tg_media_group_tasks.get(group_key)
            if task and not task.done():
                task.cancel()
            self._tg_media_group_tasks[group_key] = asyncio.create_task(
                self._queue_telegram_media_group_after_delay(
                    group_key, vk_peer, pair.get('name', '')))
            return

        await self._queue_telegram_messages(
            [message], tg_chat_id, vk_peer, pair.get('name', ''))

    async def _queue_telegram_media_group_after_delay(
            self, group_key: tuple, vk_peer: int, pair_name: str):
        try:
            await asyncio.sleep(TELEGRAM_MEDIA_GROUP_DELAY_SECONDS)
            if self._tg_media_group_tasks.get(group_key) is not asyncio.current_task():
                return
            self._tg_media_group_tasks.pop(group_key, None)
            messages = self._tg_media_groups.pop(group_key, [])
            if messages:
                await self._queue_telegram_messages(
                    messages, group_key[0], vk_peer, pair_name)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка обработки Telegram media group %s", group_key)

    async def _queue_telegram_messages(
            self, messages: list, tg_chat_id: int, vk_peer: int, pair_name: str):
        payloads = [
            await self._serialize_tg_message(message)
            for message in sorted(messages, key=lambda msg: msg.message_id)
        ]
        if len(payloads) > 1:
            payloads_by_message = zip(
                sorted(messages, key=lambda msg: msg.message_id), payloads)
            caption_payloads = [
                payload
                for message, payload in payloads_by_message
                if message.text or message.caption
            ]
            payloads[0]['text'] = '\n'.join(
                payload['text'] for payload in caption_payloads
            ) if caption_payloads else payloads[0]['text']
            payloads[0]['attachments'] = [
                attachment
                for payload in payloads
                for attachment in payload.get('attachments', [])
            ]
        payload = payloads[0]
        payload['vk_peer'] = vk_peer
        await self.queue.add('tg_to_vk', payload, pair_name)
        logger.info(
            "TG %s#%s → очередь VK %s",
            tg_chat_id,
            ','.join(str(message.message_id) for message in messages),
            vk_peer,
        )

    async def handle_telegram_edit(self, message: types.Message):
        tg_chat_id = message.chat.id
        vk_peer = self.chats.get_vk_peer(tg_chat_id)
        if vk_peer is None:
            return
        key = f"tge:{tg_chat_id}:{message.message_id}:{getattr(message, 'edit_date', 0)}"
        if not self._remember(self._seen_tg, self._seen_order, key):
            return
        pair = self.chats.find_by_tg(tg_chat_id) or {}
        payload = await self._serialize_tg_message(message, edited=True)
        payload['vk_peer'] = vk_peer
        await self.queue.add('tg_to_vk', payload, pair.get('name', ''))

    async def _serialize_tg_message(self, message: types.Message, edited: bool = False) -> dict:
        """Превращаем сообщение TG в JSON- совместимый payload для повторных попыток.

        Файлы скачиваются один раз и сохраняются в DATA_DIR/files, чтобы
        повторные попытки не зависели от протухших file_id.
        """
        sender = "Unknown"
        if message.from_user:
            sender = message.from_user.full_name or message.from_user.username or "Unknown"
        elif message.sender_chat:
            sender = message.sender_chat.title or "Channel"

        text = message.text or message.caption or ""
        if edited:
            text = f"✏️ [Редактировано]\n{text}"
        formatted = f"👤 {sender}\n{text}" if text else f"👤 {sender}"

        files_dir = os.path.join(self.config.DATA_DIR, 'files')
        os.makedirs(files_dir, exist_ok=True)
        attachments = []  # [{'kind': 'photo'|'doc'|..., 'path': ..., 'filename': ...}]

        async def save(file_id, filename_hint):
            try:
                fi = await self.tg_bot.get_file(file_id)
                if fi.file_size and fi.file_size > MAX_FILE_SIZE_TG:
                    return None
                data = await self._download_tg_file(fi.file_path)
                if data is None:
                    return None
                path = os.path.join(files_dir, f"{int(time.time()*1000)}_{os.path.basename(fi.file_path or 'file')}")
                with open(path, 'wb') as f:
                    f.write(data)
                return {'path': path, 'filename': filename_hint or os.path.basename(fi.file_path or 'file')}
            except Exception as e:
                logger.error(f"Ошибка сохранения файла TG {file_id}: {e}")
                return None

        if message.photo:
            f = await save(message.photo[-1].file_id, 'photo.jpg')
            if f:
                attachments.append({'kind': 'photo', **f})
        if message.document:
            f = await save(message.document.file_id, message.document.file_name or 'document')
            if f:
                attachments.append({'kind': 'doc', **f})
        if message.video:
            f = await save(message.video.file_id, (message.video.file_name or 'video.mp4'))
            if f:
                attachments.append({'kind': 'video', **f})
        if message.voice:
            f = await save(message.voice.file_id, 'voice.ogg')
            if f:
                attachments.append({'kind': 'doc', **f})
        if message.audio:
            f = await save(message.audio.file_id, message.audio.file_name or 'audio.mp3')
            if f:
                attachments.append({'kind': 'doc', **f})
        if message.sticker:
            f = await save(message.sticker.file_id, 'sticker.png')
            if f:
                attachments.append({'kind': 'photo', **f})

        if not text and not attachments:
            return {'text': '', 'attachments': []}

        return {'text': formatted, 'attachments': attachments}

    async def _download_tg_file(self, file_path: str) -> Optional[bytes]:
        try:
            destination = io.BytesIO()
            await self.tg_bot.download_file(file_path, destination=destination)
            return destination.getvalue()
        except Exception as e:
            logger.error(f"Ошибка скачивания файла из TG: {e}")
        return None

    # ==================== TG -> VK ====================

    async def _run_telegram(self):
        logger.info("Запуск Telegram поллинга...")
        try:
            await self._sync_telegram_commands()
        except Exception:
            logger.exception("Не удалось обновить команды Telegram")
        await self.tg_bot.delete_webhook(drop_pending_updates=False)
        await self.tg_dp.start_polling(self.tg_bot, allowed_updates=["message", "edited_message"])

    async def _sync_telegram_commands(self):
        commands = [
            types.BotCommand(command='start', description='Запустить бота'),
            types.BotCommand(command='help', description='Список команд'),
            types.BotCommand(command='pairs', description='Список подключённых пар'),
            types.BotCommand(command='roll', description='Симуляция бросков D6'),
            types.BotCommand(command='pair', description='Создать токен сопряжения'),
            types.BotCommand(command='delpair', description='Удалить пару чатов'),
            types.BotCommand(command='status', description='Состояние бота'),
            types.BotCommand(command='queue', description='Очередь доставки'),
            types.BotCommand(command='delqueue', description='Удалить запись очереди'),
            types.BotCommand(command='retry', description='Повторить доставку'),
        ]
        await self.tg_bot.set_my_commands(
            commands, scope=types.BotCommandScopeDefault())

    # ==================== VK -> TG ====================

    async def _run_vk_listener(self):
        logger.info("Запуск VK Long Poll слушателя...")
        while True:
            try:
                loop = asyncio.get_running_loop()
                def listen():
                    for event in self.vk_longpoll.listen():
                        if event.type in (
                                VkEventType.MESSAGE_NEW,
                                VkBotEventType.MESSAGE_NEW):
                            asyncio.run_coroutine_threadsafe(self._handle_vk_event(event), loop)
                await asyncio.to_thread(listen)
            except Exception as e:
                logger.error(f"Ошибка VK Long Poll: {e}", exc_info=True)
                await asyncio.sleep(5)

    async def _handle_vk_event(self, event):
        try:
            if getattr(event, 'out', False):
                return
            raw_event = getattr(event, 'raw', {}) or {}
            peer_id = None
            if (isinstance(raw_event, dict)
                    and isinstance(raw_event.get('object'), dict)):
                message = raw_event['object'].get('message')
                if not isinstance(message, dict):
                    logger.warning("Пропускаю VK Bot Long Poll событие без message")
                    return
                from_id = message.get('from_id')
                group_id = raw_event.get('group_id')
                raw = {
                    'id': message.get('id'),
                    'out': bool(message.get('out')) or (
                        isinstance(from_id, int)
                        and isinstance(group_id, int)
                        and from_id == -group_id
                    ),
                    'from_id': from_id,
                    'text': message.get('text', ''),
                    'attachments': message.get('attachments', []),
                    'conversation_message_id': message.get('conversation_message_id'),
                    'event_id': raw_event.get('event_id'),
                    'bot_longpoll': True,
                }
                peer_id = message.get('peer_id')
            elif isinstance(raw_event, list):
                raw = {
                    'id': getattr(event, 'message_id', None),
                    'out': getattr(event, 'from_me', False),
                    'from_id': getattr(event, 'user_id', None),
                    'text': getattr(event, 'text', ''),
                    'attachments': getattr(event, 'attachments', []),
                }
            elif isinstance(raw_event, dict):
                raw = raw_event
            else:
                logger.warning(
                    "Пропускаю событие VK с неподдерживаемым форматом raw: %s",
                    type(raw_event).__name__,
                )
                return
            if raw.get('out'):
                return
            peer_id = getattr(event, 'peer_id', None) or peer_id
            if peer_id is None:
                logger.warning("Пропускаю VK событие без peer_id")
                return
            peer_id = int(peer_id)
            vk_msg_id = raw.get('id')
            dedupe_id = (
                vk_msg_id
                or raw.get('conversation_message_id')
                or raw.get('event_id')
            )
            logger.info("Получено сообщение VK: peer_id=%s, id=%s", peer_id, dedupe_id)
            if await self._handle_vk_control_event(event, peer_id, raw):
                return
            tg_chat = self.chats.get_tg_chat(peer_id)
            if tg_chat is None:
                return
            if dedupe_id is not None:
                key = f"vk:{peer_id}:{dedupe_id}"
                if not self._remember(self._seen_vk, self._seen_order, key):
                    return
            else:
                logger.warning(
                    "VK сообщение из peer_id=%s не содержит ID; дедупликация пропущена",
                    peer_id,
                )

            if raw.get('bot_longpoll') or vk_msg_id is None:
                msg = {
                    'from_id': raw.get('from_id'),
                    'text': raw.get('text', ''),
                    'attachments': raw.get('attachments', []),
                }
            else:
                # User Long Poll may not include the full set of attachments.
                try:
                    resp = await asyncio.to_thread(
                        self.vk.messages.getById,
                        peer_id=peer_id,
                        message_ids=[vk_msg_id],
                        extended=1,
                        rev=1,
                    )
                    items = resp.get('items', []) if isinstance(resp, dict) else resp
                    msg = items[0] if items else {}
                except Exception as e:
                    logger.warning(
                        f"messages.getById не удался ({e}), беру данные из longpoll")
                    msg = {
                        'from_id': raw.get('from_id'),
                        'text': raw.get('text', ''),
                        'attachments': raw.get('attachments', []),
                    }

            sender_name = "Пользователь VK"
            from_id = msg.get('from_id') or raw.get('from_id')
            if from_id and from_id > 0:
                try:
                    users = await asyncio.to_thread(self.vk.users.get, user_ids=from_id)
                    if users:
                        sender_name = f"{users[0]['first_name']} {users[0]['last_name']}"
                except Exception as e:
                    logger.warning(f"Не удалось получить имя пользователя VK: {e}")

            text = msg.get('text', '')
            formatted = f"👤 {sender_name}\n{text}" if text else f"👤 {sender_name}"

            pair = self.chats.find_by_vk(peer_id) or {}
            payload = {
                'tg_chat': tg_chat,
                'text': formatted,
                'attachments': msg.get('attachments', []),
            }
            await self.queue.add('vk_to_tg', payload, pair.get('name', ''))
            logger.info(f"VK {peer_id}#{dedupe_id} → очередь TG {tg_chat}")
        except Exception as e:
            logger.error(f"Ошибка обработки события VK: {e}", exc_info=True)

    async def _handle_vk_control_event(self, event, peer_id: int, raw: dict) -> bool:
        text = (getattr(event, 'text', '') or raw.get('text', '')).strip()
        if not text:
            return False

        command_parts = text.split(maxsplit=1)
        command = command_parts[0].split('@', 1)[0].lower()
        if command == '/roll' or ATTACK_PATTERN.fullmatch(text):
            if command == '/roll':
                roll_input = command_parts[1] if len(command_parts) > 1 else ''
            else:
                roll_input = text
            try:
                response = roll_attack_text(roll_input)
            except ValueError as error:
                response = str(error)
            await asyncio.to_thread(self._send_vk_raw, peer_id, response)
            return True

        token = text.upper()
        if token.startswith('PAIR-'):
            pairing = self.pair_tokens.consume(token)
            if pairing is None:
                await asyncio.to_thread(
                    self._send_vk_raw, peer_id,
                    "⚠️ Токен сопряжения недействителен, уже использован или истёк.")
                return True

            tg_chat_id = pairing['telegram_chat_id']
            if self.chats.find_by_tg(tg_chat_id):
                result = "⚠️ Этот Telegram-чат уже сопряжён."
                paired = False
            elif self.chats.find_by_vk(peer_id):
                result = "⚠️ Эта беседа VK уже сопряжена."
                paired = False
            else:
                paired, result = await self.chats.add(
                    pairing['name'] or f"pair_{peer_id}", tg_chat_id, peer_id)
                if paired:
                    try:
                        await self.tg_bot.send_message(
                            tg_chat_id,
                            f"✅ Беседа VK {peer_id} сопряжена с этим Telegram-чатом.")
                    except Exception as e:
                        logger.warning(f"Не удалось отправить подтверждение сопряжения в TG: {e}")
            await asyncio.to_thread(
                self._send_vk_raw, peer_id,
                f"{'✅' if paired else '⚠️'} {result}")
            return True

        if command not in {
                '/help', '/pairs', '/delpair', '/status', '/queue',
                '/delqueue', '/retry'}:
            return False

        sender_id = getattr(event, 'from_id', None) or raw.get('from_id')
        try:
            sender_id = int(sender_id)
        except (TypeError, ValueError):
            sender_id = None
        if sender_id is None or not self._is_vk_admin(sender_id):
            response = "⛔ Команды управления доступны только администраторам VK."
        elif command == '/help':
            response = ("Команды управления:\n/pairs — список пар\n"
                        "/delpair <TG chat ID или VK peer_id> — удалить пару\n"
                        "/status — состояние бота\n"
                        "/queue [страница] — просмотреть очередь доставки\n"
                        "/delqueue <id> — удалить сообщение из очереди\n"
                        "/retry — повторить доставку")
        elif command == '/pairs':
            response = self._format_pairs()
        elif command == '/delpair':
            args = command_parts[1].split() if len(command_parts) > 1 else []
            if len(args) != 1:
                response = "Формат: /delpair <TG chat ID или VK peer_id>"
            else:
                try:
                    chat_id = int(args[0])
                except ValueError:
                    response = "ID чата должен быть целым числом."
                else:
                    ok, result = await self.chats.remove(
                        tg_chat_id=chat_id, vk_chat_id=chat_id)
                    response = f"{'✅' if ok else '⚠️'} {result}"
        elif command == '/status':
            status = self.queue.stats()
            response = (f"📊 Пар чатов: {len(self.chats.list_mappings())}\n"
                        f"Очередь доставки: {status['pending']}")
            if status.get('oldest'):
                response += f"\nСтарейшее в очереди: {int(time.time() - status['oldest'])} сек."
        elif command == '/queue':
            args = command_parts[1].split() if len(command_parts) > 1 else []
            if len(args) > 1 or (args and not args[0].isdigit()):
                response = "Формат: /queue [номер страницы]"
            else:
                page = int(args[0]) if args else 1
                response = self._format_queue_page(page)
        elif command == '/delqueue':
            args = command_parts[1].split() if len(command_parts) > 1 else []
            if len(args) != 1 or not self._is_valid_queue_id(args[0]):
                response = "Формат: /delqueue <id сообщения>"
            elif await self._delete_queue_item(args[0]):
                response = f"🗑 Сообщение {args[0]} удалено из очереди."
            else:
                response = f"⚠️ Сообщение {args[0]} не найдено в очереди."
        elif command == '/retry':
            count = 0
            for message_id in list(self.queue.items.keys()):
                await self.queue.set_next_try(message_id, 0)
                count += 1
            response = f"🔄 Повтор для {count} сообщений поставлен в очередь."

        await asyncio.to_thread(self._send_vk_raw, peer_id, response)
        return True

    # ==================== ОЧЕРЕДЬ ДОСТАВКИ ====================

    async def _run_queue_worker(self):
        """Бесконечный worker: достает из persistent очереди и доставляет.
        Недоставленные сообщения остаются в очереди до успешной отправки."""
        logger.info("Запуск worker'а очереди доставки...")
        while True:
            try:
                ids = self.queue.pending_ids()
                if not ids:
                    await asyncio.sleep(1)
                    continue
                for mid in ids:
                    item = self.queue.get(mid)
                    if not item:
                        continue
                    # Защита от параллельного повторного взятия той же записи
                    await self.queue.set_next_try(mid, time.time() + 3600)
                    try:
                        if item['direction'] == 'tg_to_vk':
                            await self._deliver_tg_to_vk(item)
                        else:
                            await self._deliver_vk_to_tg(item)
                        await self.queue.mark_done(mid)
                        self._cleanup_payload_files(item)
                        logger.info(f"✅ Доставлено {mid} ({item['direction']})")
                    except Exception as e:
                        await self.queue.mark_failed(mid, str(e))
                        logger.warning(f"⚠️ Не доставлено {mid}, попытка "
                                       f"{self.queue.get(mid)['attempts']}: {e}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Ошибка queue worker: {e}", exc_info=True)
                await asyncio.sleep(2)

    def _cleanup_payload_files(self, item: dict):
        """Удалить временные файлы payload после успешной доставки."""
        for att in item.get('payload', {}).get('attachments', []):
            p = att.get('path')
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass

    async def _deliver_tg_to_vk(self, item: dict):
        payload = item['payload']
        peer = payload['vk_peer']
        attachments = []
        for att in payload.get('attachments', []):
            path = att.get('path')
            if not path or not os.path.exists(path):
                raise RuntimeError(f"Файл потерян: {path} (нужно повторно скачать из TG)")
            if att['kind'] == 'photo':
                resp = await asyncio.to_thread(
                    self.vk_upload.photo_messages,
                    photos=path, peer_id=peer)
                if resp:
                    attachments.append(f"photo{resp[0]['owner_id']}_{resp[0]['id']}")
            elif att['kind'] == 'doc':
                resp = await asyncio.to_thread(
                    self.vk_upload.document_message,
                    peer_id=peer, doc=path,
                    title=att.get('filename', 'document'))
                if resp and 'doc' in resp:
                    d = resp['doc']
                    attachments.append(f"doc{d['owner_id']}_{d['id']}")
            elif att['kind'] == 'video':
                resp = await asyncio.to_thread(
                    self.vk_upload.document_message,
                    peer_id=peer, doc=path,
                    title=att.get('filename', 'video'))
                if resp and 'doc' in resp:
                    d = resp['doc']
                    attachments.append(f"doc{d['owner_id']}_{d['id']}")
        text = payload.get('text', '')
        if not text and not attachments:
            return
        await asyncio.to_thread(self._send_vk_raw, peer, text, attachments)

    def _send_vk_raw(self, peer_id: int, text: str, attachments: list = None):
        params = {'peer_id': peer_id, 'random_id': get_random_id()}
        if text:
            params['message'] = text
        if attachments:
            params['attachment'] = ','.join(attachments)
        self.vk.messages.send(**params)

    async def _deliver_vk_to_tg(self, item: dict):
        payload = item['payload']
        chat_id = payload['tg_chat']
        text = payload.get('text', '')
        if text:
            await self._send_telegram_text(chat_id, text)
        await self._forward_vk_attachments_to_tg(
            payload.get('attachments', []), chat_id)

    async def _send_telegram_text(self, chat_id: int, text: str):
        for part in _split_telegram_text(text):
            await self.tg_bot.send_message(chat_id, part)

    async def _forward_vk_attachments_to_tg(
            self, attachments: list, chat_id: int, photo_batch: list = None):
        owns_photo_batch = photo_batch is None
        if owns_photo_batch:
            photo_batch = []
        for attachment in attachments or []:
            if isinstance(attachment, dict):
                await self._forward_vk_attachment_to_tg(
                    attachment, chat_id, photo_batch)
        if owns_photo_batch:
            await self._flush_vk_photo_batch(chat_id, photo_batch)

    async def _flush_vk_photo_batch(self, chat_id: int, photo_batch: list):
        if not photo_batch:
            return
        if len(photo_batch) == 1:
            await self.tg_bot.send_photo(chat_id, photo_batch[0])
        else:
            await self.tg_bot.send_media_group(
                chat_id,
                media=[
                    types.InputMediaPhoto(media=photo)
                    for photo in photo_batch
                ],
            )
        photo_batch.clear()

    async def _forward_vk_wall_post_to_tg(
            self, wall: dict, chat_id: int, photo_batch: list,
            include_empty: bool = False):
        wall_text = wall.get('text', '')
        nested_attachments = wall.get('attachments', [])
        copy_history = wall.get('copy_history', [])

        if wall_text:
            await self._send_telegram_text(
                chat_id, f"📝 Запись со стены:\n{wall_text}")
        elif include_empty:
            await self._send_telegram_text(chat_id, "📝 Запись со стены")

        await self._forward_vk_attachments_to_tg(
            nested_attachments, chat_id, photo_batch)

        for copied_post in copy_history:
            if isinstance(copied_post, dict):
                await self._forward_vk_wall_post_to_tg(
                    copied_post, chat_id, photo_batch)

    async def _forward_vk_attachment_to_tg(
            self, attachment: dict, chat_id: int, photo_batch: list = None):
        owns_photo_batch = photo_batch is None
        if owns_photo_batch:
            photo_batch = []
        att_type = attachment.get('type')
        obj = attachment.get(att_type) or {}

        if att_type == 'photo':
            sizes = obj.get('sizes', [])
            url = None
            if sizes:
                best = max(sizes, key=lambda s: s.get('width', 0) * s.get('height', 0))
                url = best.get('url')
            if url:
                data = await self._http_get(url)
                if data:
                    photo_batch.append(
                        types.BufferedInputFile(data, filename='photo.jpg'))
                    if len(photo_batch) == 10:
                        await self._flush_vk_photo_batch(chat_id, photo_batch)
                else:
                    await self._flush_vk_photo_batch(chat_id, photo_batch)
                    await self._send_telegram_text(chat_id, f"🖼 Фото: {url}")
            if owns_photo_batch:
                await self._flush_vk_photo_batch(chat_id, photo_batch)
            return

        if att_type == 'wall':
            await self._forward_vk_wall_post_to_tg(
                obj, chat_id, photo_batch, include_empty=True)
            if owns_photo_batch:
                await self._flush_vk_photo_batch(chat_id, photo_batch)
            return

        await self._flush_vk_photo_batch(chat_id, photo_batch)

        if att_type == 'video':
            owner_id, video_id = obj.get('owner_id'), obj.get('id')
            link = f"https://vk.com/video{owner_id}_{video_id}"
            if obj.get('access_key'):
                link += f"?access_key={obj['access_key']}"
            await self._send_telegram_text(
                chat_id, f"🎬 {obj.get('title', 'Видео')}\n{link}")

        elif att_type == 'doc':
            url, title = obj.get('url'), obj.get('title', 'Документ')
            if url:
                data = await self._http_get(url)
                if data and len(data) <= MAX_FILE_SIZE_TG:
                    await self.tg_bot.send_document(
                        chat_id, types.BufferedInputFile(data, filename=title))
                    return
                await self._send_telegram_text(chat_id, f"📎 {title}\n{url}")

        elif att_type == 'audio':
            url = obj.get('url')
            title, artist = obj.get('title', 'Аудио'), obj.get('artist', '')
            if url:
                data = await self._http_get(url)
                if data and len(data) <= MAX_FILE_SIZE_TG:
                    await self.tg_bot.send_audio(
                        chat_id, types.BufferedInputFile(data, filename=f"{artist}-{title}.mp3"),
                        title=title, performer=artist)
                    return
                await self._send_telegram_text(
                    chat_id, f"🎵 {artist} - {title}\n{url}")
            else:
                await self._send_telegram_text(chat_id, f"🎵 {artist} - {title}")

        elif att_type == 'sticker':
            images = obj.get('images', [])
            if images:
                best = max(images, key=lambda s: s.get('width', 0) * s.get('height', 0))
                url = best.get('url')
                if url:
                    data = await self._http_get(url)
                    if data:
                        await self.tg_bot.send_sticker(
                            chat_id, types.BufferedInputFile(data, filename='sticker.webp'))
                        return
                    await self._send_telegram_text(chat_id, f"💬 Стикер: {url}")

        elif att_type == 'link':
            await self._send_telegram_text(
                chat_id, f"🔗 {obj.get('title', 'Ссылка')}\n{obj.get('url', '')}")

    async def _http_get(self, url: str) -> Optional[bytes]:
        try:
            async with self.http_session.get(url) as response:
                if response.status == 200:
                    return await response.read()
        except Exception as e:
            logger.error(f"Ошибка скачивания {url}: {e}")
            raise  # пусть очередь повторит позже
        return None


async def main():
    config = Config()
    if not config.validate():
        logger.error("Конфигурация невалидна! Проверьте переменные окружения.")
        return
    bot = BridgeBot(config)
    try:
        await bot.start()
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем")
    except Exception as e:
        logger.error(f"Критическая ошибка: {e}", exc_info=True)
    finally:
        await bot.stop()


if __name__ == '__main__':
    asyncio.run(main())
