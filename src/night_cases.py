"""Resumable production of the documentary series «Ночные дела»."""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps

from . import gemini, long_dossier, quality
from .long_pilot import SECTION_ORDER, ffmpeg, validate_editorial
from .long_preview import SIZE, make_preview, remove_stress
from .night_cases_music import mix_music
from .night_motion import create_graphic, motion_filter
from .night_edit import opening_revisions, visual_facts
from .night_visuals import archive_matches, frame_photo, visual_plan
from .night_cases_script import generate_chapter, local_chapters, provider_timeout, russian_source
from .utils import ROOT, load_json, log, setup_logging

MOSCOW = ZoneInfo("Europe/Moscow")
SECTION_TASKS = (
    "Поставь главный вопрос", "Дай исторический контекст",
    "Расскажи о первых событиях", "Покажи развитие событий",
    "Разбери собранные свидетельства", "Сопоставь версии",
    "Расскажи, что подтвердилось позже", "Отдели установленное от неизвестного",
)
EDITORIAL = load_json(ROOT / "config/night-editorial.json")
LICENSE = re.compile(r"(?:public domain(?: mark)?|pd|cc0(?:[ -]1\.0)?|cc[ -]by[ -]\d\.\d)", re.I)


def write_json(path: Path, value) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def retry_missing(items, operation, stop: dt.datetime) -> None:
    pending = list(items)
    while pending:
        failed = []
        for item in pending:
            if dt.datetime.now(dt.timezone.utc) >= stop:
                raise TimeoutError("Время этой попытки истекло. Готовые части сохранены")
            try:
                operation(item)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                log.warning("Отложена часть %s: %s", item, exc)
                failed.append(item)
        pending = failed
        if pending:
            time.sleep(min(60, max(0, (stop - dt.datetime.now(dt.timezone.utc)).total_seconds())))


def source_article(output: Path, used: set[str], *, evening_pilot: bool = False) -> dict:
    path = output / "article.json"
    if article := load_json(path):
        return article
    if evening_pilot:
        reserve = load_json(ROOT / "assets/night-cases/script-reserve-voynich.json")
        if reserve["topic"] not in used:
            write_json(output / "script-source-ru.json", reserve)
            article = {"title": reserve["topic"], "url": reserve["url"],
                       "extract": reserve["extract"], "lang": "en"}
            write_json(path, article)
            return article
    for title in long_dossier.articles(used):
        pages = long_dossier.wiki(titles=title, redirects=1, prop="extracts|info|pageprops",
                                  ppprop="disambiguation", explaintext=1, inprop="url")["pages"]
        page = pages[0]
        if (page["title"] in used or "disambiguation" in page.get("pageprops", {})
                or len(page.get("extract", "")) < 8000):
            continue
        article = {"title": page["title"], "url": page["fullurl"], "extract": page["extract"][:32000], "lang": "en"}
        try:
            reserve = russian_source(page["title"])
            if not reserve:
                continue
            local_chapters(reserve, SECTION_TASKS)
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("Справка для %s недоступна: %s", page["title"], exc)
            continue
        write_json(output / "script-source-ru.json", reserve)
        write_json(path, article)
        return article
    raise RuntimeError("Не найден новый документированный сюжет")


