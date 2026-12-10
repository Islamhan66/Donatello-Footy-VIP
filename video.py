"""Build portrait Telegram clips from an intro, an animated match card and an outro."""
import json
import subprocess
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from poster import match_poster

SIZE = "720x1280"
VIDEO_FILTER = (
    "scale=720:1280:force_original_aspect_ratio=decrease,"
    "pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24"
)
ENCODE = [
    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
    "-c:a", "aac", "-ar", "48000", "-ac", "2", "-threads", "2",
]
MAX_ASSET_SECONDS = 15


def run(program, *args, timeout=35):
    try:
        return subprocess.run([program, *args], capture_output=True, check=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(f"{program} could not process the video") from None


def normalize(source, target):
    metadata = json.loads(run("ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                              "-of", "json", str(source), timeout=8))
    audio = any(stream["codec_type"] == "audio" for stream in metadata.get("streams", []))
    args = ["-y", "-v", "error", "-i", str(source)]
    if not audio:
        args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    args += ["-map", "0:v:0", "-map", "0:a:0" if audio else "1:a:0",
             "-vf", VIDEO_FILTER, "-t", str(MAX_ASSET_SECONDS), "-shortest"]
    run("ffmpeg", *args, *ENCODE, str(target))


def animated_match(match, kickoff, directory):
    option = match["best_options"][0]
    graphic = match_poster(match["home_name"], match["away_name"], match["league_name"], kickoff, option["prob"])
    card = ImageOps.contain(Image.open(BytesIO(graphic)).convert("RGB"), (660, 1280))
    background = Image.new("RGB", (720, 1280), "#11182c")
    background.paste(card, ((720 - card.width) // 2, (1280 - card.height) // 2))
    art = directory / "match.png"
    background.save(art)
    middle = directory / "middle.mp4"
    motion = "zoompan=z='min(1+on*0.00055,1.08)':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=144:s=720x1280:fps=24"
    run("ffmpeg", "-y", "-v", "error", "-i", str(art), "-f", "lavfi", "-i",
        "anullsrc=channel_layout=stereo:sample_rate=48000", "-vf", motion, "-t", "6",
        *ENCODE, str(middle))
    return middle


def build_clip(match, kickoff, directory):
    directory = Path(directory)
    intro, outro = directory / "intro.mp4", directory / "outro.mp4"
    normalize(directory / "raw_intro", intro)
    normalize(directory / "raw_outro", outro)
    middle = animated_match(match, kickoff, directory)
    playlist = directory / "clips.txt"
    playlist.write_text("".join(f"file '{clip.name}'\n" for clip in (intro, middle, outro)))
    output = directory / "donatello.mp4"
    run("ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "1", "-i", str(playlist),
        "-c", "copy", "-movflags", "+faststart", str(output))
    return output
