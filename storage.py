"""
Хранилище состояний: маппинги чатов и очередь недоставленных сообщений.

Всё сохраняется на диск (JSON), поэтому:
- добавленные через Telegram пары чатов переживают перезапуск бота;
- сообщения, не доставленные из-за ошибки/простоя API, сохраняются в очереди
  и отправляются повторно, пока не будут доставлены.
"""

import asyncio
import json
import logging
import os
import secrets
import time
import uuid
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class ChatStore:
    """Маппинги пар чатов TG <-> VK. Формат записи: {"name", "telegram_chat_id", "vk_chat_id"}"""

    def __init__(self, path: str):
        self.path = path
        self._lock = asyncio.Lock()
        self.mappings: List[dict] = []
        # tg_chat_id -> vk_peer_id, vk_peer_id -> tg_chat_id
        self.tg_to_vk: Dict[int, int] = {}
        self.vk_to_tg: Dict[int, int] = {}
        self.load()

    def load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, list):
                    self.mappings = [m for m in data if self._is_valid(m)]
            except Exception as e:
                logger.error(f"Ошибка загрузки файла маппингов {self.path}: {e}")
        self._rebuild_index()

    @staticmethod
    def _is_valid(m) -> bool:
        return (
            isinstance(m, dict)
            and isinstance(m.get('telegram_chat_id'), int)
            and isinstance(m.get('vk_chat_id'), int)
        )

    def _rebuild_index(self):
        self.tg_to_vk.clear()
        self.vk_to_tg.clear()
        for m in self.mappings:
            self.tg_to_vk[m['telegram_chat_id']] = m['vk_chat_id']
            self.vk_to_tg[m['vk_chat_id']] = m['telegram_chat_id']

    def _save_sync(self):
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.mappings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    async def save(self):
        async with self._lock:
            await asyncio.to_thread(self._save_sync)

    def get_vk_peer(self, tg_chat_id: int) -> Optional[int]:
        return self.tg_to_vk.get(tg_chat_id)

    def get_tg_chat(self, vk_peer_id: int) -> Optional[int]:
        return self.vk_to_tg.get(vk_peer_id)

    def find_by_tg(self, tg_chat_id: int) -> Optional[dict]:
        for m in self.mappings:
            if m['telegram_chat_id'] == tg_chat_id:
                return m
        return None

    def find_by_vk(self, vk_chat_id: int) -> Optional[dict]:
        for m in self.mappings:
            if m['vk_chat_id'] == vk_chat_id:
                return m
        return None

    async def add(self, name: str, tg_chat_id: int, vk_chat_id: int) -> Tuple[bool, str]:
        """Добавить пару чатов. Возвращает (ok, сообщение)."""
        if self.find_by_tg(tg_chat_id):
            return False, f"Чат Telegram {tg_chat_id} уже привязан к другой паре."
        if self.find_by_vk(vk_chat_id):
            return False, f"Чат VK {vk_chat_id} уже привязан к другой паре."
        self.mappings.append({
            'name': name or f"pair_{len(self.mappings) + 1}",
            'telegram_chat_id': tg_chat_id,
            'vk_chat_id': vk_chat_id,
            'added_at': int(time.time()),
        })
        self._rebuild_index()
        await self.save()
        return True, "Пара чатов добавлена."

    async def remove(self, tg_chat_id: int = None, vk_chat_id: int = None) -> Tuple[bool, str]:
        removed = None
        for m in list(self.mappings):
            if (tg_chat_id is not None and m['telegram_chat_id'] == tg_chat_id) or \
               (vk_chat_id is not None and m['vk_chat_id'] == vk_chat_id):
                removed = m
                break
        if not removed:
            return False, "Пара не найдена."
        self.mappings.remove(removed)
        self._rebuild_index()
        await self.save()
        return True, f"Пара «{removed.get('name', '')}» удалена."

    def list_mappings(self) -> List[dict]:
        return list(self.mappings)


