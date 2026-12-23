"""
Конфигурация бота.
Загружает настройки из переменных окружения.
"""

import os
import json
import logging

logger = logging.getLogger(__name__)


class Config:
    def __init__(self):
        # Telegram
        self.TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
        self.TELEGRAM_PROXY = os.getenv('TELEGRAM_PROXY', '').strip()

        # VK
        self.VK_TOKEN = os.getenv('VK_TOKEN', '')
        vk_group_id = os.getenv('VK_GROUP_ID', '').strip()
        try:
            self.VK_GROUP_ID = int(vk_group_id) if vk_group_id else None
            self.VK_GROUP_ID_INVALID = False
        except ValueError:
            self.VK_GROUP_ID = None
            self.VK_GROUP_ID_INVALID = True

        # Администраторы (Telegram user id), которым доступны команды управления
        # Формат: "123456789,987654321"
        admins_str = os.getenv('ADMIN_USER_IDS', '')
        self.ADMIN_USER_IDS = set()
        for part in admins_str.replace(';', ',').split(','):
            part = part.strip()
            if part.lstrip('-').isdigit():
                self.ADMIN_USER_IDS.add(int(part))

        # Администраторы ВКонтакте (VK user ID), которым доступны команды в VK
        vk_admins_str = os.getenv('VK_ADMIN_USER_IDS', '')
        self.VK_ADMIN_USER_IDS = set()
        for part in vk_admins_str.replace(';', ',').split(','):
            part = part.strip()
            if part.lstrip('-').isdigit():
                self.VK_ADMIN_USER_IDS.add(int(part))

        # Каталоги/файлы для persist-состояния
        self.DATA_DIR = os.getenv('DATA_DIR', 'data')
        self.CHAT_MAPPINGS_FILE = os.getenv(
            'CHAT_MAPPINGS_FILE', os.path.join(self.DATA_DIR, 'chat_mappings.json'))
        self.QUEUE_DIR = os.getenv(
            'QUEUE_DIR', os.path.join(self.DATA_DIR, 'queue'))

        # Маппинг чатов из переменной окружения (старый формат, совместимость)
        # Формат: [{"telegram_chat_id": -100123456, "vk_chat_id": 2000000001}]
        chat_mappings_str = os.getenv('CHAT_MAPPINGS', '[]')
        try:
            env_mappings = json.loads(chat_mappings_str)
        except json.JSONDecodeError:
            logger.error("Ошибка парсинга CHAT_MAPPINGS. Ожидается JSON массив.")
            env_mappings = []

        # Загружаем сохранённые маппинги из файла и объединяем с env
        file_mappings = []
        if os.path.exists(self.CHAT_MAPPINGS_FILE):
            try:
                with open(self.CHAT_MAPPINGS_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, list):
                    file_mappings = [m for m in data
                                     if isinstance(m, dict)
                                     and 'telegram_chat_id' in m
                                     and 'vk_chat_id' in m]
            except Exception as e:
                logger.error(f"Ошибка загрузки файла маппингов: {e}")

        seen = {(m['telegram_chat_id'], m['vk_chat_id']) for m in file_mappings}
        for m in env_mappings:
            if isinstance(m, dict) and 'telegram_chat_id' in m and 'vk_chat_id' in m:
                key = (m['telegram_chat_id'], m['vk_chat_id'])
                if key not in seen:
                    m.setdefault('name', f"pair_{m['vk_chat_id']}")
                    file_mappings.append(m)
                    seen.add(key)
        self.CHAT_MAPPINGS = file_mappings

    def validate(self) -> bool:
        """Проверка валидности конфигурации"""
        errors = []

        if not self.TELEGRAM_BOT_TOKEN:
            errors.append("TELEGRAM_BOT_TOKEN не установлен")

        if not self.VK_TOKEN:
            errors.append("VK_TOKEN не установлен")

        if self.VK_GROUP_ID_INVALID or (
                self.VK_GROUP_ID is not None and self.VK_GROUP_ID <= 0):
            errors.append("VK_GROUP_ID должен быть положительным числом")

        # Пары чатов теперь можно добавлять на ходу через /pair,
        # поэтому пустой список — не фатальная ошибка.
        if not self.CHAT_MAPPINGS:
            logger.warning("Маппинги чатов не настроены. Добавьте пару командой "
                           "/pair в нужном Telegram-чате.")

        if not self.ADMIN_USER_IDS:
            logger.warning("ADMIN_USER_IDS не задан — команды управления из Telegram недоступны. "
                           "Укажите свой Telegram user id в переменной окружения.")

        if not self.VK_ADMIN_USER_IDS:
            logger.warning("VK_ADMIN_USER_IDS не задан — команды управления из VK будут недоступны.")

        for error in errors:
            logger.error(error)

        return len(errors) == 0

    def __repr__(self):
        return (
            f"Config(TELEGRAM_BOT_TOKEN={'set' if self.TELEGRAM_BOT_TOKEN else 'NOT SET'}, "
            f"VK_TOKEN={'set' if self.VK_TOKEN else 'NOT SET'}, "
            f"CHAT_MAPPINGS={len(self.CHAT_MAPPINGS)} mappings, "
            f"ADMINS={len(self.ADMIN_USER_IDS)}, "
            f"VK_ADMINS={len(self.VK_ADMIN_USER_IDS)})"
        )
