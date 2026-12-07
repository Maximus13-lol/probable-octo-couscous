"""Find and verify optional Wikimedia Commons footage for documentary scenes."""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from PIL import Image, ImageOps

from . import archive, gemini
from .utils import log

MAX_INSERTS = 6
MAX_BYTES = 50 * 1024 * 1024
LICENSE = re.compile(r"(?:public domain(?: mark)?|pd|cc0(?:[ -]1\.0)?|cc[ -]by[ -]\d\.\d)", re.I)


def wikimedia_url(url: str, host: str, prefix: str) -> bool:
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc.lower() == host
            and parts.path.startswith(prefix))


def search(query: str) -> list[dict]:
    response = requests.get(archive.API, headers=archive.UA, timeout=(5, 15), params={
        "action": "query", "format": "json", "formatversion": 2, "generator": "search",
        "gsrsearch": f"filetype:video {query}", "gsrnamespace": 6, "gsrlimit": 6,
        "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata",
    })
    response.raise_for_status()
    results = []
    for page in sorted(response.json().get("query", {}).get("pages", []), key=lambda x: x.get("index", 999)):
        info = next(iter(page.get("imageinfo", [])), {})
        metadata = info.get("extmetadata", {})
        license_name = archive._plain(metadata.get("LicenseShortName", {}).get("value", ""))
        author = archive._plain(metadata.get("Artist", {}).get("value", ""))
        url = info.get("url", "")
        source = info.get("descriptionurl", "")
        ext = {"video/webm": ".webm", "video/ogg": ".ogv", "application/ogg": ".ogv",
               "video/mp4": ".mp4"}.get(info.get("mime"))
        if (ext and author and LICENSE.fullmatch(license_name) and 0 < (info.get("size") or 0) <= MAX_BYTES
                and wikimedia_url(url, "upload.wikimedia.org", "/wikipedia/commons/")
                and wikimedia_url(source, "commons.wikimedia.org", "/wiki/File:")):
            results.append({"url": url, "source_url": source, "credit": author[:100],
                            "license": license_name, "title": page.get("title", ""),
                            "description": archive._plain(metadata.get("ImageDescription", {}).get("value", ""))[:350],
                            "ext": ext})
    return results


def download(candidate: dict, folder: Path) -> Path:
    name = hashlib.sha256(candidate["url"].encode()).hexdigest()[:20] + candidate["ext"]
    path = folder / name
    if path.is_file():
        return path
    temporary = path.with_suffix(".part")
    try:
        started = time.monotonic()
        with requests.get(candidate["url"], headers=archive.UA, timeout=(5, 15),
                          stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise RuntimeError(f"Commons вернул HTTP {response.status_code}")
            with temporary.open("wb") as stream:
                size = 0
                for chunk in response.iter_content(256 * 1024):
                    size += len(chunk)
                    if size > MAX_BYTES or time.monotonic() - started > 60:
                        raise RuntimeError("Вставка превысила лимит размера или времени загрузки")
                    stream.write(chunk)
        temporary.replace(path)
        return path
    finally:
        temporary.unlink(missing_ok=True)


def validate_clip(candidate: dict, path: Path, shot: dict, topic: str) -> bool:
    raw = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                   "stream=width,height:format=duration", "-of", "json", str(path)], timeout=15)
    probe = json.loads(raw)
    stream = next(iter(probe.get("streams", [])), {})
    duration = float(probe.get("format", {}).get("duration") or 0)
    if duration < 4 or stream.get("width", 0) < 480 or stream.get("height", 0) < 300:
        return False

    contact = Image.new("RGB", (480, 540))
    for index, fraction in enumerate((0.2, 0.65)):
        frame = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", str(duration * fraction),
                                         "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-vcodec",
                                         "mjpeg", "-"], timeout=25)
        with Image.open(io.BytesIO(frame)) as image:
            contact.paste(ImageOps.pad(image.convert("RGB"), (480, 270)), (0, index * 270))
    data = io.BytesIO()
    contact.save(data, format="JPEG")
    result = gemini.vision_json(
        "Сверь два кадра видео Wikimedia Commons с конкретной репликой документального фильма. "
        "Подходит только реальная съёмка названного места, объекта или явления, которую можно обоснованно "
        "связать с репликой. Не выдавай современную съёмку за архивную. Если не уверен, верни false. "
        'Верни JSON {"relevant": true/false}. '
        f"Тема: {topic}. Реплика: {shot['text']}. Название клипа: {candidate['title']}. "
        f"Описание источника: {candidate['description']}", data.getvalue())
    return isinstance(result, dict) and result.get("relevant") is True


def plan(shots: list[dict], topic: str, occupied: set[int], limit: int) -> list[dict]:
    # Representative shots from each segment keep searches spread through the episode.
    candidates = [i for i in range(len(shots)) if i not in occupied]
    sample = candidates[::max(1, len(candidates) // 32)][:36]
    if not sample or limit <= 0 or not gemini.available():
        return []
    listing = "\n".join(f"{i}: {shots[i]['text']}" for i in sample)

    def validate(result):
        if not isinstance(result, dict) or not isinstance(result.get("inserts"), list):
            return "Верни список inserts"
        indexes = set()
        for row in result["inserts"]:
            if (not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] not in sample
                    or not isinstance(row.get("query"), str) or not 1 <= len(row["query"].split()) <= 8
                    or row["index"] in indexes):
                return "Укажи уникальный индекс из списка и поисковый запрос из 1–8 слов"
            indexes.add(row["index"])
        if len(indexes) > limit:
            return f"Не больше {limit} вставок"
        return None

    result = gemini.generate_json(
        f"Для выпуска «{topic}» выбери до {limit} реплик, где реальная съёмка добавит смысл. "
        "Подбирай разные сцены по всему выпуску. Для каждой дай короткий английский поисковый запрос "
        "Wikimedia Commons с названием конкретного места, объекта или явления. Исторический эпизод "
        "без известных кадров пропусти. Если уместных кадров нет, верни пустой список. "
        'Ответ JSON: {"inserts":[{"index": 0, "query": "specific place or object"}]}.\n'
        + listing, validate=validate, temperature=0.25, attempts=2)
    return result["inserts"]


def find_one(query: str, shot: dict, topic: str, folder: Path, sources: set[str], hashes: set[str]) -> dict | None:
    failure = None
    for candidate in [item for item in search(query) if item["source_url"] not in sources][:3]:
        path = None
        try:
            path = download(candidate, folder)
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest not in hashes and validate_clip(candidate, path, shot, topic):
                log.info("Архивная вставка: %s (%s)", candidate["source_url"], candidate["license"])
                return {"video": str(path.relative_to(folder.parent)), "credit": candidate["credit"],
                        "license": candidate["license"], "source_url": candidate["source_url"], "digest": digest}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failure = exc
        if path is not None:
            path.unlink(missing_ok=True)
    if failure:
        raise failure
    return None
