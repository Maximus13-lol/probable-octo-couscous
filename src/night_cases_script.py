"""Bounded chapter generation and a local, attributed extractive reserve."""
from __future__ import annotations

import json
import re
import signal

import requests
from contextlib import contextmanager

from . import facts, gemini, long_dossier, openrouter
from .utils import env, log


class ProviderTimeout(RuntimeError):
    pass


@contextmanager
def provider_timeout(seconds: int):
    def expire(*_):
        raise ProviderTimeout(f"прошло {seconds} с")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def generate_chapter(prompt, validate, unavailable):
    providers = (
        ("Gemini", env("GEMINI_API_KEY"), 55,
         lambda question: gemini._generate_gemini(question, 0.55, True, budget=45)),
        ("OpenRouter", openrouter.available(), 70,
         lambda question: openrouter.generate(question, 0.55, True)),
    )
    for name, enabled, seconds, generate in providers:
        if not enabled or name in unavailable:
            continue
        try:
            with provider_timeout(seconds):
                question = prompt
                for _ in range(2):
                    try:
                        data = gemini._extract_json(generate(question))
                    except json.JSONDecodeError:
                        question = prompt + "\nВерни строго валидный JSON."
                        continue
                    if not (problem := validate(data)):
                        return data
                    question = prompt + f"\nИсправь предыдущий ответ: {problem}."
        except (RuntimeError, ValueError) as exc:
            unavailable.add(name)
            log.warning("Сценарий: %s недоступен (%s)", name, str(exc)[:155])
    return None


def russian_source(title: str) -> dict | None:
    pages = long_dossier.wiki(titles=title, redirects=1, prop="langlinks", lllang="ru")["pages"]
    links = pages[0].get("langlinks", [])
    if not links:
        return None
    response = requests.get(facts.API.format(lang="ru"), headers=facts.UA, timeout=(10, 25), params={
        "action": "query", "format": "json", "formatversion": 2, "titles": links[0]["title"],
        "redirects": 1, "prop": "extracts|info", "exsectionformat": "plain",
        "explaintext": 1, "inprop": "url",
    })
    response.raise_for_status()
    page = response.json()["query"]["pages"][0]
    return {"title": page["title"], "url": page["fullurl"], "extract": page.get("extract", "")}


def local_chapters(source: dict, titles: tuple[str, ...]) -> list[dict]:
    paragraphs = (line.strip() for line in source["extract"].splitlines())
    words = []
    for line in paragraphs:
        if line.casefold() in {"см. также", "примечания", "литература", "ссылки", "библиография"}:
            break
        if len(line.split()) >= 12 and re.search(r"[а-яё]", line, re.I):
            words.extend(line.split())
    chapters = []
    for title in titles:
        shots = []
        for shot in range(12):
            minimum = 29
            if len(words) < minimum:
                raise ValueError("В русской справке мало материала для резервного сценария")
            cut = next((i for i in range(35, minimum - 1, -1)
                        if i <= len(words) and re.search(r"[.!?;:]$", words[i - 1])), min(30, len(words)))
            text = " ".join(words[:cut])
            del words[:cut]
            caption = " ".join(text.split()[:5]).strip(" ,;:.—")
            shots.append({"text": text, "caption": caption or title,
                          "prompt": f"Historical documentary about {source['title']}, {title}, scene {shot + 1}"})
        chapters.append({"shots": shots})
    return chapters
