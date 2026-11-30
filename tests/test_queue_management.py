import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bot import BridgeBot
from storage import QueueStore


class QueueManagementTests(unittest.TestCase):
    def test_queue_command_lists_items_by_page(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bot = BridgeBot.__new__(BridgeBot)
            bot.queue = QueueStore(temp_dir)
            bot._is_admin = Mock(return_value=True)
            message = SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                answer=AsyncMock(),
            )
            ids = [
                asyncio.run(bot.queue.add(
                    'vk_to_tg', {'text': f'queued message {index}'}, 'test pair'))
                for index in range(11)
            ]

            asyncio.run(bot.cmd_queue(message, SimpleNamespace(args='2')))

            response = message.answer.await_args.args[0]
            self.assertIn('страница 2/2', response)
            self.assertIn(ids[10], response)
            self.assertNotIn(ids[0], response)
            self.assertIn('queued message 10', response)

    def test_delqueue_removes_record_and_payload_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            queue_dir = os.path.join(temp_dir, 'queue')
            attachment_path = os.path.join(temp_dir, 'attachment.jpg')
            with open(attachment_path, 'wb') as attachment_file:
                attachment_file.write(b'image data')

            bot = BridgeBot.__new__(BridgeBot)
            bot.queue = QueueStore(queue_dir)
            bot._is_admin = Mock(return_value=True)
            message = SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                answer=AsyncMock(),
            )
            message_id = asyncio.run(bot.queue.add(
                'tg_to_vk',
                {'text': 'queued message', 'attachments': [{'path': attachment_path}]},
                'test pair',
            ))

            asyncio.run(bot.cmd_delqueue(
                message, SimpleNamespace(args=message_id.upper())))

            self.assertIsNone(bot.queue.get(message_id))
            self.assertIsNone(QueueStore(queue_dir).get(message_id))
            self.assertFalse(os.path.exists(attachment_path))
            self.assertIn('удалено из очереди', message.answer.await_args.args[0])

    def test_vk_admin_can_view_and_delete_queue_item(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bot = BridgeBot.__new__(BridgeBot)
            bot.queue = QueueStore(temp_dir)
            bot._is_vk_admin = Mock(return_value=True)
            bot._send_vk_raw = Mock()
            message_id = asyncio.run(bot.queue.add(
                'vk_to_tg', {'text': 'queued message'}, 'test pair'))
            peer_id = 2000000001

            asyncio.run(bot._handle_vk_control_event(
                SimpleNamespace(text='/queue', from_id=42), peer_id, {}))
            bot._send_vk_raw.assert_called_once()
            self.assertIn(message_id, bot._send_vk_raw.call_args.args[1])

            bot._send_vk_raw.reset_mock()
            asyncio.run(bot._handle_vk_control_event(
                SimpleNamespace(text=f'/delqueue {message_id}', from_id=42),
                peer_id,
                {},
            ))

            self.assertIsNone(bot.queue.get(message_id))
            self.assertIn('удалено из очереди', bot._send_vk_raw.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
