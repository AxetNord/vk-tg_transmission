import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import BridgeBot


class TelegramProxyTests(unittest.TestCase):
    def test_syncs_current_default_command_menu(self):
        bot = BridgeBot.__new__(BridgeBot)
        bot.tg_bot = SimpleNamespace(set_my_commands=AsyncMock())

        asyncio.run(bot._sync_telegram_commands())

        call = bot.tg_bot.set_my_commands.await_args
        commands = call.args[0]
        command_names = [command.command for command in commands]
        self.assertIn('roll', command_names)
        self.assertNotIn('addpair', command_names)
        self.assertEqual(len(command_names), len(set(command_names)))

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