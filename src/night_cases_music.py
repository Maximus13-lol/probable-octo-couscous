"""Original lo-fi arrangements for the Night Cases narration bed."""
from datetime import date
from pathlib import Path

from .long_pilot import ffmpeg

# Each arrangement has its own tempo and chord progression. No recorded samples.
TRACKS = (
    ("Архив после полуночи", 68, ((57, 60, 64, 67), (53, 57, 60, 64), (50, 53, 57, 60), (52, 56, 59, 62))),
    ("Тихий коридор", 74, ((52, 55, 59, 62), (48, 52, 55, 59), (55, 59, 62, 66), (50, 54, 57, 60))),
    ("Свет в окне", 70, ((53, 57, 60, 64), (55, 58, 62, 65), (57, 60, 64, 67), (48, 52, 55, 62))),
    ("Последняя папка", 66, ((50, 53, 57, 60), (55, 58, 62, 65), (46, 50, 53, 57), (57, 60, 64, 67))),
    ("Ранний поезд", 78, ((48, 52, 55, 59), (52, 55, 59, 62), (57, 60, 64, 67), (53, 57, 60, 67))),
)


def mix_music(video: Path, day: date, intro_seconds: float, video_seconds: float) -> str:
    from .music_gen import generate

    index = day.toordinal() % len(TRACKS)
    title, bpm, progression = TRACKS[index]
    narration_seconds = video_seconds - intro_seconds
    fade_in = min(1.5, narration_seconds / 2)
    fade_out = min(3, narration_seconds / 2)
    music = video.with_suffix(".music.wav")
    mixed = video.with_suffix(".music.mp4")
    try:
        # Four harmonic cycles form a reusable bed without keeping a full-length WAV.
        generate(music, duration=4 * len(progression) * 4 * 60 / bpm, seed=101 + index,
                 bpm=bpm, progression=progression, texture=0.25, seamless=True)
        filters = (
            f"[1:a]aresample=48000,highpass=f=70,lowpass=f=2200,volume=-29dB,"
            f"atrim=duration={narration_seconds:.6f},afade=t=in:d={fade_in:.6f},"
            f"afade=t=out:st={narration_seconds - fade_out:.6f}:d={fade_out:.6f},"
            f"adelay={round(intro_seconds * 48000)}S:all=1[bed];"
            "[0:a][bed]amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.98:level=0:latency=1[audio]"
        )
        ffmpeg("-i", str(video), "-stream_loop", "-1", "-i", str(music),
               "-filter_complex", filters, "-map", "0:v:0", "-map", "[audio]",
               "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(mixed))
        mixed.replace(video)
    finally:
        music.unlink(missing_ok=True)
        mixed.unlink(missing_ok=True)
    return title