def make_chapters(article: dict, output: Path, stop: dt.datetime) -> list[dict]:
    def chapter_path(index):
        return output / f"chapter-{index:02}.json"

    unavailable = set()
    fallback = None

    def prepare(index):
        nonlocal fallback
        path = chapter_path(index)
        if path.is_file():
            return
        previous = [load_json(chapter_path(i)) for i in range(len(SECTION_TASKS)) if chapter_path(i).is_file()]

        def validate(data):
            if not isinstance(data, dict) or not isinstance(data.get("shots"), list):
                return "Верни список shots"
            shots = data["shots"]
            if not 10 <= len(shots) <= 14:
                return "Нужно 10–14 кадров"
            for shot in shots:
                if not isinstance(shot, dict):
                    return "Нужны объекты кадров"
                for key in ("text", "caption", "prompt"):
                    if not isinstance(shot.get(key), str) or not shot[key].strip():
                        return f"Нужно поле {key}"
                if not 19 <= len(shot["text"].split()) <= 35 or not 1 <= len(shot["caption"].split()) <= 7:
                    return "Текст кадра 19–35 слов, подпись от одного до семи слов"
            text = " ".join(shot["text"] for shot in shots)
            if not 345 <= len(text.split()) <= 420 or quality.unsafe_topic(text):
                return "Нужно 345–420 слов по теме, без графичных деталей"
            try:
                validate_editorial({"chapters": [{"text": chapter["text"]} for chapter in previous] + [{"text": text}]})
            except ValueError as exc:
                return str(exc)
            return None

        context = "\n".join(f"{row['index'] + 1}: {row['text']}" for row in previous)
        prompt = f"""Сценарий документальной рубрики «Ночные дела». Глава {index + 1} из 8.
Задача: {SECTION_TASKS[index]}. {EDITORIAL["script_notes"]} Русский живой рассказ без приветствия, названия канала, выдумок и повторов.
Используй только факты из справки; отмечай версии. Выдай 10–14 коротких кадров. В каждом кадре 19–35 слов речи,
короткая конкретная подпись до семи слов и разный английский prompt для горизонтальной документальной иллюстрации.
Всего речи 345–420 слов, стремись к 370. JSON: {{"shots":[{{"text":"...", "caption":"...", "prompt":"..."}}]}}.
Справка: {article['title']}\n{article['extract']}
Уже готовы эти главы, не повторяй их:\n{context}"""
        data = generate_chapter(prompt, validate, unavailable)
        local = data is None
        if local:
            if fallback is None:
                source_path = output / "script-source-ru.json"
                source = load_json(source_path)
                if not source:
                    source = russian_source(article["title"])
                    if not source:
                        raise ValueError("Для сюжета нет русскоязычной справки")
                    write_json(source_path, source)
                fallback = local_chapters(source, SECTION_TASKS)
            data = fallback[index]
            if problem := validate(data):
                raise ValueError(f"Резервная глава {index + 1}: {problem}")
            log.info("Глава %d собрана из локальной справки", index + 1)
        write_json(path, {"index": index, "section": SECTION_ORDER[index // 2],
                         "text": " ".join(s["text"] for s in data["shots"]), "shots": data["shots"], "local": local})

    retry_missing(range(len(SECTION_TASKS)), prepare, stop)
    result = [load_json(chapter_path(i)) for i in range(len(SECTION_TASKS))]
    validate_editorial({"chapters": result}, require_sections=True)
    return result


def uploaded_shorts(entries: list[dict], day: dt.date) -> bool:
    # The upload receipt identifies the date and slot even for scheduled or retried Shorts.
    confirmed_slots = {
        e.get("slot") for e in entries
        if e.get("slot_date") == day.isoformat() and e.get("video_id")
        and e.get("publish_at") and not e.get("deleted")
    }
    from .schedule_guard import cfg, slots_for

    expected = set(slots_for(day, cfg()))
    return bool(expected) and expected <= confirmed_slots


def unique_materials(materials: list[dict], folder: Path) -> list[dict]:
    seen, result = set(), []
    for item in materials:
        name = item.get("video") or item.get("image")
        if not name or not LICENSE.fullmatch(item.get("license", "")) or not item.get("credit"):
            continue
        if not item.get("source_url", "").startswith("https://"):
            continue
        path = (folder / name).resolve()
        if not path.is_relative_to(folder.resolve()) or not path.is_file():
            continue
        with path.open("rb") as stream:
            identities = {item["source_url"], hashlib.file_digest(stream, "sha256").hexdigest()}
        if seen.isdisjoint(identities):
            result.append(item)
            seen.update(identities)
    return result


def duration(path: Path) -> float:
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                         "-of", "csv=p=0", str(path)], text=True))


