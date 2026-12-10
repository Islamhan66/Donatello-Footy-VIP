"""Render a branded match illustration without a remote image dependency."""
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1080, 720
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def font(size, bold=False):
    try:
        return ImageFont.truetype(BOLD if bold else REGULAR, size)
    except OSError:
        return ImageFont.load_default(size=size)


def draw_fitted(draw, point, text, width, size, color, *, bold=False):
    for trial in range(size, 17, -2):
        selected = font(trial, bold)
        if draw.textlength(text, font=selected) <= width:
            break
    else:
        selected = font(17, bold)
        while len(text) > 1 and draw.textlength(text + "…", font=selected) > width:
            text = text[:-1]
        text += "…"
    draw.text(point, text, font=selected, fill=color, anchor="mm")


def match_poster(home, away, league, kickoff, probability=None):
    image = Image.new("RGB", (WIDTH, HEIGHT))
    draw = ImageDraw.Draw(image)
    for y in range(HEIGHT):
        fraction = y / HEIGHT
        draw.line((0, y, WIDTH, y), fill=(int(9 + 24 * fraction), int(18 + 4 * fraction),
                                                 int(29 + 36 * fraction)))
    draw.rounded_rectangle((42, 42, 1038, 678), radius=25, outline="#32d6a0", width=2)
    draw.line((180, 360, 900, 360), fill="#354259", width=2)
    draw.ellipse((420, 240, 660, 480), outline="#354259", width=2)
    draw_fitted(draw, (540, 108), "DONATELLO  /  MATCHDAY", 940, 30, "#60f1b9", bold=True)
    draw_fitted(draw, (540, 174), league.upper(), 900, 37, "#cad6e4")
    draw_fitted(draw, (540, 265), home, 920, 65, "#ffffff", bold=True)
    draw_fitted(draw, (540, 360), "VS", 250, 34, "#60f1b9", bold=True)
    draw_fitted(draw, (540, 454), away, 920, 65, "#ffffff", bold=True)
    draw_fitted(draw, (540, 553), kickoff, 900, 33, "#cad6e4")
    if probability is not None:
        draw_fitted(draw, (540, 620), f"Ana tahmin · %{probability * 100:.1f}",
                    940, 33, "#60f1b9", bold=True)
    data = BytesIO()
    image.save(data, format="JPEG", quality=90, optimize=True)
    return data.getvalue()
