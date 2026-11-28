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
        
        # VK
        self.VK_TOKEN = os.getenv('VK_TOKEN', '')
        
        # Маппинг чатов
        # Формат: [{"telegram_chat_id": -100123456, "vk_chat_id": 2000000001}]
        chat_mappings_str = os.getenv('CHAT_MAPPINGS', '[]')
        try:
            self.CHAT_MAPPINGS = json.loads(chat_mappings_str)
        except json.JSONDecodeError:
            logger.error("Ошибка парсинга CHAT_MAPPINGS. Ожидается JSON массив.")
            self.CHAT_MAPPINGS = []
        
        # Дополнительно можно загружать маппинги из файла
        mappings_file = os.getenv('CHAT_MAPPINGS_FILE', '')
        if mappings_file and os.path.exists(mappings_file):
            try:
                with open(mappings_file, 'r') as f:
                    file_mappings = json.load(f)
                    self.CHAT_MAPPINGS.extend(file_mappings)
                    logger.info(f"Загружено {len(file_mappings)} маппингов из файла {mappings_file}")
            except Exception as e:
                logger.error(f"Ошибка загрузки файла маппингов: {e}")
    
    def validate(self) -> bool:
        """Проверка валидности конфигурации"""
        errors = []
        
        if not self.TELEGRAM_BOT_TOKEN:
            errors.append("TELEGRAM_BOT_TOKEN не установлен")
        
        if not self.VK_TOKEN:
            errors.append("VK_TOKEN не установлен")
        
        if not self.CHAT_MAPPINGS:
            errors.append("CHAT_MAPPINGS пуст. Не настроены маппинги чатов.")
        
        for error in errors:
            logger.error(error)
        
        return len(errors) == 0
    
    def __repr__(self):
        return (
            f"Config(TELEGRAM_BOT_TOKEN={'set' if self.TELEGRAM_BOT_TOKEN else 'NOT SET'}, "
            f"VK_TOKEN={'set' if self.VK_TOKEN else 'NOT SET'}, "
            f"CHAT_MAPPINGS={len(self.CHAT_MAPPINGS)} mappings)"
        )