def render_clip(visual: Path, voice: Path, output: Path, *, moving: bool, tempo: float,
                index: int = 0, cue: Path | None = None, minimum_length: float = 0, photo: bool = False) -> None:
    temporary = output.with_suffix(".tmp.mp4")
    length = max(minimum_length, duration(voice) / tempo)
    if photo:
        framed = output.with_suffix(".frame.jpg")
        frame_photo(visual, framed)
        visual = framed
    inputs = ["-i", str(visual), "-i", str(voice)]
    if moving:
        vf = ("scale=1280:720:force_original_aspect_ratio=decrease,"
              "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25,"
              f"tpad=stop_mode=clone:stop_duration={length:.3f}")
    else:
        vf = motion_filter(length, index, framed_photo=photo)
    if cue:
        reveal = min(1.7, length * 0.21)
        filters = (f"[0:v]{vf}[scene];[2:v]format=rgba,fade=t=in:st={reveal:.3f}:"
                   "d=0.36:alpha=1[cue];[scene][cue]overlay=format=yuv420[video]")
        inputs += ["-loop", "1", "-framerate", "25", "-i", str(cue)]
        video_args = ["-filter_complex_threads", "1", "-filter_complex", filters, "-map", "[video]"]
    else:
        video_args = ["-filter_threads", "1", "-vf", vf, "-map", "0:v:0"]
    ffmpeg(*inputs, *video_args, "-map", "1:a:0",
           "-af", f"atempo={tempo:.4f},apad", "-t", f"{length:.3f}",
           "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-ar", "48000", "-ac", "2", str(temporary))
    temporary.replace(output)


def render_silent_intro(output: Path) -> Path:
    source = ROOT / "assets" / "long-intro.mp4"
    intro = output / "intro.mp4"
    ffmpeg("-i", str(source), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "4", "-shortest",
           "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25",
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-ar", "48000", "-ac", "2", str(intro))
    return intro


def add_archive_footage(output: Path, shots: list[dict], topic: str, positions: dict,
                        sources: set[str], hashes: set[str], stop: dt.datetime) -> list[dict]:
    from . import night_footage

    path = output / "automatic-footage.json"
    saved = load_json(path, default={})
    accepted = []
    for key, item in saved.items():
        index = int(key)
        if index in positions or not (output / item["video"]).is_file():
            continue
        if item["source_url"] in sources or item["digest"] in hashes:
            continue
        positions[index] = (item, output)
        sources.add(item["source_url"])
        hashes.add(item["digest"])
        accepted.append(item)

    manual_count = sum("video" in item and item not in accepted for item, _ in positions.values())
    limit = night_footage.MAX_INSERTS - manual_count - len(accepted)
    if limit <= 0 or (output / "automatic-footage.done").exists():
        return accepted
    # Reserve time for rendering; an optional insert must never delay the deadline.
    search_until = min(stop - dt.timedelta(minutes=12), dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=12))
    if dt.datetime.now(dt.timezone.utc) >= search_until:
        return accepted
    folder = output / "footage"
    folder.mkdir(exist_ok=True)
    occupied = set(positions) | {i for i in range(len(shots)) if (output / f"semantic-clip-{i:03d}.mp4").exists()}
    pending = []
    for attempt in range(2):
        if dt.datetime.now(dt.timezone.utc) >= search_until:
            break
        if not pending:
            try:
                pending = night_footage.plan(shots, topic, occupied, limit)
            except (OSError, RuntimeError, ValueError) as exc:
                log.warning("План архивных вставок недоступен: %s", exc)
                continue
        deferred = []
        for candidate in pending:
            if dt.datetime.now(dt.timezone.utc) >= search_until:
                break
            index = candidate["index"]
            try:
                item = night_footage.find_one(candidate["query"], shots[index], topic, folder, sources, hashes)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                log.warning("Вставка для сцены %d отложена: %s", index, exc)
                deferred.append(candidate)
                continue
            if item is None:
                deferred.append(candidate)
                continue
            positions[index] = (item, output)
            occupied.add(index)
            sources.add(item["source_url"])
            hashes.add(item["digest"])
            accepted.append(item)
            saved[str(index)] = item
            write_json(path, saved)
            limit -= 1
        pending = deferred
        if not pending or limit <= 0:
            break
    (output / "automatic-footage.done").touch()
    return accepted