class PairingTokenStore:
    """Хранилище одноразовых токенов сопряжения до их истечения."""

    def __init__(self):
        self._tokens: Dict[str, dict] = {}

    def create(self, telegram_chat_id: int, name: str, ttl_seconds: int) -> str:
        self._purge_expired()
        while True:
            token = f"PAIR-{secrets.token_hex(16).upper()}"
            if token not in self._tokens:
                break
        self._tokens[token] = {
            'telegram_chat_id': telegram_chat_id,
            'name': name,
            'expires_at': time.time() + ttl_seconds,
        }
        return token

    def consume(self, token: str) -> Optional[dict]:
        self._purge_expired()
        return self._tokens.pop(token.upper(), None)

    def _purge_expired(self):
        now = time.time()
        self._tokens = {
            token: pairing for token, pairing in self._tokens.items()
            if pairing['expires_at'] > now
        }


class QueueStore:
    """Надёжная очередь исходящих сообщений (persist-first).

    Каждая запись создаётся на диске ДО попытки отправки и удаляется только
    после успешной доставки. Записи с ошибкой остаются в очереди и
    периодически повторяются. Если процесс упадёт между созданием записи
    и отправкой — сообщение всё равно будет доставлено при следующем прогоне.
    """

    def __init__(self, path: str):
        self.path = path          # каталог для файлов сообщений
        self.index_path = os.path.join(path, 'index.json')
        self._lock = asyncio.Lock()
        self.items: Dict[str, dict] = {}
        self._load_sync()

    def _load_sync(self):
        os.makedirs(self.path, exist_ok=True)
        if os.path.exists(self.index_path):
            try:
                with open(self.index_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.items = data
            except Exception as e:
                logger.error(f"Ошибка загрузки индекса очереди: {e}")

    def _save_sync(self):
        tmp = self.index_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.items, f, ensure_ascii=False)
        os.replace(tmp, self.index_path)

    async def add(self, direction: str, payload: dict, pair_name: str = '') -> str:
        """Положить сообщение в очередь. Возвращает id записи."""
        msg_id = uuid.uuid4().hex[:12]
        item = {
            'id': msg_id,
            'direction': direction,   # 'tg_to_vk' | 'vk_to_tg'
            'payload': payload,
            'pair_name': pair_name,
            'created_at': int(time.time()),
            'attempts': 0,
            'last_error': '',
            'next_try': 0,
        }
        async with self._lock:
            self.items[msg_id] = item
            await asyncio.to_thread(self._save_sync)
        return msg_id

    def pending_ids(self) -> List[str]:
        now = time.time()
        return [i for i, it in self.items.items() if it.get('next_try', 0) <= now]

    def get(self, msg_id: str) -> Optional[dict]:
        return self.items.get(msg_id)

    async def remove(self, msg_id: str) -> Optional[dict]:
        """Удалить запись очереди и вернуть её для очистки вложений."""
        async with self._lock:
            item = self.items.pop(msg_id, None)
            if item is None:
                return None
            try:
                await asyncio.to_thread(self._save_sync)
            except Exception:
                self.items[msg_id] = item
                raise
        return item

    async def mark_done(self, msg_id: str):
        async with self._lock:
            if msg_id in self.items:
                del self.items[msg_id]
                await asyncio.to_thread(self._save_sync)

    async def mark_failed(self, msg_id: str, error: str, base_delay: float = 5.0,
                          max_delay: float = 600.0):
        async with self._lock:
            it = self.items.get(msg_id)
            if not it:
                return
            it['attempts'] = it.get('attempts', 0) + 1
            it['last_error'] = str(error)[:300]
            delay = min(base_delay * (2 ** min(it['attempts'], 7)), max_delay)
            it['next_try'] = time.time() + delay
            await asyncio.to_thread(self._save_sync)

    async def set_next_try(self, msg_id: str, ts: float):
        async with self._lock:
            it = self.items.get(msg_id)
            if it:
                it['next_try'] = ts
                await asyncio.to_thread(self._save_sync)

    def stats(self) -> dict:
        return {
            'pending': len(self.items),
            'oldest': min((it['created_at'] for it in self.items.values()), default=None),
        }

    def all_items(self) -> List[dict]:
        return sorted(self.items.values(), key=lambda x: x.get('created_at', 0))
