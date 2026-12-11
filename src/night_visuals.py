"""Plan visuals from what is actually said, and keep source photos intact."""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageDraw, ImageOps

from .long_preview import SIZE
from .night_edit import visual_facts

# Each subject has a different silhouette. No motif is chosen for its palette.
SUBJECTS = (
    ("wreck", r"затонул|затонув|кораблекруш|обломк|морском дне",
     r"wreck|sonar|shipwreck|затону"),
    ("ice", r"льд|льду|ледов|зимов|паковый|снег|замёрз|замерз",
     r"ice|snow|winter|arctic|frozen|лед|снег"),
    ("ships", r"корабл|судно|суда|судов|террор|эребус|парус",
     r"ship|erebus|terror|vessel|кораб|судн"),
    ("excavation", r"раскоп|археолог|культурн\w* сло|погребени",
     r"dig|excavation|archaeolog|ruins|раскоп"),
    ("artifact", r"диск|табличк|глин|керамик|оттиск|печать|знак|символ",
     r"disc|disk|clay|tablet|seal|artefact|artifact|диск"),
    ("document", r"рукопис|дневник|записк|письм|донесени|отч[её]т|страниц",
     r"manuscript|letter|diary|record|page|note|рукопис|письм"),
    ("supplies", r"провиант|продовольств|пайк|консерв|запас\w* еды|рацион",
     r"ration|provision|food|supply|пай|консерв"),
    ("lab", r"анализ|исследовани\w* образц|свинц|отравлени|экспертиз|микроскоп",
     r"sample|laborator|microscope|анализ"),
    ("people", r"экипаж|моряк|командир|капитан|матрос|команд",
     r"portrait|captain|crew|commander|портрет|экипаж"),
    ("map", r"маршрут|пролив|остров|берег|проход|побереж",
     r"map|route|strait|island|coast|карт|остров"),
)


def subjects(text: str) -> set[str]:
    return {name for name, spoken, _ in SUBJECTS if re.search(spoken, text, re.I)}


def visual_plan(shots: list[dict], occupied: set[int], cooldown: int, history: Counter) -> dict[int, str]:
    styles = {}
    recent = []
    used = Counter()
    seen_facts = set()
    for i, shot in enumerate(shots):
        distances, years = visual_facts(shot["text"])
        if distances and ("distance", *distances) not in seen_facts:
            style = "distance"
            seen_facts.add(("distance", *distances))
        elif i in occupied:
            style = "source"
        else:
            options = [kind for kind, _, _ in SUBJECTS if kind in subjects(shot["text"]) and kind != "map"]
            if years and ("timeline", *years) not in seen_facts:
                options.insert(0, "timeline")
            eligible = [kind for kind in options if kind not in recent]
            style = min(eligible, key=lambda kind: (used[kind], history[kind], options.index(kind)), default="excerpt")
            if style == "timeline":
                seen_facts.add(("timeline", *years))
        styles[i] = style
        if style not in {"source", "excerpt"}:
            used[style] += 1
        recent = (recent + [style])[-cooldown:]
    return styles


def archive_matches(shots: list[dict], assets: list[tuple], excluded: set[int]) -> dict:
    """Assign a real archive asset only when its metadata names the scene's subject."""
    positions = {}
    for asset in assets:
        item, _ = asset
        name = unquote(urlsplit(item["source_url"]).path).replace("_", " ")
        kinds = {kind for kind, _, pattern in SUBJECTS if re.search(pattern, name, re.I)}
        if not kinds:
            continue
        candidates = [
            (len(kinds & subjects(shot["text"])), i)
            for i, shot in enumerate(shots)
            if i not in excluded and i not in positions
        ]
        score, index = max(candidates, key=lambda pair: (pair[0], -pair[1]), default=(0, 0))
        if score:
            positions[index] = asset
    return positions


