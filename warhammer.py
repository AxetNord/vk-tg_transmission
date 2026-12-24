"""Configurable D6 attack rolls for Warhammer 40,000."""

import random
import re
from dataclasses import dataclass
from typing import Callable, Optional


DIE_SIDES = 6
MAX_ATTACKS = 1000
_STAGE_PATTERN = r'[1-6]\+(?:\s+rr(?:-0|0|[1-6]))?(?:\s+[cс][1-6]\+)?'
ATTACK_PATTERN = re.compile(
    rf'^\s*\d+\s*[aAаА]!?\s+(?:{_STAGE_PATTERN}\s+){{2}}'
    rf'{_STAGE_PATTERN}\s*$'
)
_ATTACK_COUNT_PATTERN = re.compile(r'^(\d+)[aAаА](!?)$')
_THRESHOLD_PATTERN = re.compile(r'^([1-6])\+$')
_CRITICAL_PATTERN = re.compile(r'^[cс]([1-6])\+$', re.IGNORECASE)


@dataclass(frozen=True)
class RollRule:
    threshold: int
    reroll: Optional[str] = None
    reroll_value: Optional[int] = None
    critical_on: Optional[int] = None


@dataclass(frozen=True)
class AttackSpec:
    attacks: int
    show_distribution: bool
    hit: RollRule
    wound: RollRule
    save: RollRule


@dataclass(frozen=True)
class AttackResult:
    attacks: int
    hits: int
    wounds: int
    unsaved_wounds: int
    critical_hits: int
    critical_wounds: int
    hit_roll_distribution: tuple[int, ...]


def parse_attack(text: str) -> AttackSpec:
    tokens = text.split()
    if len(tokens) < 4:
        raise ValueError(_format_error())

    count_match = _ATTACK_COUNT_PATTERN.fullmatch(tokens[0])
    if not count_match:
        raise ValueError(_format_error())
    attacks = int(count_match.group(1))
    if not 1 <= attacks <= MAX_ATTACKS:
        raise ValueError(f"Число атак должно быть от 1 до {MAX_ATTACKS}.")

    rules = []
    index = 1
    for stage_index in range(3):
        if index >= len(tokens):
            raise ValueError(_format_error())
        threshold_match = _THRESHOLD_PATTERN.fullmatch(tokens[index])
        if not threshold_match:
            raise ValueError(_format_error())
        threshold = int(threshold_match.group(1))
        index += 1

        reroll = None
        reroll_value = None
        if index < len(tokens) and tokens[index].lower().startswith('rr'):
            reroll_token = tokens[index].lower()[2:]
            if reroll_token == '0':
                reroll = 'failed'
            elif reroll_token == '-0':
                reroll = 'successful'
            elif reroll_token in {'1', '2', '3', '4', '5', '6'}:
                reroll = 'face'
                reroll_value = int(reroll_token)
            else:
                raise ValueError(_format_error())
            index += 1

        critical_on = None
        if index < len(tokens):
            critical_match = _CRITICAL_PATTERN.fullmatch(tokens[index])
            if critical_match:
                critical_on = int(critical_match.group(1))
                index += 1
        if stage_index == 2 and critical_on is not None:
            raise ValueError("Криты можно задавать только для попаданий и ранений.")

        rules.append(RollRule(threshold, reroll, reroll_value, critical_on))

    if index != len(tokens):
        raise ValueError(_format_error())
    return AttackSpec(
        attacks=attacks,
        show_distribution=count_match.group(2) == '!',
        hit=rules[0],
        wound=rules[1],
        save=rules[2],
    )


def _format_error() -> str:
    return (
        "Формат: <число>А[!] <попадание>+ [rrN] [cN+] "
        "<ранение>+ [rrN] [cN+] <сейв>+ [rrN]"
    )


def _roll_once(rule: RollRule, roll_die: Callable[[], int]) -> tuple[int, list[int]]:
    first_roll = roll_die()
    rolls = [first_roll]
    should_reroll = (
        (rule.reroll == 'failed' and first_roll < rule.threshold)
        or (rule.reroll == 'successful' and first_roll >= rule.threshold)
        or (rule.reroll == 'face' and first_roll == rule.reroll_value)
    )
    result = roll_die() if should_reroll else first_roll
    if should_reroll:
        rolls.append(result)
    return result, rolls


def simulate_attacks(
        spec: AttackSpec,
        roll_die: Optional[Callable[[], int]] = None) -> AttackResult:
    """Simulate each stage; rerolled dice are never rerolled again."""
    if roll_die is None:
        roll_die = lambda: random.randint(1, DIE_SIDES)

    hits = 0
    wounds = 0
    unsaved_wounds = 0
    critical_hits = 0
    critical_wounds = 0
    hit_roll_distribution = [0] * DIE_SIDES

    for _ in range(spec.attacks):
        hit_roll, hit_dice = _roll_once(spec.hit, roll_die)
        for die in hit_dice:
            hit_roll_distribution[die - 1] += 1
        if hit_roll < spec.hit.threshold:
            continue
        hits += 1
        if spec.hit.critical_on and hit_roll >= spec.hit.critical_on:
            critical_hits += 1

        wound_roll, _ = _roll_once(spec.wound, roll_die)
        if wound_roll < spec.wound.threshold:
            continue
        wounds += 1
        if spec.wound.critical_on and wound_roll >= spec.wound.critical_on:
            critical_wounds += 1

        save_roll, _ = _roll_once(spec.save, roll_die)
        if save_roll < spec.save.threshold:
            unsaved_wounds += 1

    return AttackResult(
        attacks=spec.attacks,
        hits=hits,
        wounds=wounds,
        unsaved_wounds=unsaved_wounds,
        critical_hits=critical_hits,
        critical_wounds=critical_wounds,
        hit_roll_distribution=tuple(hit_roll_distribution),
    )


def roll_attack_text(text: str) -> str:
    spec = parse_attack(text)
    result = simulate_attacks(spec)
    lines = [
        f"🎲 Атаки: {result.attacks}",
        f"Попадания: {result.hits}",
        f"Критические попадания: {result.critical_hits}",
        f"Ранения: {result.wounds}",
        f"Критические ранения: {result.critical_wounds}",
        f"Неспасённые ранения: {result.unsaved_wounds}",
    ]
    if spec.show_distribution:
        lines.append("Кубы попадания по значениям (с рероллами):")
        lines.extend(
            f"{face} - {count}"
            for face, count in enumerate(result.hit_roll_distribution, 1)
        )
    return '\n'.join(lines)