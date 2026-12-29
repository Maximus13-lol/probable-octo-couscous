"""story-writer: история 130–160 слов на русском с хуком-вопросом и развязкой."""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from . import facts, gemini, quality
from .demo import DEMO_STORY
from .trends import load_used_topics
from .uniqueness import stems
from .utils import USED_TOPICS_FILE, log, save_json

MIN_WORDS, MAX_WORDS = 100, 120   # ≈45–50 с озвучки: короче — выше досмотр
SECONDS = "45–50"                 # длительность для промпта; утренние форматы меняют (formats.py)
WORD_RE = re.compile(r"[\wЁё]+(?:[-’'][\wЁё]+)*", re.U)


def count_words(text: str) -> int:
    return len(WORD_RE.findall(text))


RELAXED_MIN_WORDS, RELAXED_MAX_WORDS = 85, 135


def _validate_relaxed(obj) -> str | None:
    """Допустимый минимум, если Gemini перегружен и идеальный вариант не получается:
    ролик выйдет чуть короче, но выйдет. Цифры/латиницу дочистит vosk_clean."""
    if not isinstance(obj, dict) or not obj.get("story") or not obj.get("title"):
        return "нет полей story/title"
    story = obj["story"].strip()
    n = count_words(story)
    if not RELAXED_MIN_WORDS <= n <= RELAXED_MAX_WORDS:
        return f"{n} слов"
    head = " ".join(story.split()[:28])
    if "?" not in head:
        return "нет вопроса в начале"
    if any(count_words(x) > 26 for x in re.split(r"(?<=[.!?…])\s+", story)):
        return "очень длинное предложение"
    return None


def _validate(obj) -> str | None:
    if not isinstance(obj, dict):
        return "ожидался объект"
    for key in ("title", "story", "description", "hashtags"):
        if not obj.get(key):
            return f"нет поля {key}"
    story = obj["story"].strip()
    n = count_words(story)
    if not MIN_WORDS <= n <= MAX_WORDS:
        return f"в истории {n} слов, нужно {MIN_WORDS}–{MAX_WORDS}"
    first = re.split(r"(?<=[.!?…])\s+", story, maxsplit=1)[0]
    if not first.endswith("?"):
        return "первое предложение должно быть хуком-вопросом и заканчиваться знаком «?»"
    if re.search(r"\d", story):
        return "в тексте есть цифры — напишите все числа и годы словами в правильном падеже"
    latin = re.findall(r"[A-Za-z]{2,}", story)
    if latin:
        return f"уберите латиницу (диктор её не прочтёт): {', '.join(sorted(set(latin))[:5])}"
    abbr = re.findall(r"\b[А-ЯЁA-Z]{2,}\b", story)
    if abbr:
        return f"уберите аббревиатуры (их плохо читает диктор): {', '.join(sorted(set(abbr)))}"
    if re.search(r"\b(т\.\s?е|т\.\s?д|т\.\s?п|др|г|гг|км|см)\.", story):
        return "уберите сокращения (т. е., г., км и т. п.) — пишите словами"
    long_sent = [s for s in re.split(r"(?<=[.!?…])\s+", story) if count_words(s) > 18]
    if long_sent:
        return f"слишком длинное предложение для слуха (>18 слов): «{long_sent[0][:60]}…»"
    if count_words(first) > 12:
        return "хук-вопрос слишком длинный (максимум 12 слов, он должен звучать за 3 секунды)"
    return None


MID_HOOK = """- Примерно в середине (после 45–60 слов) — одна короткая фраза-крючок, которая удерживает зрителя
  Назови новую улику и покажи, как она меняет первое объяснение.
"""


def _avoid_line() -> str:
    """Слова, на которых голос автора ошибается в ударении, — сценарист их обходит."""
    try:
        from .narration import voice_config
        words = (voice_config().get("qwen") or {}).get("avoid_words") or []
    except Exception:  # noqa: BLE001
        words = []
    if not words:
        return ""
    return ("\n- НЕ используй эти слова ни в какой форме (диктор произносит их неверно), замени синонимом или "
            "перестрой фразу: " + ", ".join(words) + ".")


