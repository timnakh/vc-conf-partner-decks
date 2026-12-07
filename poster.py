"""Media-partner posters: January 2027 portrait + LinkedIn square."""

from __future__ import annotations

import csv
import gc
import io
import json
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

from fill import (
    FONT_FILES,
    SAFE_FILE,
    _is_photo,
    _logo_by_company,
    _photo_from_row,
    _place_mark,
    _trim_mark,
    _wrap_text,
    ascii_filename,
    spill_payload,
)
from names import display_name

ROOT = Path(__file__).resolve().parent
POSTER_DIR = ROOT / "assets" / "posters"
SPEC_PATH = POSTER_DIR / "spec.json"
DEFAULT_URL = "https://vcconf.com/?15"
DEFAULT_LOGO_SCALE = 0.70
INK = (11, 31, 63, 255)
GRAD0 = (56, 163, 255)
GRAD1 = (31, 96, 224)
_SPEC: dict | None = None
_BASE: dict[str, Image.Image] = {}
_FONTS: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
_DUMMY = ImageDraw.Draw(Image.new("RGB", (1, 1)))


_SPEC_INV: dict | None = None


def _spec(variant: str = "") -> dict:
    """Poster layout. variant "investor" = the earlier investor-leaning design (Free Day 1 · 3-day pass for investors)."""
    global _SPEC, _SPEC_INV
    if variant == "investor":
        if _SPEC_INV is None:
            _SPEC_INV = json.loads((POSTER_DIR / "spec_investor.json").read_text())
        return _SPEC_INV
    if _SPEC is None:
        _SPEC = json.loads(SPEC_PATH.read_text())
    return _SPEC


def _base(kind: str, variant: str = "") -> Image.Image:
    key = f"{variant}:{kind}"
    cached = _BASE.get(key)
    if cached is not None:
        return cached
    path = POSTER_DIR / _spec(variant)[kind]["file"]
    im = Image.open(path).convert("RGB")
    _BASE[key] = im
    return im


def _font(weight: str, px: int) -> ImageFont.FreeTypeFont:
    key = (weight, int(px))
    cached = _FONTS.get(key)
    if cached is not None:
        return cached
    files = {
        "bold": "Inter-Bold.otf",
        "extrabold": "Inter-Bold.otf",
        "semibold": "Inter-SemiBold.otf",
        "regular": "Inter-Regular.otf",
    }
    font = ImageFont.truetype(str(FONT_FILES / files.get(weight, "Inter-Bold.otf")), px)
    _FONTS[key] = font
    return font


def apply_utm(url: str, company: str = "") -> str:
    """Keep the partner tracking URL as entered. ?15 / ?120 already identifies them."""
    raw = (url or DEFAULT_URL).strip()
    if not raw:
        raw = DEFAULT_URL
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw


def print_url(url: str) -> str:
    text = (url or "").strip()
    for prefix in ("https://", "http://"):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :]
            break
    if text.startswith("www."):
        text = text[4:]
    return text or "vcconf.com"


def poster_filename(pattern: str | None, name: str) -> str:
    raw = (pattern or "").strip() or "VC Conf poster — {name}.png"
    filled = (
        raw.replace("{name}", name.strip() or "partner")
        .replace("{template}", "медиапартнёр")
        .replace("{role}", "медиапартнёр")
    )
    cleaned = SAFE_FILE.sub("", filled)
    cleaned = " ".join(cleaned.split()).strip(" .")
    if not cleaned.lower().endswith(".png"):
        cleaned = (cleaned or "poster") + ".png"
    return cleaned or "poster.png"


def _tracked_width(text: str, font: ImageFont.FreeTypeFont, tracking: float) -> float:
    if not text:
        return 0
    dummy = _DUMMY
    width = 0.0
    last = len(text) - 1
    for i, ch in enumerate(text):
        width += dummy.textlength(ch, font=font)
        if i < last:
            width += tracking
    return width


def _draw_tracked(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, font, fill, tracking: float) -> float:
    x, y = xy
    dummy = _DUMMY
    last = len(text) - 1
    for i, ch in enumerate(text):
        draw.text((x, y), ch, font=font, fill=fill)
        x += dummy.textlength(ch, font=font)
        if i < last:
            x += tracking
    return x