def render(output: Path, stop: dt.datetime, materials: Path | None = None, *, day: dt.date, evening_pilot: bool = False, revision: bool = False) -> None:
    from . import narration, tts
    from .images import _download

    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    current_receipt = Path(f"long/night-cases/{day}.json")
    history = [
        entry for path in sorted(Path("long").glob("*/20*.json"))
        if (not revision or path != current_receipt) and (entry := load_json(path))
    ]
    used = {entry["topic"] for entry in history if entry.get("topic")}
    used.update(row.get("topic_en", "") for row in load_json(Path("used_topics.json"), default=[]))
    article = source_article(output, used, evening_pilot=evening_pilot)
    chapters = make_chapters(article, output, stop)
    shots = [dict(shot) for chapter in chapters for shot in chapter["shots"]]
    revised_lines = opening_revisions(shots[:len(chapters[0]["shots"])], article["title"], EDITORIAL)
    for index, wording in revised_lines.items():
        shots[index].update(text=wording, caption="Тайна экспедиции")
    bridge_at = len(chapters[0]["shots"])
    extras = {}
    if article["title"] == EDITORIAL["franklin"]["topic"]:
        extras[len(shots)] = ("chapter", bridge_at)
        shots.append({"text": EDITORIAL["franklin"]["bridge"], "caption": "Зачем искали проход"})
    previous_episode = next((entry for entry in reversed(history) if entry.get("url") and entry.get("topic") != article["title"]), None)
    if previous_episode:
        followup = ("Тайна рукописи Войнича" if previous_episode["topic"] == "Voynich manuscript"
                    else remove_stress(previous_episode.get("title", "")).partition(": ")[2])
        extras[len(shots)] = ("outro", None)
        invitation = "Если вам понравилось это расследование, посмотрите ещё один выпуск «Ночных дел»."
        if followup:
            invitation += f" Следующее дело — {followup}."
        shots.append({"text": invitation, "caption": followup or "Смотрите следующее расследование"})
    indexes = range(len(shots))
    archive_path = output / "archive.json"
    if not archive_path.exists():
        write_json(archive_path, long_dossier.visuals(article, output))
    archive = unique_materials(load_json(archive_path), output)
    inserts = unique_materials(load_json(materials, default=[]), materials.parent) if materials else []
    archive_pool = [(item, output) for item in archive]
    video_pool = [(item, materials.parent) for item in inserts if item.get("video")] if materials else []
    available = []
    used_sources = {url for entry in history for url in entry.get("media_sources", [])}
    used_bytes = {digest for entry in history for digest in entry.get("media_hashes", [])}
    for item, parent in archive_pool + video_pool:
        with (parent / (item.get("video") or item["image"])).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if item["source_url"] not in used_sources and digest not in used_bytes:
            available.append((item, parent))
            used_sources.add(item["source_url"])
            used_bytes.add(digest)
    previous_bytes = set(used_bytes)
    original_count = len(shots) - len(extras)
    reserved = set(revised_lines) | {i for i in indexes if visual_facts(shots[i]["text"])[0]}
    positions = archive_matches(shots[:original_count], available, reserved)
    rough_plan = visual_plan(shots, set(positions), EDITORIAL["template_cooldown"], Counter())
    # Give shots without a matching archive or a useful diagram their own composition first.
    illustr = [
        i for i in indexes if i not in extras and i not in revised_lines and i not in reserved
        and (rough_plan[i] == "excerpt" or (i % 3 == 0 and i not in positions))
    ]
    illustr = sorted(illustr, key=lambda i: (rough_plan[i] != "excerpt", i))
    if revision:
        illustr = illustr[:14]

    def voice_path(index):
        prefix = "editorial-voice" if index in revised_lines or index in extras else "voice"
        return output / f"{prefix}-{index:03d}.mp3"

    def text_for_voice(shot):
        return re.sub(r"\bпапка\s*(?:номер|№)?\s*(?:13|тринадцать)\b", "", shot["text"], flags=re.I)

    def plan_chapter(chapter_index):
        folder = output / f"direction-{chapter_index:02d}"
        folder.mkdir(exist_ok=True)
        if (folder / "narration.json").is_file():
            return
        start = sum(len(chapter["shots"]) for chapter in chapters[:chapter_index])
        board = {"scenes": [
            {"index": i, "text": text_for_voice(shot)}
            for i, shot in enumerate(chapters[chapter_index]["shots"], start=start)
        ]}
        narration.direct(board, folder, local_only=evening_pilot or any(chapter.get("local") for chapter in chapters))

    retry_missing(range(len(chapters)), plan_chapter, stop)
    direction = {scene["index"]: scene for i in range(len(chapters))
                 for scene in load_json(output / f"direction-{i:02d}" / "narration.json")["scenes"]}

    changed = [*revised_lines, *extras]
    if changed:
        folder = output / "editorial-direction"
        if not (folder / "narration.json").is_file():
            narration.direct({"scenes": [{"index": i, "text": text_for_voice(shots[i])} for i in changed]},
                             folder, local_only=True)
        direction.update({row["index"]: row for row in load_json(folder / "narration.json")["scenes"]})

    def make_voice(index):
        path = voice_path(index)
        if path.exists():
            return
        folder = output / voice_path(index).stem.replace("voice-", "speech-")
        folder.mkdir(exist_ok=True)
        voice, = tts.synthesize([direction[index]], folder, local_first=True)
        source = Path(voice["path"])
        if duration(source) < 1:
            raise RuntimeError("Слишком короткая дорожка озвучки")
        source.replace(path)

    def illustrate(index):
        path = output / f"wide-illustration-{index:03d}.jpg"
        if path.exists():
            return
        prompt = (f"Historical documentary visual for this specific narration: {shots[index]['text']}. "
                  f"Art direction: {shots[index]['prompt']}. Wide 16:9 image, keep the full subject away from the borders, "
                  "no writing, arrows, infographic symbols, or added labels.")
        with provider_timeout(16), _download(prompt, 424242 + index, size=SIZE) as image:
            temporary = path.with_suffix(".tmp")
            ImageOps.contain(image.convert("RGB"), SIZE).save(temporary, format="JPEG", quality=92)
            temporary.replace(path)

    deferred = []
    for index in illustr:
        if dt.datetime.now(dt.timezone.utc) >= stop:
            raise TimeoutError("Время этой попытки истекло")
        try:
            illustrate(index)
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("Иллюстрация %d отложена: %s", index, exc)
            deferred.append(index)

    retry_missing(indexes, make_voice, stop)
    for index in (() if revision else deferred):
        if dt.datetime.now(dt.timezone.utc) >= stop:
            raise TimeoutError("Время этой попытки истекло")
        try:
            illustrate(index)
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("Иллюстрация %d заменена локальной анимацией: %s", index, exc)

    for index in illustr:
        path = output / f"wide-illustration-{index:03d}.jpg"
        if path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest in previous_bytes:
                path.unlink()
            else:
                previous_bytes.add(digest)

    add_archive_footage(output, shots[:original_count], article["title"], positions, used_sources,
                                    previous_bytes, stop)
    available = list(positions.values())

    history_counts = Counter()
    for entry in history[-5:]:
        history_counts.update(entry.get("graphic_counts", {}))
    graphics = visual_plan(
        shots, set(positions) | {i for i in illustr if (output / f"wide-illustration-{i:03d}.jpg").exists()},
        EDITORIAL["template_cooldown"], history_counts,
    )
    graphics.update({i: kind for i, (kind, _) in extras.items()})

    total_speech = sum(duration(voice_path(i)) for i in indexes)
    tempo = min(1.0, max(0.94, total_speech / 920)) if total_speech < 920 else max(1.0, total_speech / 1450)
    if not 900 <= total_speech / tempo + 4 <= 1500:
        raise ValueError(f"Длительность озвучки {total_speech:.0f} с не попадает в 15–25 минут")

    def clip_path(index):
        return output / f"semantic-clip-{index:03d}.mp4"

    def make_clip(index):
        clip = clip_path(index)
        if clip.exists():
            return
        style = graphics.get(index)
        if index in positions and style != "distance":
            item, parent = positions[index]
            visual = parent / (item.get("video") or item["image"])
            moving = "video" in item
            try:
                render_clip(visual, voice_path(index), clip, moving=moving, tempo=tempo, index=index, photo=not moving)
                return
            except subprocess.SubprocessError as exc:
                marker = output / f"material-{index:03d}.retry"
                if not marker.exists():
                    marker.touch()
                    raise
                log.warning("Материал %d заменён после повторной ошибки: %s", index, exc)
        visual = output / f"wide-illustration-{index:03d}.jpg"
        cue = None
        if style == "distance" or index in extras or index in revised_lines or not visual.exists():
            visual = output / f"graphic-{index:03d}.jpg"
            cue = output / f"graphic-cue-{index:03d}.png"
            create_graphic(shots[index], index, visual, cue, style="excerpt" if style == "source" else style)
        render_clip(visual, voice_path(index), clip, moving=False, tempo=tempo, index=index, cue=cue, minimum_length=12 if style == "outro" else 0, photo=cue is None)

    retry_missing(indexes, make_clip, stop)
    intro = render_silent_intro(output)
    concat = output / "clips.txt"
    edit_order = [i for i in indexes if i not in extras]
    for index, (_, before) in extras.items():
        if before is None:
            edit_order.append(index)
        else:
            edit_order.insert(edit_order.index(before), index)
    timestamp = duration(intro)
    review = []
    for index in edit_order:
        distances, years = visual_facts(shots[index]["text"])
        if distances and graphics.get(index) == "timeline":
            raise ValueError(f"Сцена {index}: расстояние нельзя показывать на шкале времени")
        review.append({"index": index, "start_seconds": round(timestamp, 2),
                       "graphic": graphics.get(index), "caption": shots[index]["caption"],
                       "measurements": distances, "years": years})
        timestamp += duration(clip_path(index))
    write_json(output / "editorial-review.json", {
        "graphic_counts": dict(Counter(graphics.values())), "revised_opening": list(revised_lines),
        "scenes": review,
        "feedback": EDITORIAL["feedback"],
    })
    concat.write_text("".join(f"file '{p.name}'\n" for p in (intro, *(clip_path(i) for i in edit_order))))
    video = output / "night-cases.mp4"
    ffmpeg("-f", "concat", "-safe", "1", "-i", str(concat), "-c", "copy", "-movflags", "+faststart", str(video))
    video_seconds = duration(video)
    if not 900 <= video_seconds <= 1500:
        raise ValueError("Финальный файл должен длиться 15–25 минут")
    music_title = mix_music(video, day, duration(intro), video_seconds)
    if revision:
        sample = output / "sample-clips.txt"
        sample.write_text("".join(f"file '{path.name}'\n" for path in (intro, *(clip_path(i) for i in edit_order[:7]))))
        preview_video = output / "sample.mp4"
        ffmpeg("-f", "concat", "-safe", "1", "-i", str(sample), "-c", "copy", "-movflags", "+faststart", str(preview_video))
        mix_music(preview_video, day, duration(intro), duration(preview_video))
    preview = next((output / item["image"] for item in archive), None) or output / "preview-frame.jpg"
    if not preview.exists():
        ffmpeg("-ss", "5", "-i", str(video), "-frames:v", "1", str(preview))
    first_caption = load_json(output / "chapter-00.json")["shots"][0]["caption"]
    source = load_json(output / "script-source-ru.json")
    headline = remove_stress((source["title"] if chapters[0].get("local") and source else first_caption).strip())
    make_preview(preview, headline, output / "thumbnail.jpg")
    references = [article["url"]]
    if any(chapter.get("local") for chapter in chapters):
        source = load_json(output / "script-source-ru.json")
        references.append(f"Фрагменты статьи «{source['title']}», авторы Википедии, CC BY-SA 4.0 · {source['url']} · https://creativecommons.org/licenses/by-sa/4.0/")
    write_json(output / "episode.json", {"topic": article["title"], "headline": headline,
                                         "music": music_title, "graphic_counts": dict(Counter(graphics.values())),
                                         "next_episode": previous_episode["url"] if previous_episode else None, "references": references, "credits": [item for item, _ in available],
                                         "media_hashes": sorted(previous_bytes - {digest for entry in history for digest in entry.get("media_hashes", [])})})