def _extras(choice: dict) -> tuple[str, dict]:
    """Доп. требования к истории: справка-факты, рубрика, вывод от лица канала и вопрос зрителю."""
    parts, meta = [], {}
    if quality.on("facts"):
        art = facts.lookup(choice)
        meta["article"] = art
        meta["sources"] = facts.sources(choice, art)
        if art:
            parts.append("СПРАВКА (статья «" + art["title"] + "»). Опирайся на факты из неё: имена, даты, места. "
                         "Не выдумывай деталей, которых нет в справке или в общеизвестных источниках. Если справка "
                         "НЕ про эту тему — не используй её и верни reference_used=false:\n\"\"\"" +
                         art["extract"][:3500] + "\"\"\"")
    fmt = choice.get("format_spec")
    if fmt:  # утренняя рубрика: свой формат вместо обычной рубрики
        parts.append(fmt["prompt"].format(date=choice.get("date_ru", ""), year=choice.get("year", "")))
        meta["rubric"] = {"label": fmt["label"], "prompt": ""}
    rub = None if fmt else quality.rubric()
    if rub:
        meta["rubric"] = rub
        parts.append(f"Формат ролика — рубрика «{rub['label']}»: {rub['prompt']}")
    if quality.on("verdict"):
        # Вывод «Я думаю…» и вопрос «А вы как думаете?» в озвучке снижали лайки (2,3 → 1,0 на 100 просмотров)
        # и не давали комментариев — финал теперь держит фактом, а вопрос уходит в описание.
        meta["verdict"] = True
        if not fmt or fmt.get("label") != "ПРАВДА ИЛИ МИФ":
            parts.append("Концовка: НЕ пиши мнение автора («я думаю», «мне кажется») и НЕ задавай вопрос зрителю в "
                         "тексте. Последние одно-два предложения — самая неожиданная проверенная деталь истории, "
                         "которая переворачивает взгляд на неё и перекликается с хуком (например: «А дверь с тех пор "
                         "так никто и не открыл.»). Финал короткий и резкий, без морали и без «вот такая история».")
        parts.append("Отдельно (НЕ в тексте истории) придумай короткий вопрос зрителю для описания — поле question.")
    return ("\n\n" + "\n\n".join(parts)) if parts else "", meta


def fact_check(data: dict, article: dict) -> dict:
    """Сверка истории со справкой: неподтверждённые конкретные детали (даты, числа, имена, «факты»)
    убираются или обобщаются. Хук и финал сохраняются; если исправленный текст не проходит проверки — исходный."""
    try:
        obj = gemini.generate_json(f"""Ты фактчекер. СПРАВКА (статья «{article['title']}»):
\"\"\"{article['extract'][:3500]}\"\"\"

ТЕКСТ РОЛИКА:
\"\"\"{data['story']}\"\"\"

Найди в тексте конкретные утверждения (даты, числа, имена, места, события), которые ПРОТИВОРЕЧАТ справке или
выдуманы (их нет в справке и они не общеизвестны). Общеизвестные факты и художественные связки — не ошибки.
Если ошибки есть — верни исправленный текст: ошибочные детали замени верными из справки или обобщи
(«в начале двадцатого века» вместо выдуманной даты). Сохрани первое предложение (хук), финальную фразу, стиль,
длину (±10% слов) и правило: все числа словами. Если ошибок нет — fixed пустой.
Верни JSON: {{"errors": [{{"claim": "...", "why": "..."}}], "fixed": "<исправленный текст или пустая строка>"}}""",
                                   temperature=0.1)
    except Exception as exc:  # noqa: BLE001
        log.warning("Фактчек недоступен: %s", exc)
        return data
    errors = obj.get("errors") if isinstance(obj, dict) else None
    data["fact_check"] = errors or []
    fixed = " ".join(str(obj.get("fixed") or "").split()) if isinstance(obj, dict) else ""
    if errors and fixed:
        candidate = dict(data, story=fixed)
        problem = _validate(candidate)
        if problem and _validate_relaxed(candidate):
            log.warning("Фактчек: исправленный текст не прошёл проверку (%s) — оставляю исходный", problem)
        else:
            log.info("Фактчек: исправлено %d утверждений: %s", len(errors),
                     "; ".join(str(e.get("claim", ""))[:60] for e in errors[:3] if isinstance(e, dict)))
            data = candidate
            data["hook"] = re.split(r"(?<=[.!?…])\s+", fixed)[0]
    elif not errors:
        log.info("Фактчек: расхождений со справкой не найдено")
    return data


