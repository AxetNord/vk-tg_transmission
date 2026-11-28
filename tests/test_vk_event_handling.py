import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from vk_api.bot_longpoll import VkBotMessageEvent
from vk_api.longpoll import Event

from bot import BridgeBot


class VkEventHandlingTests(unittest.TestCase):
    def test_pairs_vk_conversation_when_token_arrives_as_longpoll_event(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.pair_tokens = SimpleNamespace(consume=Mock(return_value={
            'telegram_chat_id': -100123,
            'name': 'Test chat',
        }))
        bot.chats = Mock()
        bot.chats.find_by_tg.return_value = None
        bot.chats.find_by_vk.return_value = None
        bot.chats.add = AsyncMock(return_value=(True, 'Беседа сопряжена.'))
        bot.tg_bot = SimpleNamespace(send_message=AsyncMock())
        bot._send_vk_raw = Mock()
        event = VkBotMessageEvent({
            'type': 'message_new',
            'object': {
                'message': {
                    'id': 123,
                    'from_id': 42,
                    'peer_id': 2000000001,
                    'text': 'PAIR-TESTTOKEN',
                    'attachments': [],
                },
            },
            'group_id': 987654321,
        })

        asyncio.run(bot._handle_vk_event(event))

        bot.chats.add.assert_awaited_once_with('Test chat', -100123, 2000000001)
        bot._send_vk_raw.assert_called_once_with(
            2000000001,
            '✅ Беседа сопряжена.',
        )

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
