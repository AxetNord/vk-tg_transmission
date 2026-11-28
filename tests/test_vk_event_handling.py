import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from vk_api.longpoll import Event

from bot import BridgeBot


class VkEventHandlingTests(unittest.TestCase):
    def test_handles_longpoll_event_with_list_raw(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.chats = Mock()
        bot.chats.get_tg_chat.return_value = -100123
        bot.chats.find_by_vk.return_value = {'name': 'Test chat'}
        bot.queue = SimpleNamespace(add=AsyncMock())
        bot.vk = SimpleNamespace(
            messages=SimpleNamespace(
                getById=Mock(return_value={
                    'items': [{
                        'from_id': 42,
                        'text': 'hello',
                        'attachments': [],
                    }],
                }),
            ),
            users=SimpleNamespace(
                get=Mock(return_value=[{
                    'first_name': 'Test',
                    'last_name': 'User',
                }]),
            ),
        )
        bot._seen_vk = set()
        bot._seen_order = []
        event = Event([4, 123, 0, 2000000001, 1700000000, 'hello', {'from': '42'}, [], 0])

        asyncio.run(bot._handle_vk_event(event))

        bot.vk.messages.getById.assert_called_once_with(
            peer_id=2000000001,
            message_ids=[123],
            extended=1,
            rev=1,
        )
        bot.queue.add.assert_awaited_once_with(
            'vk_to_tg',
            {
                'tg_chat': -100123,
                'text': '👤 Test User\nhello',
                'attachments': [],
            },
            'Test chat',
        )


if __name__ == '__main__':
    unittest.main()
