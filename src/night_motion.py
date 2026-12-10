"""Offline documentary graphics for the long-form montage."""
from __future__ import annotations

import math
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .long_preview import FONT_PATH, SIZE, remove_stress
from .night_edit import visual_facts

PALETTES = (
    ("#11242b", "#253d43", "#f0bf72", "#92cec0"),
    ("#282125", "#493238", "#f2cb9b", "#d4977a"),
    ("#172537", "#263e51", "#edbf72", "#9ec8df"),
)


def motion_filter(seconds: float, index: int, *, fill: bool = True) -> str:
    """Slow camera move on a supersampled plate to avoid pixel jumps."""
    frames = max(1, math.ceil(seconds * 25))
    if fill:
        geometry = "scale=2560:1440:force_original_aspect_ratio=increase,crop=2560:1440"
    else:
        geometry = "scale=2560:1440:force_original_aspect_ratio=decrease,pad=2560:1440:(ow-iw)/2:(oh-ih)/2"
    progress = f"min(on/{frames},1)"
    start, end = (0.32, 0.62) if index % 2 else (0.64, 0.35)
    return (
        f"{geometry},zoompan=z='1.015+0.08*({progress})':"
        f"x='(iw-iw/zoom)*({start}+({end-start})*{progress})':"
        f"y='(ih-ih/zoom)*0.46':d={frames}:s=1280x720:fps=25,setsar=1"
    )


def create_graphic(shot: dict, index: int, background: Path, cue: Path, *, style: str) -> None:
    text = remove_stress(shot["text"]).casefold()
    caption = remove_stress(shot["caption"]).strip(" ,;:.—")
    distances, years = visual_facts(text)
    bg, panel, accent, ink = PALETTES[index % len(PALETTES)]
    picture = Image.new("RGB", SIZE, bg)
    draw = ImageDraw.Draw(picture)
    overlay = Image.new("RGBA", SIZE)
    label = ImageDraw.Draw(overlay)
    rng = random.Random(index)
    for x in range(40, 1280, 40):
        draw.line((x, 0, x, 720), fill=panel, width=1)
    for y in range(40, 720, 40):
        draw.line((0, y, 1280, y), fill=panel, width=1)

    if style == "distance":
        draw.rounded_rectangle((154, 145, 1126, 489), radius=38, fill=panel, outline=ink, width=3)
        draw.line((253, 397, 1027, 397), fill=ink, width=4)
        for x in range(253, 1028, 43):
            draw.line((x, 382 if x % 2 else 372, x, 415), fill=ink, width=3)
        label.text((640, 218), "РАССТОЯНИЕ", fill=ink, anchor="mm",
                   font=ImageFont.truetype(str(FONT_PATH), 30))
        label.text((640, 304), "   /   ".join(distances), fill=accent, anchor="mm",
                   font=ImageFont.truetype(str(FONT_PATH), 64 if len(distances) < 3 else 47))
    elif style == "timeline" and years:
        draw.line((180, 341, 1100, 341), fill=ink, width=4)
        offsets = [640] if len(years) == 1 else [245 + i * 790 // (len(years) - 1) for i in range(len(years))]
        for x, year in zip(offsets, years):
            draw.rounded_rectangle((x-78, 186, x+78, 293), radius=16, fill=panel, outline=ink, width=2)
            draw.line((x, 293, x, 341), fill=ink, width=3)
            draw.ellipse((x-15, 326, x+15, 356), fill=accent)
            label.text((x, 239), year, fill=accent, font=ImageFont.truetype(str(FONT_PATH), 52), anchor="mm")
    elif style == "document":
        draw.rounded_rectangle((286, 156, 994, 490), radius=24, fill=panel, outline=ink, width=3)
        for x in (318, 650):
            draw.rounded_rectangle((x, 175, x+310, 459), radius=14, fill="#d2b78a", outline="#907853", width=3)
            for y in range(210, 429, 25):
                left = x + rng.randint(19, 53)
                right = x + rng.randint(190, 280)
                draw.line((left, y, right, y), fill="#786347", width=3)
        draw.line((639, 181, 639, 461), fill=accent, width=5)
        x = rng.choice((395, 519, 725, 849))
        y = rng.randrange(241, 349)
        label.rounded_rectangle((x-47, y-31, x+105, y+56), radius=12, fill=(0, 0, 0, 36), outline=accent, width=5)
    elif style == "navigation":
        # A stylised navigation graphic. No inferred coordinates or named locations.
        for ring in range(4):
            inset = 24 * ring
            draw.ellipse((325+inset, 103+inset, 955-inset, 493-inset), outline=ink if ring == 0 else panel, width=3)
        draw.line((640, 129, 640, 466), fill=ink, width=2)
        draw.line((357, 298, 925, 298), fill=ink, width=2)
        for j in range(12):
            angle = j * math.pi / 6
            x, y = 640 + 220*math.cos(angle), 298 + 144*math.sin(angle)
            draw.ellipse((x-4, y-4, x+4, y+4), fill=ink)
        label.polygon(((640, 166), (592, 336), (640, 305), (690, 336)), fill=accent)
    elif style in {"chapter", "outro"}:
        draw.rounded_rectangle((85, 100, 1195, 550), radius=30, fill=panel, outline=ink, width=2)
        draw.line((151, 174, 151, 473), fill=accent, width=7)
        for n in range(3):
            y = 243 + n * 72
            draw.line((218, y, 505 + n * 12, y), fill=ink, width=4)
        if style == "outro":
            draw.rounded_rectangle((688, 170, 1146, 453), radius=20, outline=ink, width=3)
            label.text((366, 193), "СЛЕДУЮЩЕЕ ДЕЛО", fill=accent, anchor="mm",
                       font=ImageFont.truetype(str(FONT_PATH), 36))
        else:
            for n in range(3):
                x = 706 + n * 127
                label.rounded_rectangle((x, 249, x+85, 357), radius=12, outline=accent, width=4)
    else:
        # Abstract evidence graphic. It does not imply geographical or causal relationships.
        x = rng.randint(458, 518)
        y = rng.randint(203, 255)
        draw.rounded_rectangle((x-190, y-65, x+480, y+248), radius=28, fill=panel, outline=ink, width=3)
        for j in range(4):
            left = x + rng.randint(-145, -87)
            width = rng.randint(190, 355)
            draw.rounded_rectangle((left, y+j*41, left+width, y+j*41+12), radius=5, fill=ink)
        cx, cy = x+325, y+85
        label.ellipse((cx-76, cy-76, cx+76, cy+76), outline=accent, width=10)
        label.line((cx+54, cy+54, cx+132, cy+132), fill=accent, width=17)

    for size in (48, 41, 34, 28):
        font = ImageFont.truetype(str(FONT_PATH), size)
        if label.textlength(caption, font=font) <= 970:
            break
    while label.textlength(caption, font=font) > 970:
        caption = caption.rsplit(" ", 1)[0] if " " in caption else caption[:-1]
    if caption:
        width = label.textlength(caption, font=font)
        label.rounded_rectangle((610-width/2, 568, 670+width/2, 654), radius=16, fill=panel)
        label.text((640, 610), caption, fill="#fff6e6", font=font, anchor="mm")
    picture.save(background, quality=92)
    overlay.save(cue)
