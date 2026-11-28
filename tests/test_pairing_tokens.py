import unittest
from unittest.mock import patch

from storage import PairingTokenStore


class PairingTokenStoreTests(unittest.TestCase):
    def test_token_is_consumed_only_once(self):
        store = PairingTokenStore()
        with patch('storage.time.time', return_value=100):
            token = store.create(-100123, 'Telegram group', 1800)
            pairing = store.consume(token.lower())
            second_use = store.consume(token)

        self.assertEqual(pairing['telegram_chat_id'], -100123)
        self.assertEqual(pairing['name'], 'Telegram group')
        self.assertIsNone(second_use)

    def test_expired_token_cannot_be_consumed(self):
        store = PairingTokenStore()
        with patch('storage.time.time', return_value=100):
            token = store.create(-100123, 'Telegram group', 30)
        with patch('storage.time.time', return_value=130):
            pairing = store.consume(token)

        self.assertIsNone(pairing)


if __name__ == '__main__':
    unittest.main()
