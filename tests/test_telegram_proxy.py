import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import BridgeBot


class TelegramProxyTests(unittest.TestCase):
    def test_downloads_telegram_file_through_bot_session(self):
        bot = BridgeBot.__new__(BridgeBot)

        async def download_file(file_path, destination):
            destination.write(b'telegram file')

        bot.tg_bot = SimpleNamespace(
            download_file=AsyncMock(side_effect=download_file))

        result = asyncio.run(bot._download_tg_file('documents/file.dat'))

        self.assertEqual(result, b'telegram file')
        bot.tg_bot.download_file.assert_awaited_once()
        self.assertEqual(
            bot.tg_bot.download_file.await_args.args[0], 'documents/file.dat')