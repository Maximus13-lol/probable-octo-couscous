"""Генерация картинок сцен через Pollinations.ai.

С ключом (секрет POLLINATIONS_TOKEN, ключ sk_… с enter.pollinations.ai) — новый API gen.pollinations.ai
и модель получше (POLLINATIONS_KEY_MODEL, по умолчанию zimage — Z-Image Turbo), без очереди анонимного тарифа.
При отказе нового API используем Z-Image на CPU, если он включён, затем старый image.pollinations.ai."""
from __future__ import annotations

import io
import re
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

import requests
from PIL import Image, ImageOps

from . import style
from .utils import VIDEO_H, VIDEO_W, env, log, retry

BASE = "https://image.pollinations.ai/prompt/"
GEN = "https://gen.pollinations.ai/image/"
_GEN_OFF = False  # новый API отказал (нет баланса / ключ неверный) — до конца запуска только старый


class ImageError(RuntimeError):
    pass


def _as_image(r: requests.Response) -> Image.Image:
    if not r.headers.get("content-type", "").startswith("image/") or len(r.content) < 10_000:
        raise ImageError(f"ответ не похож на картинку ({r.headers.get('content-type')}, {len(r.content)} байт)")
    img = Image.open(io.BytesIO(r.content))
    img.load()
    return img.convert("RGB")


@retry(tries=3, base_delay=5, max_delay=60, exceptions=(requests.RequestException, ImageError), label="pollinations-gen")
def _download_gen(prompt: str, seed: int, token: str, size: tuple[int, int]) -> Image.Image:
    global _GEN_OFF  # noqa: PLW0603
    params = {"model": env("POLLINATIONS_KEY_MODEL", "zimage"), "width": size[0], "height": size[1],
              "seed": seed, "nologo": "true", "enhance": "false", "safe": "true"}
    r = requests.get(GEN + urllib.parse.quote(prompt, safe=""), params=params, timeout=180,
                     headers={"Authorization": f"Bearer {token}", "User-Agent": "shorts-pipeline/1.0"})
    if r.status_code in (401, 402, 403):
        _GEN_OFF = True
        log.warning("Pollinations (ключ): HTTP %s — %s. Переключаю генератор.", r.status_code, r.text[:200])
        raise PermissionError("pollinations key rejected")
    if r.status_code != 200:
        raise ImageError(f"HTTP {r.status_code}: {r.text[:200]}")
    return _as_image(r)


def _download_zimage(prompt: str, seed: int) -> Image.Image:
    cache = Path(env("ZIMAGE_CACHE", str(Path.home() / ".cache" / "shorts-zimage")))
    cli = cache / "bin" / "sd-cli"
    if not (cache / ".ready").is_file():
        setup = Path(__file__).resolve().parents[1] / "tools" / "setup_zimage.sh"
        subprocess.run(["bash", str(setup), str(cache)], check=True, timeout=1200)
    with tempfile.TemporaryDirectory(prefix="shorts-zimage-") as folder:
        output = Path(folder) / "frame.png"
        start = time.monotonic()
        subprocess.run([
            str(cli), "--diffusion-model", str(cache / "zimage.gguf"),
            "--llm", str(cache / "encoder.gguf"), "--vae", str(cache / "vae.safetensors"),
            "--backend", "cpu", "--diffusion-fa", "--cfg-scale", "1.0", "--steps", "8",
            "-W", "432", "-H", "768", "--seed", str(seed), "-p", prompt, "-o", str(output),
        ], check=True, timeout=600)
        with Image.open(output) as image:
            if image.size != (432, 768) or image.getbbox() is None:
                raise ImageError("Z-Image вернул пустой кадр или неверное разрешение")
            log.info("Z-Image Turbo CPU: кадр за %.1f с", time.monotonic() - start)
            return image.convert("RGB")


def _download(prompt: str, seed: int, *, size: tuple[int, int] = (VIDEO_W, VIDEO_H)) -> Image.Image:
    token = env("POLLINATIONS_TOKEN")
    if token and not _GEN_OFF:
        try:
            return _download_gen(prompt, seed, token, size)
        except (requests.RequestException, OSError, ImageError, ValueError) as exc:
            log.warning("Pollinations (ключ) не дал картинку (%s) — переключаю генератор", str(exc)[:120])
    if size == (VIDEO_W, VIDEO_H) and env("ZIMAGE_FALLBACK") == "true":
        try:
            return _download_zimage(prompt, seed)
        except (OSError, subprocess.SubprocessError, ImageError) as exc:
            log.warning("Резерв Z-Image недоступен (%s) — пробую анонимный Pollinations", exc)
    return _download_legacy(prompt, seed, size)


