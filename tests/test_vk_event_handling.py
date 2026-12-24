import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from vk_api.bot_longpoll import VkBotMessageEvent
from vk_api.longpoll import Event

from bot import BridgeBot


class VkEventHandlingTests(unittest.TestCase):
    def test_queues_telegram_media_group_as_one_vk_message(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.chats = Mock()
        bot.chats.get_vk_peer.return_value = 2000000001
        bot.chats.find_by_tg.return_value = {'name': 'Test chat'}
        bot.queue = SimpleNamespace(add=AsyncMock())
        bot._seen_tg = set()
        bot._seen_order = []
        bot._tg_media_groups = {}
        bot._tg_media_group_tasks = {}
        bot._serialize_tg_message = AsyncMock(side_effect=[
            {
                'text': '👤 Test User',
                'attachments': [{'kind': 'photo', 'path': 'first.jpg'}],
            },
            {
                'text': '👤 Test User\ncaption',
                'attachments': [{'kind': 'photo', 'path': 'second.jpg'}],
            },
        ])

        async def submit_album():
            with patch('bot.TELEGRAM_MEDIA_GROUP_DELAY_SECONDS', 0.01):
                await bot.handle_telegram_message(SimpleNamespace(
                    chat=SimpleNamespace(id=-100123),
                    message_id=1,
                    media_group_id='album-1',
                    text=None,
                    caption=None,
                    sender_bot=False,
                ))
                await bot.handle_telegram_message(SimpleNamespace(
                    chat=SimpleNamespace(id=-100123),
                    message_id=2,
                    media_group_id='album-1',
                    text=None,
                    caption='caption',
                    sender_bot=False,
                ))
                await asyncio.sleep(0.03)

        asyncio.run(submit_album())

        bot.queue.add.assert_awaited_once_with(
            'tg_to_vk',
            {
                'text': '👤 Test User\ncaption',
                'attachments': [
                    {'kind': 'photo', 'path': 'first.jpg'},
                    {'kind': 'photo', 'path': 'second.jpg'},
                ],
                'vk_peer': 2000000001,
            },
            'Test chat',
        )

    def test_splits_wall_post_text_and_groups_nested_photos(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.tg_bot = SimpleNamespace(
            send_message=AsyncMock(),
            send_photo=AsyncMock(),
            send_media_group=AsyncMock(),
        )
        bot._http_get = AsyncMock(side_effect=[
            b'photo data', b'second photo data',
            b'repost photo data', b'second repost photo data',
        ])
        post_text = 'A' * 5000
        repost_text = 'B' * 5000

        def photo(url):
            return {
                'type': 'photo',
                'photo': {'sizes': [{
                    'url': url,
                    'width': 100,
                    'height': 100,
                }]},
            }

        wall_attachment = {
            'type': 'wall',
            'wall': {
                'text': post_text,
                'attachments': [
                    photo('https://vk.example/post.jpg'),
                    photo('https://vk.example/post-2.jpg'),
                ],
                'copy_history': [{
                    'text': repost_text,
                    'attachments': [
                        photo('https://vk.example/repost.jpg'),
                        photo('https://vk.example/repost-2.jpg'),
                    ],
                }],
            },
        }

        asyncio.run(bot._deliver_vk_to_tg({
            'payload': {
                'tg_chat': -100123,
                'text': '👤 Сообщество',
                'attachments': [wall_attachment],
            },
        }))

        sent_text = [call.args[1] for call in bot.tg_bot.send_message.await_args_list]
        self.assertTrue(all(
            len(text.encode('utf-16-le')) // 2 <= 4096
            for text in sent_text
        ))
        combined_text = ''.join(sent_text)
        self.assertIn(post_text, combined_text)
        self.assertIn(repost_text, combined_text)
        self.assertEqual(bot.tg_bot.send_photo.await_count, 0)
        media_groups = [
            call.kwargs['media']
            for call in bot.tg_bot.send_media_group.await_args_list
        ]
        self.assertEqual([len(group) for group in media_groups], [4])

    def test_groups_vk_photos_in_albums_of_at_most_ten(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.tg_bot = SimpleNamespace(
            send_message=AsyncMock(),
            send_photo=AsyncMock(),
            send_media_group=AsyncMock(),
        )
        bot._http_get = AsyncMock(side_effect=[b'photo data'] * 11)
        attachments = [{
            'type': 'photo',
            'photo': {'sizes': [{
                'url': f'https://vk.example/photo-{index}.jpg',
                'width': 100,
                'height': 100,
            }]},
        } for index in range(11)]

        asyncio.run(bot._deliver_vk_to_tg({
            'payload': {
                'tg_chat': -100123,
                'text': '',
                'attachments': attachments,
            },
        }))

        media_groups = [
            call.kwargs['media']
            for call in bot.tg_bot.send_media_group.await_args_list
        ]
        self.assertEqual([len(group) for group in media_groups], [10])
        bot.tg_bot.send_photo.assert_awaited_once()

    def test_splits_long_vk_text_and_sends_attachments_separately(self):
        bot = BridgeBot.__new__(BridgeBot)
        calls = []
        bot.tg_bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=lambda chat_id, text: calls.append(
                ('text', chat_id, text))),
        )
        bot._forward_vk_attachment_to_tg = AsyncMock(
            side_effect=lambda attachment, chat_id, photo_batch: calls.append(
                ('attachment', chat_id, attachment)))
        text = '👤 Test User\n' + ('слово ' * 1200)
        attachment = {'type': 'photo', 'photo': {'id': 1}}

        asyncio.run(bot._deliver_vk_to_tg({
            'payload': {
                'tg_chat': -100123,
                'text': text,
                'attachments': [attachment],
            },
        }))

        text_calls = [call for call in calls if call[0] == 'text']
        self.assertGreater(len(text_calls), 1)
        self.assertEqual(''.join(call[2] for call in text_calls), text)
        self.assertTrue(all(
            len(call[2].encode('utf-16-le')) // 2 <= 4096
            for call in text_calls
        ))
        self.assertEqual(calls[-1], ('attachment', -100123, attachment))

    def test_uploads_photos_and_documents_with_vk_api_parameters(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.vk_upload = SimpleNamespace(
            photo_messages=Mock(return_value=[{'owner_id': 7, 'id': 8}]),
            document_message=Mock(return_value={
                'doc': {'owner_id': 9, 'id': 10},
            }),
        )
        bot._send_vk_raw = Mock()
        with tempfile.TemporaryDirectory() as temp_dir:
            photo_path = os.path.join(temp_dir, 'photo.png')
            document_path = os.path.join(temp_dir, 'document.pdf')
            with open(photo_path, 'wb') as photo_file:
                photo_file.write(b'photo data')
            with open(document_path, 'wb') as document_file:
                document_file.write(b'document data')

            asyncio.run(bot._deliver_tg_to_vk({
                'payload': {
                    'vk_peer': 2000000001,
                    'text': 'files',
                    'attachments': [
                        {'kind': 'photo', 'path': photo_path, 'filename': 'photo.png'},
                        {'kind': 'doc', 'path': document_path, 'filename': 'document.pdf'},
                    ],
                },
            }))

        bot.vk_upload.photo_messages.assert_called_once_with(
            photos=photo_path,
            peer_id=2000000001,
        )
        bot.vk_upload.document_message.assert_called_once_with(
            peer_id=2000000001,
            doc=document_path,
            title='document.pdf',
        )
        bot._send_vk_raw.assert_called_once_with(
            2000000001,
            'files',
            ['photo7_8', 'doc9_10'],
        )

    def test_uploads_video_as_document_with_community_vk_uploader(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.vk_upload = SimpleNamespace(document_message=Mock(return_value={
            'doc': {'owner_id': 7, 'id': 8},
        }))
        bot._send_vk_raw = Mock()
        with tempfile.TemporaryDirectory() as temp_dir:
            video_path = os.path.join(temp_dir, 'video.mp4')
            with open(video_path, 'wb') as video_file:
                video_file.write(b'video data')

            asyncio.run(bot._deliver_tg_to_vk({
                'payload': {
                    'vk_peer': 2000000001,
                    'text': 'video',
                    'attachments': [{
                        'kind': 'video',
                        'path': video_path,
                        'filename': 'video.mp4',
                    }],
                },
            }))

        bot.vk_upload.document_message.assert_called_once_with(
            peer_id=2000000001,
            doc=video_path,
            title='video.mp4',
        )
        bot._send_vk_raw.assert_called_once_with(
            2000000001,
            'video',
            ['doc7_8'],
        )

    def test_vk_roll_command_is_answered_without_forwarding(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot._send_vk_raw = Mock()

        handled = asyncio.run(bot._handle_vk_control_event(
            SimpleNamespace(text='20А 3+ 3+ 2+'), 2000000001, {}))

        self.assertTrue(handled)
        bot._send_vk_raw.assert_called_once()
        self.assertEqual(bot._send_vk_raw.call_args.args[0], 2000000001)
        self.assertIn('Неспасённые ранения:', bot._send_vk_raw.call_args.args[1])

    def test_telegram_roll_handler_returns_simulation(self):
        bot = BridgeBot.__new__(BridgeBot)
        message = SimpleNamespace(text='20А 3+ 3+ 2+', answer=AsyncMock())

        asyncio.run(bot.cmd_roll(message))

        response = message.answer.await_args.args[0]
        self.assertIn('Атаки: 20', response)
        self.assertIn('Неспасённые ранения:', response)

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

    def test_uses_bot_longpoll_message_without_fetching_missing_vk_message_id(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.chats = Mock()
        bot.chats.get_tg_chat.return_value = -100123
        bot.chats.find_by_vk.return_value = {'name': 'Test chat'}
        bot.queue = SimpleNamespace(add=AsyncMock())
        bot.vk = SimpleNamespace(
            messages=SimpleNamespace(getById=Mock()),
            users=SimpleNamespace(get=Mock(return_value=[{
                'first_name': 'Test',
                'last_name': 'User',
            }])),
        )
        bot._seen_vk = set()
        bot._seen_order = []
        event = VkBotMessageEvent({
            'type': 'message_new',
            'event_id': 'event-1',
            'object': {
                'message': {
                    'from_id': 42,
                    'peer_id': 2000000001,
                    'conversation_message_id': 55,
                    'text': 'hello',
                    'attachments': [],
                },
            },
            'group_id': 987654321,
        })

        asyncio.run(bot._handle_vk_event(event))

        bot.vk.messages.getById.assert_not_called()
        self.assertIn('vk:2000000001:55', bot._seen_vk)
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
