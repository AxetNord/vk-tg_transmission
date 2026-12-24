import unittest

from warhammer import parse_attack, simulate_attacks


class WarhammerRollTests(unittest.TestCase):
    def test_parses_cyrillic_and_latin_attack_notation(self):
        self.assertEqual(parse_attack('20А 3+ 3+ 2+'), (20, 3, 3, 2))
        self.assertEqual(parse_attack('4a 2+ 4+ 3+'), (4, 2, 4, 3))

    def test_simulates_only_required_rolls_and_counts_failed_saves(self):
        rolls = iter([3, 4, 1, 2, 3, 6, 1])

        result = simulate_attacks(3, 3, 3, 2, lambda: next(rolls))

        self.assertEqual(
            (result.attacks, result.hits, result.wounds, result.unsaved_wounds),
            (3, 2, 2, 2),
        )
        with self.assertRaises(StopIteration):
            next(rolls)

    def test_rejects_invalid_thresholds_and_excessive_attacks(self):
        with self.assertRaises(ValueError):
            parse_attack('20А 7+ 3+ 2+')
        with self.assertRaises(ValueError):
            parse_attack('1001А 3+ 3+ 2+')

if __name__ == '__main__':
    unittest.main()