def frame_photo(source: Path, destination: Path) -> None:
    with Image.open(source) as image:
        photo = ImageOps.exif_transpose(image).convert("RGB")
    # Keep clearance for the later camera move, including at the frame corners.
    photo = ImageOps.contain(photo, (1136, 616), Image.Resampling.LANCZOS)
    backdrop = Image.new("RGB", SIZE, "#101820")
    draw = ImageDraw.Draw(backdrop)
    x, y = (SIZE[0] - photo.width) // 2, (SIZE[1] - photo.height) // 2
    draw.rectangle((x - 3, y - 3, x + photo.width + 2, y + photo.height + 2), fill="#a69b84")
    backdrop.paste(photo, (x, y))
    backdrop.save(destination, quality=94)


def depict_subject(draw: ImageDraw.ImageDraw, style: str, panel: str, accent: str, ink: str) -> None:
    if style == "ships":
        draw.polygon(((208, 444), (1034, 444), (918, 527), (330, 527)), fill=accent)
        for x, height in ((409, 207), (587, 158), (748, 230)):
            draw.line((x, height, x, 449), fill=ink, width=8)
            draw.polygon(((x + 12, height + 18), (x + 137, height + 137), (x + 12, height + 137)), fill=panel, outline=ink)
        draw.line((126, 539, 1150, 539), fill=ink, width=4)
    elif style == "ice":
        draw.rectangle((109, 320, 1171, 540), fill=panel)
        for shape in (
            ((110, 320), (251, 220), (469, 295), (516, 404), (368, 480), (182, 420)),
            ((523, 346), (613, 194), (791, 249), (867, 375), (724, 476), (579, 452)),
            ((866, 355), (929, 268), (1083, 240), (1169, 325), (1142, 447), (963, 483)),
        ):
            draw.polygon(shape, fill=ink, outline=accent, width=4)
    elif style == "wreck":
        draw.arc((180, 95, 1100, 710), 204, 335, fill=ink, width=4)
        draw.arc((265, 172, 1015, 641), 204, 335, fill=ink, width=4)
        draw.arc((351, 243, 929, 575), 204, 335, fill=ink, width=4)
        draw.polygon(((401, 413), (844, 378), (796, 458), (491, 487)), fill=panel, outline=accent, width=5)
        draw.line((635, 405, 589, 326), fill=accent, width=6)
    elif style in {"artifact", "excavation"}:
        if style == "artifact":
            for radius, color in ((177, ink), (148, accent), (116, panel)):
                draw.ellipse((640 - radius, 342 - radius, 640 + radius, 342 + radius), fill=color)
            draw.arc((471, 173, 809, 511), 190, 325, fill=panel, width=6)
        else:
            for i, color in enumerate((ink, panel, accent)):
                y = 221 + 86 * i
                draw.polygon(((196, y), (529, y + 23), (880, y - 11), (1084, y + 4),
                              (1084, y + 72), (196, y + 72)), fill=color)
            draw.ellipse((681, 361, 764, 414), fill="#172537", outline=ink, width=4)
    elif style == "supplies":
        for x in (350, 545, 740):
            draw.rounded_rectangle((x, 255, x + 169, 470), 23, fill=panel, outline=ink, width=5)
            draw.ellipse((x, 220, x + 169, 275), fill=accent, outline=ink, width=3)
            draw.rectangle((x + 4, 323, x + 165, 395), fill=ink)
    elif style == "lab":
        draw.line((425, 484, 876, 484), fill=ink, width=15)
        draw.arc((478, 219, 853, 490), 274, 65, fill=accent, width=24)
        draw.polygon(((540, 255), (624, 157), (687, 213), (603, 310)), fill=ink)
        draw.line((494, 385, 745, 385), fill=accent, width=13)
        draw.ellipse((558, 355, 633, 380), fill=panel, outline=ink, width=4)
    elif style == "people":
        for x, y in ((319, 302), (481, 240), (644, 212), (807, 240), (969, 302)):
            draw.ellipse((x - 38, y, x + 38, y + 76), fill=ink)
            draw.rounded_rectangle((x - 66, y + 84, x + 66, y + 190), 32, fill=panel, outline=accent, width=4)
