"""Simple, independently testable Warhammer 40,000 attack rolls."""

import random
import re
from dataclasses import dataclass
from typing import Callable, Optional


DIE_SIDES = 6
MAX_ATTACKS = 1000
ATTACK_PATTERN = re.compile(
    r'\s*(\d+)\s*[aAаА]\s+([1-6])\+\s+([1-6])\+\s+([1-6])\+\s*'
)


@dataclass(frozen=True)
class AttackResult:
    attacks: int
    hits: int
    wounds: int
    unsaved_wounds: int


def parse_attack(text: str) -> tuple[int, int, int, int]:
    match = ATTACK_PATTERN.fullmatch(text)
    if not match:
        raise ValueError("Формат: <число>А <попадание>+ <ранение>+ <сейв>+")

    attacks, hit_on, wound_on, save_on = map(int, match.groups())
    if not 1 <= attacks <= MAX_ATTACKS:
        raise ValueError(f"Число атак должно быть от 1 до {MAX_ATTACKS}.")
    return attacks, hit_on, wound_on, save_on


def simulate_attacks(
        attacks: int,
        hit_on: int,
        wound_on: int,
        save_on: int,
        roll_die: Optional[Callable[[], int]] = None) -> AttackResult:
    """Simulate hit, wound, and save rolls; each failed save deals one wound."""
    if roll_die is None:
        roll_die = lambda: random.randint(1, DIE_SIDES)

    hits = 0
    wounds = 0
    unsaved_wounds = 0
    for _ in range(attacks):
        if roll_die() < hit_on:
            continue
        hits += 1
        if roll_die() < wound_on:
            continue
        wounds += 1
        if roll_die() < save_on:
            unsaved_wounds += 1

    return AttackResult(attacks, hits, wounds, unsaved_wounds)


def roll_attack_text(text: str) -> str:
    attacks, hit_on, wound_on, save_on = parse_attack(text)
    result = simulate_attacks(attacks, hit_on, wound_on, save_on)
    return (
        f"🎲 Атаки: {result.attacks}\n"
        f"Попадания: {result.hits}\n"
        f"Ранения: {result.wounds}\n"
        f"Неспасённые ранения: {result.unsaved_wounds}"
    )