@retry(tries=5, base_delay=5, max_delay=90, exceptions=(requests.RequestException, ImageError), label="pollinations")
def _download_legacy(prompt: str, seed: int, size: tuple[int, int]) -> Image.Image:
    params = {
        "width": size[0], "height": size[1], "seed": seed, "model": style.MODEL,
        "nologo": "true", "enhance": "false", "safe": "true", "referrer": "shorts-pipeline",
    }
    headers = {"User-Agent": "shorts-pipeline/1.0"}
    token = env("POLLINATIONS_TOKEN")  # необязательно: бесплатный токен снимает часть лимитов
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = BASE + urllib.parse.quote(prompt, safe="")
    for _ in range(12):  # бесплатный лимит: «1 картинка / N секунд с IP» — ждём столько, сколько просят
        r = requests.get(url, params=params, headers=headers, timeout=180)
        if r.status_code not in (402, 429):
            break
        m = re.search(r"[Rr]etry after (\d+)", r.text)
        wait = int(m.group(1)) + 2 if m else int(r.headers.get("retry-after", 30))
        log.info("Pollinations: лимит бесплатного тарифа, жду %d с", wait)
        time.sleep(min(wait, 120))
    if r.status_code != 200:
        raise ImageError(f"HTTP {r.status_code}: {r.text[:200]}")
    return _as_image(r)


WATERMARK_CROP = float(env("POLLINATIONS_CROP", "0.06"))  # доля снизу, где бесплатный тариф ставит логотип


def grade(img: Image.Image) -> Image.Image:
    """Единая «киношная» цветокоррекция канала: мягкий S-контраст, холодные тени и тёплые света
    (teal & amber), чуть приглушённая насыщенность, виньетка. Делает разномастные кадры одним фильмом."""
    import numpy as np
    a = np.asarray(img.convert("RGB")).astype(np.float32) / 255.0
    a = a + 0.10 * (a - 0.5) * (1 - np.abs(2 * a - 1))            # S-кривая: глубже тени, ярче света
    lum = (0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2])[..., None]
    a = lum + (a - lum) * 0.88                                     # чуть меньше насыщенности
    shadow = np.clip(1 - lum * 2, 0, 1)                            # раздельное тонирование
    high = np.clip(lum * 2 - 1, 0, 1)
    a = a + shadow * np.array([-0.02, 0.015, 0.035]) + high * np.array([0.035, 0.015, -0.02])
    h, w = a.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    r = np.sqrt(((xx - w / 2) / (w / 2)) ** 2 + ((yy - h / 2) / (h / 2)) ** 2)
    a = a * (1 - 0.32 * np.clip(r - 0.45, 0, 1) ** 1.6)[..., None]  # виньетка
    return Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8))


def fit_vertical(img: Image.Image) -> Image.Image:
    """Срезает полосу с логотипом внизу, обрезка по центру, масштаб до 1080x1920 и цветокоррекция канала."""
    if WATERMARK_CROP > 0:
        img = img.crop((0, 0, img.width, int(img.height * (1 - WATERMARK_CROP))))
    return grade(ImageOps.fit(img, (VIDEO_W, VIDEO_H), method=Image.LANCZOS, centering=(0.5, 0.5)))


def generate_images(board: dict, run_dir: Path) -> list[Path]:
    img_dir = run_dir / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    characters = board.get("characters", [])
    paths: list[Path | None] = []
    for scene in board["scenes"]:
        i = scene["index"]
        path = img_dir / f"scene_{i:02d}.jpg"
        full_prompt = style.build_prompt(scene["prompt"], characters, scene_index=i)
        scene["full_prompt"] = full_prompt
        if path.exists() and path.stat().st_size > 10_000:
            paths.append(path)
            continue
        try:
            img = _download(full_prompt, (style.SEED + i) % (2**31))
            fit_vertical(img).save(path, quality=93)
            log.info("Картинка %d/%d готова (%dx%d → %dx%d)", i + 1, len(board["scenes"]),
                     img.width, img.height, VIDEO_W, VIDEO_H)
            paths.append(path)
        except Exception as exc:  # noqa: BLE001
            log.error("Сцена %d: картинка не получена (%s)", i, exc)
            paths.append(None)
        if not env("POLLINATIONS_TOKEN") or _GEN_OFF:
            time.sleep(float(env("POLLINATIONS_DELAY", "3")))  # пауза между запросами (лимит анонимного тарифа)

    ok = [p for p in paths if p]
    if len(ok) < max(1, len(paths) // 2):
        raise RuntimeError(f"Получено только {len(ok)} из {len(paths)} картинок — останавливаю конвейер")
    # пропуски заполняем соседними кадрами, чтобы видео не развалилось
    result: list[Path] = []
    for i, p in enumerate(paths):
        if p is None:
            p = next((paths[j] for j in list(range(i - 1, -1, -1)) + list(range(i + 1, len(paths))) if paths[j]), ok[0])
            log.warning("Сцена %d использует картинку соседней сцены: %s", i, p.name)
        result.append(p)
    return result
