"""
Telegram <-> VK Bridge Bot
Пересылает сообщения и вложения между чатами Telegram и ВКонтакте.
"""

import asyncio
import logging
import os
import io
import tempfile
from typing import Dict, Optional, Tuple

import aiohttp
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.enums import ChatType
from vk_api import VkApi
from vk_api.longpoll import VkLongPoll, VkEventType
from vk_api.upload import VkUpload

from config import Config

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class BridgeBot:
    def __init__(self, config: Config):
        self.config = config
        
        # Telegram bot
        self.tg_bot = Bot(token=config.TELEGRAM_BOT_TOKEN)
        self.tg_dp = Dispatcher()
        
        # VK API
        self.vk_session = VkApi(token=config.VK_TOKEN)
        self.vk = self.vk_session.get_api()
        self.vk_upload = VkUpload(self.vk_session)
        self.vk_longpoll = VkLongPoll(self.vk_session)
        
        # HTTP сессия для скачивания файлов
        self.http_session: Optional[aiohttp.ClientSession] = None
        
        # Маппинг: chat_id -> (type, target_id)
        # type: 'tg' или 'vk'
        self.chat_mapping: Dict[str, Tuple[str, int]] = {}
        self._load_chat_mapping()
        
        # Кэш для отслеживания сообщений (чтобы не дублировать)
        self.processed_messages = set()
        
        # Регистрация обработчиков Telegram
        self._register_handlers()
    
    def _load_chat_mapping(self):
        """Загрузка маппинга чатов из конфигурации"""
        for mapping in self.config.CHAT_MAPPINGS:
            tg_chat_id = mapping['telegram_chat_id']
            vk_chat_id = mapping['vk_chat_id']
            self.chat_mapping[f"tg_{tg_chat_id}"] = ('vk', vk_chat_id)
            self.chat_mapping[f"vk_{vk_chat_id}"] = ('tg', tg_chat_id)
        logger.info(f"Загружено {len(self.config.CHAT_MAPPINGS)} маппингов чатов")
    
    def _register_handlers(self):
        """Регистрация обработчиков для Telegram"""
        self.tg_dp.message.register(self.handle_telegram_message, F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP, ChatType.PRIVATE}))
        self.tg_dp.edited_message.register(self.handle_telegram_edit, F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP, ChatType.PRIVATE}))
    
    async def start(self):
        """Запуск бота"""
        self.http_session = aiohttp.ClientSession()
        
        # Запуск Telegram и VK слушателей параллельно
        await asyncio.gather(
            self._run_telegram(),
            self._run_vk_listener()
        )
    
    async def stop(self):
        """Остановка бота"""
        if self.http_session:
            await self.http_session.close()
        await self.tg_bot.session.close()
    
    # ==================== TELEGRAM ====================
    
    async def _run_telegram(self):
        """Запуск Telegram бота"""
        logger.info("Запуск Telegram бота...")
        await self.tg_dp.start_polling(self.tg_bot)
    
    async def handle_telegram_message(self, message: types.Message):
        """Обработка входящего сообщения из Telegram"""
        chat_id = message.chat.id
        mapping_key = f"tg_{chat_id}"
        
        if mapping_key not in self.chat_mapping:
            return
        
        msg_id = message.message_id
        if msg_id in self.processed_messages:
            return
        self.processed_messages.add(msg_id)
        
        target_type, target_id = self.chat_mapping[mapping_key]
        
        if target_type != 'vk':
            return
        
        logger.info(f"Получено сообщение из TG chat {chat_id}, пересылаем в VK peer {target_id}")
        
        try:
            # Формируем текст сообщения
            text = self._format_tg_message(message)
            
            # Собираем вложения
            attachments = await self._upload_tg_attachments_to_vk(message, target_id)
            
            # Отправляем в VK
            self._send_vk_message(target_id, text, attachments)
            
        except Exception as e:
            logger.error(f"Ошибка при пересылке из TG в VK: {e}", exc_info=True)
    
    async def handle_telegram_edit(self, message: types.Message):
        """Обработка редактирования сообщения из Telegram"""
        # VK API не поддерживает редактирование сообщений
        # Отправляем как новое сообщение с пометкой
        chat_id = message.chat.id
        mapping_key = f"tg_{chat_id}"
        
        if mapping_key not in self.chat_mapping:
            return
        
        target_type, target_id = self.chat_mapping[mapping_key]
        if target_type != 'vk':
            return
        
        text = f"✏️ [Редактировано]\n{self._format_tg_message(message)}"
        
        try:
            attachments = await self._upload_tg_attachments_to_vk(message, target_id)
            self._send_vk_message(target_id, text, attachments)
        except Exception as e:
            logger.error(f"Ошибка при пересылке редактирования из TG в VK: {e}", exc_info=True)
    
    def _format_tg_message(self, message: types.Message) -> str:
        """Форматирование текста сообщения из Telegram"""
        parts = []
        
        # Имя отправителя
        sender_name = self._get_tg_sender_name(message)
        if sender_name:
            parts.append(f"👤 {sender_name}")
        
        # Текст сообщения
        text = message.text or message.caption or ""
        if text:
            parts.append(text)
        
        return "\n".join(parts) if parts else ""
    
    def _get_tg_sender_name(self, message: types.Message) -> str:
        """Получение имени отправителя из Telegram"""
        if message.from_user:
            name = message.from_user.full_name or message.from_user.username or "Unknown"
            return name
        # Для пересланных сообщений от имени канала
        if message.sender_chat:
            return message.sender_chat.title or "Channel"
        return "Unknown"
    
    async def _upload_tg_attachments_to_vk(self, message: types.Message, peer_id: int) -> list:
        """Загрузка вложений из Telegram в VK"""
        attachments = []
        
        # Фото
        if message.photo:
            photo = message.photo[-1]  # Берём фото максимального размера
            file_info = await self.tg_bot.get_file(photo.file_id)
            file_data = await self._download_tg_file(file_info.file_path)
            if file_data:
                try:
                    response = self.vk_upload.photo_messages(
                        peer_id=peer_id,
                        attachment=io.BytesIO(file_data),
                        filename='photo.jpg'
                    )
                    if response:
                        attachments.append(f"photo{response[0]['owner_id']}_{response[0]['id']}")
                except Exception as e:
                    logger.error(f"Ошибка загрузки фото в VK: {e}")
        
        # Документы
        if message.document:
            doc = message.document
            file_info = await self.tg_bot.get_file(doc.file_id)
            file_data = await self._download_tg_file(file_info.file_path)
            if file_data:
                try:
                    response = self.vk_upload.document_messages(
                        peer_id=peer_id,
                        doc=io.BytesIO(file_data),
                        title=doc.file_name or 'document'
                    )
                    if response and 'doc' in response:
                        d = response['doc']
                        attachments.append(f"doc{d['owner_id']}_{d['id']}")
                except Exception as e:
                    logger.error(f"Ошибка загрузки документа в VK: {e}")
        
        # Видео
        if message.video:
            video = message.video
            file_info = await self.tg_bot.get_file(video.file_id)
            file_data = await self._download_tg_file(file_info.file_path)
            if file_data:
                try:
                    # Для видео используем сохранение и отправку
                    with tempfile.NamedTemporaryFile(suffix='.mp4', delete=False) as tmp:
                        tmp.write(file_data)
                        tmp_path = tmp.name
                    
                    response = self.vk_upload.video(
                        video_file=tmp_path,
                        name='video',
                        description='Video from Telegram'
                    )
                    os.unlink(tmp_path)
                    
                    if response and 'owner_id' in response and 'video_id' in response:
                        attachments.append(f"video{response['owner_id']}_{response['video_id']}")
                except Exception as e:
                    logger.error(f"Ошибка загрузки видео в VK: {e}")
        
        # Аудио/Голосовые
        if message.voice:
            file_info = await self.tg_bot.get_file(message.voice.file_id)
            file_data = await self._download_tg_file(file_info.file_path)
            if file_data:
                try:
                    response = self.vk_upload.document_messages(
                        peer_id=peer_id,
                        doc=io.BytesIO(file_data),
                        title='voice.ogg'
                    )
                    if response and 'doc' in response:
                        d = response['doc']
                        attachments.append(f"doc{d['owner_id']}_{d['id']}")
                except Exception as e:
                    logger.error(f"Ошибка загрузки голосового в VK: {e}")
        
        if message.audio:
            file_info = await self.tg_bot.get_file(message.audio.file_id)
            file_data = await self._download_tg_file(file_info.file_path)
            if file_data:
                try:
                    response = self.vk_upload.document_messages(
                        peer_id=peer_id,
                        doc=io.BytesIO(file_data),
                        title=message.audio.file_name or 'audio.mp3'
                    )
                    if response and 'doc' in response:
                        d = response['doc']
                        attachments.append(f"doc{d['owner_id']}_{d['id']}")
                except Exception as e:
                    logger.error(f"Ошибка загрузки аудио в VK: {e}")
        
        # Стикер (конвертируем в изображение)
        if message.sticker:
            file_info = await self.tg_bot.get_file(message.sticker.file_id)
            file_data = await self._download_tg_file(file_info.file_path)
            if file_data:
                try:
                    response = self.vk_upload.photo_messages(
                        peer_id=peer_id,
                        attachment=io.BytesIO(file_data),
                        filename='sticker.png'
                    )
                    if response:
                        attachments.append(f"photo{response[0]['owner_id']}_{response[0]['id']}")
                except Exception as e:
                    logger.error(f"Ошибка загрузки стикера в VK: {e}")
        
        return attachments
    
    async def _download_tg_file(self, file_path: str) -> Optional[bytes]:
        """Скачивание файла из Telegram"""
        try:
            url = f"https://api.telegram.org/file/bot{self.config.TELEGRAM_BOT_TOKEN}/{file_path}"
            async with self.http_session.get(url) as response:
                if response.status == 200:
                    return await response.read()
        except Exception as e:
            logger.error(f"Ошибка скачивания файла из TG: {e}")
        return None
    
    def _send_vk_message(self, peer_id: int, text: str, attachments: list = None):
        """Отправка сообщения в VK"""
        params = {
            'peer_id': peer_id,
            'random_id': 0,  # 0 = автогенерация
        }
        
        if text:
            params['message'] = text
        
        if attachments:
            params['attachment'] = ','.join(attachments)
        
        if not text and not attachments:
            return
        
        self.vk.messages.send(**params)
        logger.info(f"Сообщение отправлено в VK peer {peer_id}")
    
    # ==================== VK ====================
    
    async def _run_vk_listener(self):
        """Запуск слушателя VK Long Poll"""
        logger.info("Запуск VK Long Poll слушателя...")
        
        while True:
            try:
                for event in self.vk_longpoll.listen():
                    if event.type == VkEventType.MESSAGE_NEW:
                        await self._handle_vk_message(event)
            except Exception as e:
                logger.error(f"Ошибка VK Long Poll: {e}", exc_info=True)
                await asyncio.sleep(5)
    
    async def _handle_vk_message(self, event):
        """Обработка входящего сообщения из VK"""
        # Пропускаем свои сообщения (от бота)
        if hasattr(event, 'message') and event.message.get('out'):
            return
        
        peer_id = event.peer_id
        mapping_key = f"vk_{peer_id}"
        
        if mapping_key not in self.chat_mapping:
            return
        
        target_type, target_id = self.chat_mapping[mapping_key]
        
        if target_type != 'tg':
            return
        
        logger.info(f"Получено сообщение из VK peer {peer_id}, пересылаем в TG chat {target_id}")
        
        try:
            # Получаем полную информацию о сообщении
            msg = event.message if hasattr(event, 'message') else {'text': event.text, 'peer_id': peer_id}
            
            # Получаем имя отправителя
            sender_name = await self._get_vk_sender_name(peer_id, event)
            
            # Формируем текст
            text = self._format_vk_message(msg, sender_name)
            
            # Обрабатываем вложения
            await self._forward_vk_attachments_to_tg(msg, target_id, text)
            
        except Exception as e:
            logger.error(f"Ошибка при пересылке из VK в TG: {e}", exc_info=True)
    
    async def _get_vk_sender_name(self, peer_id: int, event) -> str:
        """Получение имени отправителя из VK"""
        try:
            user_id = event.user_id if hasattr(event, 'user_id') else None
            if user_id:
                users = self.vk.users.get(user_ids=user_id)
                if users:
                    user = users[0]
                    return f"{user['first_name']} {user['last_name']}"
        except Exception as e:
            logger.error(f"Ошибка получения имени пользователя VK: {e}")
        return "Пользователь VK"
    
    def _format_vk_message(self, msg: dict, sender_name: str) -> str:
        """Форматирование текста сообщения из VK"""
        parts = []
        parts.append(f"👤 {sender_name}")
        
        text = msg.get('text', '')
        if text:
            parts.append(text)
        
        return "\n".join(parts) if parts else ""
    
    async def _forward_vk_attachments_to_tg(self, msg: dict, chat_id: int, text: str):
        """Пересылка вложений из VK в Telegram"""
        attachments = msg.get('attachments', [])
        
        has_attachments = len(attachments) > 0
        
        if not text and not has_attachments:
            return
        
        # Если есть только текст и нет вложений
        if not has_attachments:
            await self.tg_bot.send_message(chat_id, text)
            return
        
        # Отправляем текст первым (если есть)
        if text:
            await self.tg_bot.send_message(chat_id, text)
        
        # Обрабатываем вложения
        for attachment in attachments:
            try:
                att_type = attachment.get('type')
                
                if att_type == 'photo':
                    await self._send_vk_photo_to_tg(attachment['photo'], chat_id)
                
                elif att_type == 'video':
                    await self._send_vk_video_to_tg(attachment['video'], chat_id)
                
                elif att_type == 'doc':
                    await self._send_vk_doc_to_tg(attachment['doc'], chat_id)
                
                elif att_type == 'audio':
                    await self._send_vk_audio_to_tg(attachment['audio'], chat_id)
                
                elif att_type == 'sticker':
                    await self._send_vk_sticker_to_tg(attachment['sticker'], chat_id)
                
                elif att_type == 'wall':
                    wall = attachment['wall']
                    wall_text = wall.get('text', '')
                    await self.tg_bot.send_message(
                        chat_id,
                        f"📝 Запись со стены:\n{wall_text}" if wall_text else "📝 Запись со стены"
                    )
                
                elif att_type == 'link':
                    link = attachment['link']
                    await self.tg_bot.send_message(
                        chat_id,
                        f"🔗 {link.get('title', 'Ссылка')}\n{link.get('url', '')}"
                    )
                
            except Exception as e:
                logger.error(f"Ошибка обработки вложения VK: {e}")
    
    async def _send_vk_photo_to_tg(self, photo: dict, chat_id: int):
        """Отправка фото из VK в Telegram"""
        sizes = photo.get('sizes', [])
        if sizes:
            # Берём фото максимального размера
            best = max(sizes, key=lambda s: s.get('width', 0) * s.get('height', 0))
            url = best.get('url', '')
            if url:
                await self.tg_bot.send_photo(chat_id, url)
    
    async def _send_vk_video_to_tg(self, video: dict, chat_id: int):
        """Отправка видео из VK в Telegram"""
        # VK видео обычно отправляем как ссылку
        owner_id = video.get('owner_id')
        video_id = video.get('id')
        title = video.get('title', 'Видео')
        access_key = video.get('access_key', '')
        
        link = f"https://vk.com/video{owner_id}_{video_id}"
        if access_key:
            link += f"?access_key={access_key}"
        
        await self.tg_bot.send_message(chat_id, f"🎬 {title}\n{link}")
    
    async def _send_vk_doc_to_tg(self, doc: dict, chat_id: int):
        """Отправка документа из VK в Telegram"""
        url = doc.get('url', '')
        title = doc.get('title', 'Документ')
        
        if url:
            try:
                # Скачиваем документ и отправляем
                async with self.http_session.get(url) as response:
                    if response.status == 200:
                        file_data = await response.read()
                        doc_file = types.BufferedInputFile(file_data, filename=title)
                        await self.tg_bot.send_document(chat_id, doc_file)
                        return
            except Exception as e:
                logger.error(f"Ошибка скачивания документа VK: {e}")
            
            # Если не удалось скачать, отправляем ссылку
            await self.tg_bot.send_message(chat_id, f"📎 {title}\n{url}")
    
    async def _send_vk_audio_to_tg(self, audio: dict, chat_id: int):
        """Отправка аудио из VK в Telegram"""
        title = audio.get('title', 'Аудио')
        artist = audio.get('artist', '')
        url = audio.get('url', '')
        
        if url:
            try:
                async with self.http_session.get(url) as response:
                    if response.status == 200:
                        file_data = await response.read()
                        audio_file = types.BufferedInputFile(file_data, filename=f"{artist} - {title}.mp3")
                        await self.tg_bot.send_audio(chat_id, audio_file, title=title, performer=artist)
                        return
            except Exception as e:
                logger.error(f"Ошибка скачивания аудио VK: {e}")
        
        await self.tg_bot.send_message(chat_id, f"🎵 {artist} - {title}")
    
    async def _send_vk_sticker_to_tg(self, sticker: dict, chat_id: int):
        """Отправка стикера из VK в Telegram"""
        images = sticker.get('images', [])
        if images:
            best = max(images, key=lambda s: s.get('width', 0) * s.get('height', 0))
            url = best.get('url', '')
            if url:
                await self.tg_bot.send_photo(chat_id, url)


async def main():
    """Точка входа"""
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