def deliver(output: Path, day: dt.date, *, evening_pilot: bool = False) -> None:
    from . import cover, upload
    when = dt.datetime.combine(day, dt.time(17, 45), MOSCOW).astimezone(dt.timezone.utc)
    now = dt.datetime.now(dt.timezone.utc)
    if evening_pilot:
        when = max(when, (now + dt.timedelta(minutes=10)).replace(second=0, microsecond=0))
        if when.astimezone(MOSCOW).date() != day:
            raise RuntimeError("Окно вечернего пилота уже завершилось")
    if now >= when:
        raise RuntimeError("Время публикации в 17:45 МСК прошло")
    episode = load_json(output / "episode.json")
    references = "\n".join(episode["references"])
    credits = "\n".join(f"{x['credit']} · {x['license']} · {x['source_url']}" for x in episode["credits"])
    description = f"Ночные дела · Папка №13\n\nИсточники\n{references}\n\nАрхивные материалы\n{credits}"
    if episode.get("music"):
        description += f"\n\nМузыка · {episode['music']} · CC0 1.0"
    if episode.get("next_episode"):
        description += f"\n\nСледующий выпуск · {episode['next_episode']}"
    description = description.replace("<", "‹").replace(">", "›")
    if len(description.encode()) > 4900:
        raise ValueError("Атрибуция материалов не помещается в описание")
    metadata = {"title": remove_stress(f"Ночные дела: {episode['headline']}")[:100], "description": description,
                "tags": ["Ночные дела", "Папка №13", "история"], "category_id": "27",
                "language": "ru", "made_for_kids": False, "privacy_status": "private",
                "publish_at": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "contains_synthetic_media": True,
                "paid_promotion": False}
    result = upload.upload(output / "night-cases.mp4", metadata, output)
    result.update(topic=episode["topic"], graphic_counts=episode.get("graphic_counts", {}), url=f"https://www.youtube.com/watch?v={result['video_id']}",
                  media_sources=[x["source_url"] for x in episode["credits"]], media_hashes=episode["media_hashes"])
    write_json(output / "delivery.json", result)
    client = upload.get_youtube_client()
    [item] = client.videos().list(part="status", id=result["video_id"]).execute()["items"]
    status = item["status"]
    if status["privacyStatus"] != "private" or dt.datetime.fromisoformat(status["publishAt"]) != when:
        raise RuntimeError("YouTube не подтвердил отложенный выпуск")
    log.info("Ночные дела запланированы на %s МСК: %s", when.astimezone(MOSCOW).strftime("%H:%M"), result["url"])
    log.info("Превью: %s", cover.set_thumbnail(result["video_id"], output / "thumbnail.jpg"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("gate", "render", "deliver"))
    parser.add_argument("date", type=dt.date.fromisoformat)
    parser.add_argument("output", type=Path)
    parser.add_argument("--materials", type=Path)
    parser.add_argument("--evening-pilot", action="store_true")
    parser.add_argument("--revision", action="store_true")
    args = parser.parse_args()
    setup_logging()
    if args.mode == "gate":
        print("true" if uploaded_shorts(load_json(Path("publish_log.json")), args.date) else "false")
    elif args.mode == "render":
        now = dt.datetime.now(dt.timezone.utc)
        release = dt.datetime.combine(args.date, dt.time(23, 55) if args.evening_pilot else dt.time(17, 45), MOSCOW)
        stop = now + dt.timedelta(hours=4)
        if not args.revision:
            stop = min(release - dt.timedelta(minutes=20), stop)
        render(args.output, stop, args.materials, day=args.date, evening_pilot=args.evening_pilot,
               revision=args.revision)
    else:
        deliver(args.output, args.date, evening_pilot=args.evening_pilot)


if __name__ == "__main__":
    main()
