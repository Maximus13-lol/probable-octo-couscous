"""Editorial feedback and deterministic checks for Night Cases."""
from __future__ import annotations

import re
from collections import Counter

MEASUREMENT = re.compile(
    r"(?<!\w)(\d{1,4}(?:[.,]\d+)?(?:[ \u00a0]\d{3})?)\s*"
    r"(километр\w*|километрах|км|морских\s+миль|мил(?:ь|и|ю|ях|ями)|метр\w*|м)(?!\w)", re.I
)
YEAR = re.compile(r"(?<!\d)([12]\d{3})(?!\d)(?=\s*(?:[-‑–]\s*)?(?:год\w*|г\.|м\s+год\w*))", re.I)


def visual_facts(text: str) -> tuple[list[str], list[str]]:
    distances = []
    for value, units in MEASUREMENT.findall(text):
        unit = "км" if units.lower().startswith(("кило", "км")) else (
            "мор. миль" if units.lower().startswith("морских") else
            "миль" if units.lower().startswith("мил") else "м"
        )
        distances.append(f"{value} {unit}")
    return list(dict.fromkeys(distances))[:3], list(dict.fromkeys(YEAR.findall(text)))[:4]


def choose_graphics(shots: list[dict], occupied: set[int], rules: dict, history: Counter) -> dict[int, str]:
    counts = Counter()
    styles = {}
    recent = []
    for index, shot in enumerate(shots):
        text = shot["text"].lower()
        distances, years = visual_facts(text)
        if distances:
            styles[index] = "distance"
        elif index in occupied:
            recent.clear()
            continue
        else:
            candidates = ["document", "evidence", "chapter"]
            if years:
                candidates.insert(0, "timeline")
            if re.search(r"экспедиц|мор[еяю]|корабл|маршрут|порт|Арктик", text, re.I):
                candidates.insert(0, "navigation")
            styles[index] = min(candidates, key=lambda kind: (
                kind in recent, counts[kind] * 3 + 12 * history[kind] / max(1, history.total()) + candidates.index(kind)
            ))
        style = styles[index]
        counts[style] += 1
        recent = (recent + [style])[-rules["template_cooldown"]:]
    return styles


def opening_revisions(shots: list[dict], topic: str, rules: dict) -> dict[int, str]:
    edit = rules["franklin"]
    if topic != edit["topic"]:
        return {}
    positions = [i for i, shot in enumerate(shots) if re.search(edit["early_spoilers"], shot["text"], re.I)]
    return {i: edit["replacements"][n % len(edit["replacements"])] for n, i in enumerate(positions)}
