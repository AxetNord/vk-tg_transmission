import unittest
from unittest.mock import patch

from warhammer import (
    ATTACK_PATTERN,
    AttackResult,
    parse_attack,
    roll_attack_text,
    simulate_attacks,
)


class WarhammerRollTests(unittest.TestCase):
    def test_parses_cyrillic_and_latin_attack_notation(self):
        simple = parse_attack('20А 3+ 3+ 2+')
        self.assertEqual((simple.attacks, simple.hit.threshold), (20, 3))
        self.assertEqual(parse_attack('4a 2+ 4+ 3+').attacks, 4)

    def test_parses_rerolls_critical_thresholds_and_distribution_flag(self):
        text = '60A! 2+ rr1 с5+ 3+ rr0 с6+ 3+ rr-0'

        spec = parse_attack(text)

        self.assertTrue(ATTACK_PATTERN.fullmatch(text))
        self.assertFalse(ATTACK_PATTERN.match(text + ' extra'))
        self.assertTrue(spec.show_distribution)
        self.assertEqual((spec.hit.reroll, spec.hit.reroll_value), ('face', 1))
        self.assertEqual(spec.hit.critical_on, 5)
        self.assertEqual(spec.wound.reroll, 'failed')
        self.assertEqual(spec.wound.critical_on, 6)
        self.assertEqual(spec.save.reroll, 'successful')

    def test_simulates_rerolls_criticals_and_hit_roll_distribution(self):
        spec = parse_attack('3A! 2+ rr1 c5+ 3+ rr0 c6+ 3+ rr-0')
        rolls = iter([1, 5, 2, 6, 3, 1, 4, 3, 1, 6, 6, 2])

        result = simulate_attacks(spec, lambda: next(rolls))

        self.assertEqual(
            (result.hits, result.wounds, result.unsaved_wounds,
             result.critical_hits, result.critical_wounds),
            (3, 3, 3, 2, 2),
        )
        self.assertEqual(result.hit_roll_distribution, (1, 0, 0, 1, 1, 1))
        with self.assertRaises(StopIteration):
            next(rolls)

    def test_formats_all_six_hit_roll_values_when_requested(self):
        result = AttackResult(60, 50, 40, 20, 5, 3, (10, 10, 10, 10, 10, 10))
        with patch('warhammer.simulate_attacks', return_value=result):
            output = roll_attack_text('60A! 2+ 3+ 3+')

        for face in range(1, 7):
            self.assertIn(f'{face} - 10', output)

    def test_rejects_invalid_thresholds_and_excessive_attacks(self):
        with self.assertRaises(ValueError):
            parse_attack('20А 7+ 3+ 2+')
        with self.assertRaises(ValueError):
            parse_attack('1001А 3+ 3+ 2+')

if __name__ == '__main__':
    unittest.main()