def _draw_gradient_tracked(im: Image.Image, xy: tuple[float, float], text: str, font, tracking: float) -> None:
    dummy = _DUMMY
    x, y = xy
    total = max(_tracked_width(text, font, tracking), 1)
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    walked = 0.0
    last = len(text) - 1
    for i, ch in enumerate(text):
        t = walked / total
        fill = (
            round(GRAD0[0] + (GRAD1[0] - GRAD0[0]) * t),
            round(GRAD0[1] + (GRAD1[1] - GRAD0[1]) * t),
            round(GRAD0[2] + (GRAD1[2] - GRAD0[2]) * t),
            255,
        )
        draw.text((x, y), ch, font=font, fill=fill)
        step = dummy.textlength(ch, font=font)
        x += step
        walked += step
        if i < last:
            x += tracking
            walked += tracking
    im.paste(Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB"))


def _fit_company(text: str, max_px: int, min_px: int, width: int, top0: float) -> tuple[ImageFont.FreeTypeFont, list[str], float, float]:
    size = max_px
    font = _font("extrabold", size)
    tracking = -0.03 * size
    while _tracked_width(text, font, tracking) > width and size > min_px:
        size -= 1
        font = _font("extrabold", size)
        tracking = -0.03 * size
    top = top0 + 0.864 * (max_px - size)
    if _tracked_width(text, font, tracking) > width:
        lines = _wrap_text(text, font, width)[:2]
        return font, lines, top, 0
    return font, [text], top, tracking


def _png(im: Image.Image) -> bytes:
    out = io.BytesIO()
    im.save(out, format="PNG", compress_level=2)
    return out.getvalue()


def _preview(im: Image.Image, size: tuple[int, int]) -> bytes:
    buf = io.BytesIO()
    im.resize(size, Image.Resampling.BILINEAR).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def clamp_logo_scale(value) -> float:
    if value is None or value == "":
        return DEFAULT_LOGO_SCALE
    try:
        n = float(value)
    except (TypeError, ValueError):
        return DEFAULT_LOGO_SCALE
    if n > 1:
        n = n / 100.0
    return min(1.00, max(0.50, n))


def _contain_in_box(src: Image.Image, size: int) -> Image.Image:
    mark = _trim_mark(src)
    mw, mh = mark.size
    scale = min(size / max(mw, 1), size / max(mh, 1))
    nw = max(1, round(mw * scale))
    nh = max(1, round(mh * scale))
    mark = mark.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(mark, ((size - nw) // 2, (size - nh) // 2), mark)
    return canvas


def _circle_mask(size: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((1, 1, size - 2, size - 2), fill=255)
    return mask


def _partner_badge(src: Image.Image, inner: int, logo_scale: float, *, photo: bool) -> Image.Image:
    """Logo clipped to the inner circle so a white square cannot cover the ring."""
    aa = 4
    hi = max(aa, inner * aa)
    canvas = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    if photo:
        mark = _place_mark(src, hi, hi // 2)
        canvas.paste(mark, (0, 0), mark)
    else:
        slot = max(aa, round(inner * clamp_logo_scale(logo_scale)) * aa)
        mark = _contain_in_box(src, slot)
        ox = (hi - slot) // 2
        canvas.paste(mark, (ox, ox), mark)
    _r, _g, _b, a = canvas.split()
    canvas.putalpha(ImageChops.multiply(a, _circle_mask(hi)))
    return canvas.resize((inner, inner), Image.Resampling.LANCZOS)


# "Media Partner" pill baked into the base images: outer box, dot box, text box (measured).
PILLS = {
    "portrait": {"box": (261, 348, 507, 399), "dot": (278, 367, 291, 380), "text": (306, 364, 480, 383), "ink": (16, 36, 67)},
    "square": {"box": (222, 305, 438, 350), "dot": (237, 322, 248, 333), "text": (261, 319, 415, 335), "ink": (22, 41, 72)},
    "banner": {"box": (149, 407, 312, 436), "dot": (162, 417, 171, 426), "text": (181, 415, 295, 427), "ink": (11, 31, 63)},
}
PILL_BORDER = (217, 230, 247)


def _relabel_pill(im: Image.Image, kind: str, label: str) -> None:
    """Redraw the baked "Media Partner" pill with another label (e.g. Speaker)."""
    pill = PILLS.get(kind)
    if not pill or not label:
        return
    x0, y0, x1, y1 = pill["box"]
    dx0, dy0, dx1, dy1 = pill["dot"]
    tx0, ty0, tx1, ty1 = pill["text"]
    dot = im.crop((dx0 - 1, dy0 - 1, dx1 + 2, dy1 + 2))
    ref = _font("bold", 40)
    rb = _DUMMY.textbbox((0, 0), "Media Partner", font=ref)
    px = max(8, round(40 * (tx1 - tx0 + 1) / max(1, rb[2] - rb[0])))
    font = _font("bold", px)
    bb = _DUMMY.textbbox((0, 0), label, font=font)
    tw = bb[2] - bb[0]
    pad_r = x1 - tx1
    nx1 = tx0 + tw + pad_r
    # background under the old pill: copy the row just below it, column by column
    below = min(im.height - 1, y1 + 4)
    row = im.crop((x0 - 2, below, x1 + 3, below + 1))
    im.paste(row.resize((x1 - x0 + 5, y1 - y0 + 5)), (x0 - 2, y0 - 2))
    draw = ImageDraw.Draw(im)
    r = (y1 - y0) // 2
    draw.rounded_rectangle((x0, y0, nx1, y1), radius=r, fill=(255, 255, 255), outline=PILL_BORDER, width=2)
    im.paste(dot, (dx0 - 1, dy0 - 1))
    draw.text((tx0 - bb[0], ty0 - bb[1]), label, font=font, fill=pill["ink"])



PILL_BG = (238, 245, 254)
CARD_BORDER = (217, 230, 247)


def _grad_fill(size: tuple[int, int]) -> Image.Image:
    w, h = size
    g = Image.new("RGB", (w, 1))
    for x in range(w):
        t = x / max(1, w - 1)
        g.putpixel((x, 0), tuple(round(GRAD0[i] + (GRAD1[i] - GRAD0[i]) * t) for i in range(3)))
    return g.resize((w, h))


def _paste_circle(im: Image.Image, img: Image.Image, x: int, y: int, d: int) -> None:
    aa = 4
    m = Image.new("L", (d * aa, d * aa), 0)
    ImageDraw.Draw(m).ellipse((0, 0, d * aa - 1, d * aa - 1), fill=255)
    m = m.resize((d, d), Image.Resampling.LANCZOS)
    im.paste(img.convert("RGB").resize((d, d)), (x, y), m)


def _draw_pill(im: Image.Image, cx: float | None, x0: float | None, y: float, h: int, font_px: int, dot: int, label: str) -> float:
    """Light pill with a gradient dot and a bold label. Centered on cx, or starting at x0. Returns its right edge."""
    font = _font("bold", font_px)
    bb = _DUMMY.textbbox((0, 0), label, font=font)
    tw = bb[2] - bb[0]
    pad = round(h * 0.36)
    gap = round(dot * 0.9)
    w = pad + dot + gap + tw + pad
    left = (cx - w / 2) if cx is not None else x0
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle((left, y, left + w, y + h), radius=h // 2, fill=PILL_BG, outline=CARD_BORDER, width=2)
    dx = round(left + pad)
    dy = round(y + (h - dot) / 2)
    _paste_circle(im, _grad_fill((dot, dot)), dx, dy, dot)
    ty = y + (h - (bb[3] - bb[1])) / 2 - bb[1]
    draw.text((dx + dot + gap - bb[0], ty), label, font=font, fill=INK[:3])
    return left + w


def _fit_lines(text: str, max_px: int, min_px: int, width: int) -> tuple[ImageFont.FreeTypeFont, list[str], float]:
    size = max_px
    while size > min_px:
        f = _font("extrabold", size)
        if _tracked_width(text, f, -0.03 * size) <= width:
            return f, [text], -0.03 * size
        size -= 1
    f = _font("extrabold", min_px)
    if _tracked_width(text, f, -0.03 * min_px) <= width:
        return f, [text], -0.03 * min_px
    for size in range(max_px - 4, min_px - 1, -1):
        f = _font("extrabold", size)
        lines = _wrap_text(text, f, width)
        if len(lines) <= 2 and all(_DUMMY.textlength(l, font=f) <= width for l in lines):
            return f, lines, 0
    f = _font("extrabold", min_px)
    return f, _wrap_text(text, f, width)[:2], 0


def _draw_name_centered(im: Image.Image, s: dict, name: str) -> None:
    font, lines, tracking = _fit_lines(name, int(s["max"]), int(s["min"]), int(s["width"]))
    draw = ImageDraw.Draw(im)
    asc, desc = font.getmetrics()
    lh = round(font.size * 1.08)
    cap = font.getbbox("H")
    block = lh * (len(lines) - 1) + (cap[3] - cap[1])
    top = float(s["y"]) + (float(s["height"]) - block) / 2 - cap[1]
    for i, line in enumerate(lines):
        w = _tracked_width(line, font, tracking) if tracking else _DUMMY.textlength(line, font=font)
        x = float(s["cx"]) - w / 2
        if tracking:
            _draw_tracked(draw, (x, top + i * lh), line, font, INK, tracking)
        else:
            draw.text((x, top + i * lh), line, font=font, fill=INK)


def _draw_banner_group(im: Image.Image, g: dict, name: str, label: str, badge: Image.Image | None) -> None:
    """Banner partner card that hugs its content: ring + logo, name, pill."""
    from PIL import ImageFilter
    nf = None
    for size in range(int(g["name_max"]), int(g["name_min"]) - 1, -1):
        nf = _font("extrabold", size)
        if _tracked_width(name, nf, -0.03 * size) <= int(g["name_width"]):
            break
    ntr = -0.03 * nf.size
    name_w = _tracked_width(name, nf, ntr)
    pf = _font("bold", int(g["pill_font"]))
    pb = _DUMMY.textbbox((0, 0), label, font=pf)
    ph = int(g["pill_h"])
    pill_w = round(ph * 0.36) * 2 + int(g["pill_dot"]) + round(int(g["pill_dot"]) * 0.9) + (pb[2] - pb[0])
    x0, y0 = int(g["x"]), int(g["y"])
    ring = int(g["ring"])
    tx = x0 + 2 + int(g["pad_l"]) + ring + int(g["gap"])
    card_w = (tx - x0) + max(name_w, pill_w) + int(g["pad_r"])
    card_h = 2 + int(g["pad_t"]) * 2 + ring + 2
    # soft shadow + card
    sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((x0, y0 + 10, x0 + card_w, y0 + card_h + 10), radius=20, fill=(31, 96, 224, 20))
    sh = sh.filter(ImageFilter.GaussianBlur(15))
    base = Image.alpha_composite(im.convert("RGBA"), sh)
    im.paste(base.convert(im.mode))
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle((x0, y0, x0 + card_w, y0 + card_h), radius=20, fill=(255, 255, 255), outline=CARD_BORDER, width=2)
    rx, ry = x0 + 2 + int(g["pad_l"]), y0 + 2 + int(g["pad_t"])
    _paste_circle(im, _grad_fill((ring, ring)), rx, ry, ring)
    inner = int(g["inner"])
    off = (ring - inner) // 2
    _paste_circle(im, Image.new("RGB", (inner, inner), (255, 255, 255)), rx + off, ry + off, inner)
    if badge is not None:
        b = badge.convert("RGBA").resize((inner, inner), Image.Resampling.LANCZOS)
        _r, _g2, _b, a = b.split()
        b.putalpha(ImageChops.multiply(a, _circle_mask(inner)))
        im.paste(b, (rx + off, ry + off), b)
    draw = ImageDraw.Draw(im)
    nb = nf.getbbox("H")
    name_top = ry + 6
    _draw_tracked(draw, (tx, name_top - nb[1]), name, nf, INK, ntr)
    py = name_top + (nb[3] - nb[1]) + int(g["pill_gap"]) + 2
    _draw_pill(im, None, tx, py, ph, int(g["pill_font"]), int(g["pill_dot"]), label)

def _fill_kind(kind: str, name: str, shown_url: str, logo, logo_scale: float = DEFAULT_LOGO_SCALE, badge: str = "", code: str = "", variant: str = "", badge_img: Image.Image | None = None) -> Image.Image:
    spec = _spec(variant)[kind]
    im = _base(kind, variant).copy()
    label = badge or "Media Partner"
    if "group" in spec:
        im = im.convert("RGB")
        src_badge = badge_img
        if src_badge is None and logo is not None:
            if hasattr(logo, "seek"):
                logo.seek(0)
            src = Image.open(logo)
            src_badge = _partner_badge(src, int(spec["group"]["inner"]) * 3, logo_scale, photo=_is_photo(src))
        _draw_banner_group(im, spec["group"], name, label, src_badge)
        foot = spec["footer"]
        size = int(foot["size"])
        _draw_gradient_tracked(im, (float(foot["x"]), float(foot["y"])), shown_url, _font("extrabold", size), float(foot["tracking"]) * size)
        return im
    if "pill" in spec:
        badge = ""
    if badge:
        if im.mode != "RGBA":
            im = im.convert("RGBA")
        _relabel_pill(im, kind, badge)
    draw = ImageDraw.Draw(im)

    logo_s = spec["logo"]
    lx, ly, lw = int(logo_s["x"]), int(logo_s["y"]), int(logo_s["w"])
    if badge_img is not None:
        b = badge_img.convert("RGBA").resize((lw, lw), Image.Resampling.LANCZOS)
        _r, _g, _b2, a = b.split()
        b.putalpha(ImageChops.multiply(a, _circle_mask(lw)))
        im.paste(b, (lx, ly), b)
        draw = ImageDraw.Draw(im)
    elif logo is not None:
        if hasattr(logo, "seek"):
            logo.seek(0)
        src = Image.open(logo)
        badge = _partner_badge(src, lw, logo_scale, photo=_is_photo(src))
        im.paste(badge, (lx, ly), badge)
        draw = ImageDraw.Draw(im)

    name_s = spec["name"]
    if name_s.get("align") == "center":
        im2 = im if im.mode == "RGB" else im.convert("RGB")
        _draw_name_centered(im2, name_s, name)
        ps = spec["pill"]
        _draw_pill(im2, float(ps["cx"]), None, float(ps["y"]), int(ps["h"]), int(ps["font"]), int(ps["dot"]), label)
        im = im2
        draw = ImageDraw.Draw(im)
        foot = spec["footer"]
        size = int(foot["size"])
        font = _font("extrabold", size)
        tracking = float(foot["tracking"]) * size
        y = float(foot["y"])
        prefix = f"Code {code}: 10% off · " if code else "Register: "
        full_w = _tracked_width(prefix + shown_url, font, tracking)
        x = (im.width - full_w) / 2
        end_x = _draw_tracked(draw, (x, y), prefix, font, INK, tracking)
        _draw_gradient_tracked(im, (end_x, y), shown_url, font, tracking)
        return im
    font, lines, top, tracking = _fit_company(
        name, int(name_s["max"]), int(name_s["min"]), int(name_s["width"]), float(name_s["y"])
    )
    if name_s.get("pin_top"):
        top = float(name_s["y"])
        if len(lines) > 1:
            lines = [name]
    nx = float(name_s["x"])
    if len(lines) == 1:
        _draw_tracked(draw, (nx, top), lines[0], font, INK, tracking)
    else:
        spacing = round(font.size * 0.08)
        y = top
        for line in lines:
            draw.text((nx, y), line, font=font, fill=INK)
            bbox = _DUMMY.textbbox((0, 0), line, font=font)
            y += (bbox[3] - bbox[1]) + spacing

    foot = spec["footer"]
    size = int(foot["size"])
    font = _font("extrabold", size)
    tracking = float(foot["tracking"]) * size
    y = float(foot["y"])
    if foot.get("url_only"):
        rgb = im.convert("RGB")
        _draw_gradient_tracked(rgb, (float(foot["x"]), y), shown_url, font, tracking)
        return rgb
    if foot.get("cover"):
        cx0, cy0, cx1, cy1 = foot["cover"]
        sample_y = max(0, int(cy0) - 6)
        cover = im.getpixel((min(im.width - 1, int(cx0) + 8), sample_y))
        draw.rectangle([cx0, cy0, cx1, cy1], fill=cover)
    rgb = im.convert("RGB")
    if variant == "investor":
        prefix = "Register free: "
    else:
        prefix = f"Code {code}: 10% off · " if code else "Register: "
    full_w = _tracked_width(prefix + shown_url, font, tracking)
    x = (im.width - full_w) / 2
    draw = ImageDraw.Draw(rgb)
    end_x = _draw_tracked(draw, (x, y), prefix, font, INK, tracking)
    _draw_gradient_tracked(rgb, (end_x, y), shown_url, font, tracking)
    return rgb


def fill_poster(
    company: str,
    logo: Path | io.BytesIO | None = None,
    url: str = "",
    promo: str = "",
    first_name: str = "",
    posting_dates: str = "",
    first_post_date: str = "",
    confirmed: bool = True,
    logo_scale: float = DEFAULT_LOGO_SCALE,
    badge: str = "",
    title: str = "",
    badge_img: Image.Image | None = None,
    variant: str = "",
) -> dict:
    name = display_name(company) or (company or "").strip()
    if not name:
        raise ValueError("укажи название компании")
    entered = (url or DEFAULT_URL).strip() or DEFAULT_URL
    final_url = apply_utm(entered, name)
    shown_url = print_url(entered)
    code = (promo or "").strip().upper()
    scale = clamp_logo_scale(logo_scale)
    portrait = _fill_kind("portrait", (title or "").strip() or name, shown_url, logo, scale, badge, code, variant, badge_img)
    if logo is not None and hasattr(logo, "seek"):
        logo.seek(0)
    square = _fill_kind("square", (title or "").strip() or name, shown_url, logo, scale, badge, code, variant, badge_img)
    if logo is not None and hasattr(logo, "seek"):
        logo.seek(0)
    banner = _fill_kind("banner", (title or "").strip() or name, shown_url, logo, scale, badge, code, variant, badge_img)
    meta = {
        "company": name,
        "url": final_url,
        "promo": code,
        "first_name": (first_name or "").strip(),
        "posting_dates": (posting_dates or "").strip(),
        "first_post_date": (first_post_date or "").strip(),
        "confirmed": bool(confirmed),
        "logo_scale": scale,
        "kind": "speaker" if badge else "media-partner",
    }
    return {
        "portrait": _png(portrait),
        "square": _png(square),
        "banner": _png(banner),
        "preview": _preview(portrait, (410, 512)),
        "preview_square": _preview(square, (410, 410)),
        "preview_banner": _preview(banner, (480, 240)),
        "meta": meta,
    }


def fill_posters_from_csv(
    csv_file,
    logos_map: dict[str, bytes] | None = None,
    on_progress=None,
) -> tuple[list[dict], list[dict], list[str], list[dict]]:
    from fetch_logo import fetch_logo

    logos_map = logos_map or {}
    if hasattr(csv_file, "read"):
        reader = csv.DictReader(csv_file)
        fieldnames = [h for h in (reader.fieldnames or []) if h is not None]
        rows = list(reader)
    else:
        with Path(csv_file).open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            fieldnames = [h for h in (reader.fieldnames or []) if h is not None]
            rows = list(reader)
    if not rows:
        raise ValueError("CSV пустой")

    failed: list[dict] = []
    previews: list[dict] = []
    used: dict[str, int] = {}
    total = len(rows)
    for i, row in enumerate(rows, start=1):
        original = {(k or ""): (v or "").strip() for k, v in row.items() if k is not None}
        lower = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        company = display_name(
            lower.get("company") or lower.get("name") or lower.get("company_name") or ""
        )
        label = company or f"строка {i}"
        if on_progress:
            on_progress(i - 1, total, label)
        if not company:
            failed.append({"name": label, "url": "", "reason": "нет компании", "row": original})
            continue
        site = lower.get("website") or lower.get("site") or ""
        link = lower.get("link") or lower.get("url") or lower.get("utm") or ""
        promo = lower.get("promo") or lower.get("code") or lower.get("promocode") or ""
        first_name = (
            lower.get("first_name")
            or lower.get("firstname")
            or lower.get("contact")
            or ""
        )
        posting_dates = (
            lower.get("posting_dates")
            or lower.get("dates")
            or lower.get("planned_dates")
            or ""
        )
        first_post_date = (
            lower.get("first_post_date")
            or lower.get("first_post")
            or lower.get("post1_date")
            or ""
        )
        if "confirmed" in lower:
            from materials import as_confirmed as _kit_ok
            confirmed = _kit_ok(lower.get("confirmed"))
        else:
            confirmed = True
        logo_scale = clamp_logo_scale(
            lower.get("logo_scale") or lower.get("logo_pct") or lower.get("scale") or ""
        )
        photo_val = lower.get("logo") or lower.get("photo") or lower.get("image") or ""
        photo = _photo_from_row(photo_val, None, logos_map) if photo_val else None
        if photo is None:
            photo = _logo_by_company(company, logos_map)
        if photo is None and site:
            try:
                photo = fetch_logo(site)
            except Exception:
                photo = None
        try:
            filled = fill_poster(
                company,
                logo=photo,
                url=link,
                promo=promo,
                first_name=first_name,
                posting_dates=posting_dates,
                first_post_date=first_post_date,
                confirmed=confirmed,
                logo_scale=logo_scale,
            )
        except Exception as e:
            failed.append({"name": company, "url": link, "reason": str(e), "row": original})
            continue
        filename = poster_filename("", company)
        square_name = f"VC Conf poster — {company} (LinkedIn).png"
        banner_name = f"VC Conf banner — {company}.png"
        if filename in used:
            used[filename] += 1
            n = used[filename]
            filename = f"VC Conf poster — {company} ({n}).png"
            square_name = f"VC Conf poster — {company} (LinkedIn) ({n}).png"
            banner_name = f"VC Conf banner — {company} ({n}).png"
        else:
            used[filename] = 1
        portrait_path = spill_payload(filled["portrait"], ".png")
        square_path = spill_payload(filled["square"], ".png")
        banner_path = spill_payload(filled["banner"], ".png")
        previews.append(
            {
                "name": company,
                "jpeg": filled["preview"],
                "pdf_path": portrait_path,
                "filename": filename,
                "files": [
                    {"filename": filename, "pdf_path": portrait_path, "kind": "portrait"},
                    {"filename": square_name, "pdf_path": square_path, "kind": "square"},
                    {"filename": banner_name, "pdf_path": banner_path, "kind": "banner"},
                ],
                "row": original,
                "row_index": i - 1,
                "meta": filled["meta"],
            }
        )
        del filled
        gc.collect()
        if on_progress:
            on_progress(i, total, company)
    if on_progress:
        on_progress(total, total, "готово")
    return failed, previews, fieldnames, rows


def badge_from_poster(data: bytes) -> Image.Image | None:
    """Cut the partner's logo circle out of an existing poster (old or new design, same spot).
    Returns None when the circle is empty (plain white)."""
    im = Image.open(io.BytesIO(data)).convert("RGB")
    boxes = {(1080, 1350): (62, 256, 160), (1080, 1080): (61, 231, 130)}
    # v3 layout: the logo sits in a white partner card at the top right
    v3 = {(1080, 1350): ((740, 365), (802, 78, 140)), (1080, 1080): ((775, 318), (833, 67, 118))}
    spec = boxes.get(im.size)
    if not spec:
        return None
    probe = v3.get(im.size)
    if probe and min(im.getpixel(probe[0])) >= 250:
        spec = probe[1]
    x, y, w = spec
    crop = im.crop((x, y, x + w, y + w))
    inner = crop.crop((int(w * 0.2), int(w * 0.2), int(w * 0.8), int(w * 0.8)))
    lo = min(min(c) for c in inner.getdata())
    if lo > 235:
        return None
    return crop


def fill_investor_posters(company: str, logo=None, url: str = "", logo_scale: float = DEFAULT_LOGO_SCALE, badge_img=None) -> dict:
    """Investor-audience posters (earlier design: Free Day 1 livestream · 3-day pass for investors)."""
    name = display_name(company) or (company or "").strip()
    shown_url = print_url((url or DEFAULT_URL).strip() or DEFAULT_URL)
    scale = clamp_logo_scale(logo_scale)
    out = {}
    for kind in ("portrait", "square", "banner"):
        if logo is not None and hasattr(logo, "seek"):
            logo.seek(0)
        out[kind] = _png(_fill_kind(kind, name, shown_url, logo, scale, "", "", "investor", badge_img))
    return out