def write_story(choice: dict, run_dir: Path) -> dict:
    extra, meta = _extras(choice) if gemini.available() else ("", {})
    if gemini.available():
        prompt = f"""Напиши сценарий для YouTube Shorts ({SECONDS} секунд озвучки) на русском языке.
Тема: {choice['topic']}
{('Идея хука: ' + choice['hook']) if choice.get('hook') else ''}

Требования к истории (поле story):
- {MIN_WORDS}–{MAX_WORDS} слов, ровно один сплошной текст без заголовков и ремарок.
- Первое предложение — короткий хук-вопрос (до 12 слов), загадка, которая цепляет за 3 секунды.
- Начни с конкретного наблюдения, противоречия или предмета. Сразу после вопроса дай первую улику.
- Выстрой историю по шагам: улика, что она меняет, проверяемый ответ. У каждого шага должен быть собственный визуальный объект или действие.
- Убери общие фразы вроде «но самое странное впереди». Если версия спорная, обозначь, на чём она основана.
{MID_HOOK if MAX_WORDS >= 90 else ""}- В конце — развязка без затягивания: ответ или самая правдоподобная версия.
- Последняя фраза должна перекликаться с хуком-вопросом из начала, чтобы ролик хотелось пересмотреть
  по кругу (зацикливание): например, вернуть тот же вопрос в новом свете.
- Только факты и общепринятые версии, без выдумок о реальных людях; без жестокости.
- ВСЕ числа, включая годы и даты, пиши словами в правильном падеже («в тысяча девятисотом году»):
  диктор не умеет читать цифры. Без эмодзи, без хэштегов в тексте. Только кириллица, без латиницы.
- Пиши для слуха: короткие фразы (до 12–14 слов), простые слова, без причастных и деепричастных оборотов,
  без скобок, кавычек-цитат на полстраницы, аббревиатур и сокращений (не «США», а «Америка»; не «т. е.»).
- Используй букву «ё» везде, где она нужна.{_avoid_line()}{extra}

Верни JSON:
{{"title": "<цепляющее название до 60 символов, без хэштегов>",
  "hook": "<первое предложение истории>",
  "story": "<текст истории>",
  "description": "<1-2 предложения для описания видео>",
  "hashtags": ["#тег1", "#тег2", "#тег3", "#тег4", "#тег5"]{', "question": "<вопрос зрителю для описания, НЕ из текста>"' if meta.get("verdict") else ''}{', "reference_used": true' if meta.get("article") else ''}}}"""
        acceptable: list[dict] = []

        def validate(obj):
            problem = _validate(obj)
            if not problem and meta.get("verdict") and re.search(r"\b(я думаю|мне кажется|а вы как думаете)",
                                                                   obj["story"].lower()):
                problem = "в тексте не должно быть мнения автора и вопроса зрителю — финал фактом"
            if problem and _validate_relaxed(obj) is None:
                acceptable.append(obj)  # запасной вариант на случай, если идеальный не получится
            return problem

        try:
            data = gemini.generate_json(prompt, temperature=0.65, validate=validate, attempts=4)
        except Exception as exc:  # noqa: BLE001
            if not acceptable:
                raise RuntimeError(f"story-writer: Gemini не написал историю: {exc}") from exc
            data = max(acceptable, key=lambda o: -abs(count_words(o["story"]) - (MIN_WORDS + MAX_WORDS) / 2))
            data.setdefault("description", data.get("hook", ""))
            data.setdefault("hashtags", ["#тайна", "#загадка", "#мистика"])
            log.warning("Идеальная история не получилась (%s) — беру допустимый вариант: %d слов",
                        str(exc)[:80], count_words(data["story"]))
    else:
        log.warning("GEMINI_API_KEY не задан — использую демо-историю")
        data = dict(DEMO_STORY)

    data["story"] = " ".join(data["story"].split())
    if meta.get("article") and data.get("reference_used") is not False and gemini.available():
        data = fact_check(data, meta["article"])
    if meta.get("sources"):
        src = list(meta["sources"])
        if meta.get("article") and data.get("reference_used") is False:
            src = [x for x in src if not x.startswith("Википедия")]  # справка оказалась не про эту тему
        data["sources"] = src
    if meta.get("article") and data.get("reference_used") is not False:
        a = meta["article"]
        data["article"] = {"title": a["title"], "lang": a["lang"], "url": a["url"]}
    if meta.get("rubric"):
        data["rubric"] = meta["rubric"]["label"]
    if meta.get("verdict") and not str(data.get("question") or "").endswith("?"):
        data["question"] = ""
    data["topic"] = choice["topic"]
    data["word_count"] = count_words(data["story"])
    save_json(run_dir / "story.json", data)
    log.info("История: «%s», %d слов", data["title"], data["word_count"])
    return data


def mark_topic_used(choice: dict, story: dict) -> None:
    used = load_used_topics()
    used.append({
        "topic": choice["topic"],
        "topic_en": choice.get("topic_en", ""),
        "source_title": choice.get("source_title", ""),
        "wiki_title": choice.get("wiki_title", ""),
        "title": story.get("title", ""),
        "summary": story.get("description", "") or story.get("hook", ""),
        "keywords": sorted(stems(story.get("story", ""))),
        "date": dt.date.today().isoformat(),
    })
    save_json(USED_TOPICS_FILE, used)
