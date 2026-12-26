"""
card_render.py - Fatafat 360 static news cards.

12 designs (6 layout structures x palettes) -> 1080x1920 PNG -> short MP4 with a
low siren/alert bed. Marathi text is shaped with Pillow's RAQM engine (needs libraqm /
libfribidi) and the bundled Mukta fonts in ./fonts (SIL OFL licence).

Public API:
    DESIGNS, CATEGORY_DESIGNS, CardTextOverflow
    marathi_time_label()
    render_card(plan, photos, out_png, design_id, source, photo_note="", time_label=None)
    render_card_video(png_path, out_mp4, seconds=9.0)

plan keys: headline_card, key_points_mr (3 items), kaay_arth, category_mr
"""
import math
import os
import subprocess
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont, ImageOps, features

W, H = 1080, 1920
HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.environ.get("CARD_FONT_DIR", os.path.join(HERE, "fonts"))
LOGO_PATH = os.environ.get("CARD_LOGO", os.path.join(HERE, "assets", "logo.png"))
SIREN_PATH = os.environ.get("CARD_SIREN", os.path.join(HERE, "assets", "siren.mp3"))
FONT_FILES = {"xb": "Mukta-ExtraBold.ttf", "b": "Mukta-Bold.ttf", "m": "Mukta-Medium.ttf"}
BRAND_A, BRAND_B = "फटाफट", "३६०"
CTA_TEXT = os.environ.get("CARD_CTA", "रोज ताज्या बातम्यांसाठी फॉलो करा")
LINE_PITCH = 1.3   # line pitch as a multiple of font size (Mukta ink is ~1.2x size tall)
INK_TOP = 0.22     # distance from the "la" anchor to the top of the ink, in font sizes


class CardTextOverflow(Exception):
    """Text cannot fit its box even at the minimum font size."""


# ------------------------------------------------------------------ utilities
def check_environment():
    if not features.check("raqm"):
        raise RuntimeError(
            "Pillow has no RAQM support: Marathi conjuncts would render wrongly. "
            "Install libraqm0 and libfribidi0 (apt) and use a Pillow wheel with raqm."
        )
    for fn in FONT_FILES.values():
        if not os.path.exists(os.path.join(FONT_DIR, fn)):
            raise RuntimeError(f"Missing font {fn} in {FONT_DIR}")


@lru_cache(maxsize=512)
def font(kind, size):
    return ImageFont.truetype(
        os.path.join(FONT_DIR, FONT_FILES[kind]), size, layout_engine=ImageFont.Layout.RAQM
    )


def line_h(f):
    return int(f.size * LINE_PITCH)


def rgb(c):
    return ImageColor.getrgb(c) if isinstance(c, str) else tuple(c)[:3]


def rgba(c, a):
    return rgb(c) + (a,)


def dev_digits(s):
    return str(s).translate(str.maketrans("0123456789", "०१२३४५६७८९"))


def marathi_time_label(now=None):
    ist = now or datetime.now(timezone(timedelta(hours=5, minutes=30)))
    h = ist.hour
    part = "सकाळी" if 5 <= h < 12 else "दुपारी" if 12 <= h < 16 else "संध्याकाळी" if 16 <= h < 20 else "रात्री"
    return dev_digits(f"आज, {part} {h % 12 or 12}:{ist.minute:02d}")


def wrap(text, f, max_w):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if not cur or f.getlength(t) <= max_w:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def fit_text(text, kind, box_w, box_h, max_size, min_size, max_lines=None):
    for size in range(max_size, min_size - 1, -2):
        f = font(kind, size)
        lines = wrap(text, f, box_w)
        lh = line_h(f)
        if max_lines and len(lines) > max_lines:
            continue
        if len(lines) * lh > box_h:
            continue
        if max(f.getlength(l) for l in lines) > box_w:
            continue
        return f, lines, lh
    raise CardTextOverflow(f"does not fit: {text[:50]}")


def draw_lines(d, lines, f, x, y, lh, fill, align="l", w=0, stroke=0, stroke_fill=None, shadow=None):
    for i, ln in enumerate(lines):
        tw = f.getlength(ln)
        tx = x if align == "l" else (x + (w - tw) / 2 if align == "c" else x + w - tw)
        ty = y + i * lh - f.size * INK_TOP
        if shadow:
            d.text((tx + shadow[0], ty + shadow[1]), ln, font=f, fill=shadow[2], anchor="la")
        d.text((tx, ty), ln, font=f, fill=fill, anchor="la",
               stroke_width=stroke, stroke_fill=stroke_fill)


class Ctx:
    def __init__(self, plan, photos, pal, source, time_label, photo_note):
        self.img = vgradient(pal["bg1"], pal["bg2"])
        self.d = ImageDraw.Draw(self.img, "RGBA")  # RGB canvas + RGBA draw mode = blended alpha
        self.plan, self.pal = plan, pal
        self.photos = photos
        self.source, self.time_label, self.photo_note = source, time_label, photo_note

    def redraw(self):
        self.d = ImageDraw.Draw(self.img, "RGBA")


def vgradient(c1, c2, size=(W, H)):
    g = Image.linear_gradient("L").resize(size, Image.BILINEAR)
    return Image.composite(Image.new("RGB", size, rgb(c2)), Image.new("RGB", size, rgb(c1)), g)


def blend(base, layer, pos=(0, 0)):
    """Alpha-composite an RGBA layer onto an opaque RGB canvas, in place."""
    base.paste(layer.convert("RGB"), pos, layer.getchannel("A"))


def text_block(ctx, text, kind, box, max_size, min_size, fill, align="l", max_lines=None,
               valign="top", stroke=0, stroke_fill=None, shadow=None):
    x0, y0, x1, y1 = box
    f, lines, lh = fit_text(text, kind, x1 - x0, y1 - y0, max_size, min_size, max_lines)
    total = len(lines) * lh
    y = y0 if valign == "top" else y0 + (y1 - y0 - total) / 2
    draw_lines(ctx.d, lines, f, x0, y, lh, fill, align, x1 - x0, stroke, stroke_fill, shadow)
    return y + total


# --------------------------------------------------------------------- decor
def halftone(img, color, alpha=34, step=30, r=5):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    for yi, y in enumerate(range(0, H + step, step)):
        off = step // 2 if yi % 2 else 0
        for x in range(-step, W + step, step):
            ld.ellipse((x + off - r, y - r, x + off + r, y + r), fill=rgba(color, alpha))
    blend(img, layer)


def stripes(img, color, alpha=30, gap=70, width=20):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    for i in range(-H, W, gap):
        ld.line([(i, 0), (i + H, H)], fill=rgba(color, alpha), width=width)
    blend(img, layer)


def circles(img, color, alpha=28):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    for cx, cy, r in ((900, 260, 300), (120, 1250, 260), (980, 1500, 200), (300, 120, 140)):
        ld.ellipse((cx - r, cy - r, cx + r, cy + r), fill=rgba(color, alpha))
    blend(img, layer)


def apply_decor(ctx):
    p = ctx.pal
    kind = p.get("decor", "none")
    if kind == "halftone":
        halftone(ctx.img, p["accent"])
    elif kind == "stripes":
        stripes(ctx.img, p["accent"])
    elif kind == "circles":
        circles(ctx.img, p["accent"])
    ctx.redraw()


def fade_overlay(img, color, y_start, y_full, max_alpha=240):
    """Vertical colour fade: transparent above y_start, max_alpha below y_full."""
    a = Image.new("L", (1, H), 0)
    for y in range(H):
        v = 0 if y <= y_start else (max_alpha if y >= y_full else int(max_alpha * (y - y_start) / (y_full - y_start)))
        a.putpixel((0, y), v)
    layer = Image.new("RGBA", (W, H), rgb(color) + (0,))
    layer.putalpha(a.resize((W, H)))
    blend(img, layer)


# -------------------------------------------------------------------- photos
def rounded_mask(size, r):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), r, fill=255)
    return m


def photo_boxes(n, box, gap=10):
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if n <= 1:
        return [box]
    if n == 2:
        if h > w * 1.1:
            half = (h - gap) // 2
            return [(x0, y0, x1, y0 + half), (x0, y0 + half + gap, x1, y1)]
        half = (w - gap) // 2
        return [(x0, y0, x0 + half, y1), (x0 + half + gap, y0, x1, y1)]
    bigw = int(w * 0.62)
    hh = (h - gap) // 2
    return [(x0, y0, x0 + bigw, y1), (x0 + bigw + gap, y0, x1, y0 + hh),
            (x0 + bigw + gap, y0 + hh + gap, x1, y1)]


def paste_photos(ctx, box, radius=0, border=None, border_w=8):
    photos = ctx.photos[:3]
    if not photos:
        fallback_art(ctx, box, radius)
        return
    for im_path, b in zip(photos, photo_boxes(len(photos), box)):
        im = Image.open(im_path).convert("RGB")
        w, h = b[2] - b[0], b[3] - b[1]
        tile = ImageOps.fit(im, (w, h), method=Image.LANCZOS, centering=(0.5, 0.33))
        ctx.img.paste(tile, (b[0], b[1]), rounded_mask((w, h), radius) if radius else None)
        if border:
            ctx.d.rounded_rectangle(b, radius, outline=border, width=border_w)


def fallback_art(ctx, box, radius):
    """Last resort when no picture is available: a branded graphic, never a blank hole."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    art = vgradient(ctx.pal["accent"], ctx.pal["bg2"], (w, h))
    ad = ImageDraw.Draw(art, "RGBA")
    ad.ellipse((w * 0.55, -h * 0.2, w * 1.2, h * 0.7), fill=(255, 255, 255, 36))
    ad.ellipse((-w * 0.2, h * 0.5, w * 0.45, h * 1.2), fill=(0, 0, 0, 40))
    f = font("xb", int(min(w, h) * 0.34))
    ad.text((w / 2, h / 2), BRAND_B, font=f, fill=(255, 255, 255, 120), anchor="mm")
    ctx.img.paste(art, (x0, y0), rounded_mask((w, h), radius) if radius else None)


# --------------------------------------------------------------- brand blocks
def draw_logo(ctx, x, y, h):
    if os.path.exists(LOGO_PATH):
        lg = Image.open(LOGO_PATH).convert("RGBA")
        w = int(lg.width * h / lg.height)
        lg = lg.resize((w, h), Image.LANCZOS)
        blend(ctx.img, lg, (x, y))
        return w
    f = font("xb", int(h * 0.64))
    wa, wb = f.getlength(BRAND_A), f.getlength(BRAND_B)
    pad = int(h * 0.3)
    w = int(pad * 3 + wa + wb)
    ctx.d.rounded_rectangle((x, y, x + w, y + h), h // 4, fill="#D90429")
    ctx.d.text((x + pad, y + h / 2), BRAND_A, font=f, fill="#FFFFFF", anchor="lm")
    ctx.d.text((x + pad * 2 + wa, y + h / 2), BRAND_B, font=f, fill="#FFD60A", anchor="lm")
    return w


def draw_header(ctx, with_logo=True):
    if with_logo:
        draw_logo(ctx, 48, 56, 84)
    f = font("b", 34)
    ctx.d.text((W - 56, 98), ctx.time_label, font=f, fill=ctx.pal["muted"], anchor="rm")


def draw_chip(ctx, x, y, text, bg=None, fg=None, size=40, anchor_right=False):
    p = ctx.pal
    f = font("xb", size)
    w = int(f.getlength(text) + size * 1.1)
    h = int(size * 1.7)
    if anchor_right:
        x -= w
    ctx.d.rounded_rectangle((x, y, x + w, y + h), h // 2, fill=bg or p["chip_bg"])
    ctx.d.text((x + w / 2, y + h / 2), text, font=f, fill=fg or p["chip_fg"], anchor="mm")
    return x + w, y + h


def draw_bullets(ctx, box, fill, max_size=50, min_size=32, gap=16, marker=None):
    p = ctx.pal
    marker = marker or p.get("marker", "dot")
    items = ctx.plan["key_points_mr"]
    x0, y0, x1, y1 = box
    indent = 58
    w, hbox = x1 - x0 - indent, y1 - y0
    chosen = None
    for size in range(max_size, min_size - 1, -2):
        f = font("b", size)
        lh = line_h(f)
        blocks = [wrap(t, f, w) for t in items]
        if any(max(f.getlength(l) for l in b) > w for b in blocks):
            continue
        total = sum(len(b) for b in blocks) * lh + gap * (len(items) - 1)
        if total <= hbox:
            chosen = (f, lh, blocks, total)
            break
    if not chosen:
        raise CardTextOverflow("bullets do not fit")
    f, lh, blocks, total = chosen
    y = y0 + (hbox - total) / 2
    for i, b in enumerate(blocks):
        cy = y + f.size * 0.58
        mx = x0 + 18
        if marker == "dot":
            ctx.d.ellipse((mx - 12, cy - 12, mx + 12, cy + 12), fill=p["marker_c"])
        elif marker == "square":
            ctx.d.rounded_rectangle((mx - 12, cy - 12, mx + 12, cy + 12), 6, fill=p["marker_c"])
        elif marker == "bar":
            ctx.d.rounded_rectangle((x0, y + 6, x0 + 10, y + len(b) * lh - 6), 5, fill=p["marker_c"])
        else:  # numbered disc
            ctx.d.ellipse((mx - 24, cy - 24, mx + 24, cy + 24), fill=p["marker_c"])
            ctx.d.text((mx, cy), dev_digits(i + 1), font=font("xb", 34), fill=p["marker_fg"], anchor="mm")
        draw_lines(ctx.d, b, f, x0 + indent, y, lh, fill)
        y += len(b) * lh + gap


def draw_meaning(ctx, box, bg, fg, label_bg, label_fg, border=None):
    x0, y0, x1, y1 = box
    ctx.d.rounded_rectangle(box, 30, fill=bg, outline=border, width=4 if border else 0)
    label = "काय अर्थ?"
    lf = font("xb", 34)
    lw = int(lf.getlength(label) + 48)
    ctx.d.rounded_rectangle((x0 + 28, y0 - 26, x0 + 28 + lw, y0 + 26), 26, fill=label_bg)
    ctx.d.text((x0 + 28 + lw / 2, y0), label, font=lf, fill=label_fg, anchor="mm")
    text_block(ctx, ctx.plan["kaay_arth"], "b", (x0 + 32, y0 + 34, x1 - 32, y1 - 14), 44, 28, fg,
               max_lines=3, valign="middle")


def draw_source_cta_footer(ctx):
    p = ctx.pal
    d = ctx.d
    d.text((48, 1474), f"स्रोत: {ctx.source}", font=font("m", 32), fill=p["muted"], anchor="lm")
    y, h = 1520, 100
    d.rounded_rectangle((40, y, W - 40, y + h), h // 2, fill=p["cta_bg"])
    pill_w = 250
    f, lines, _ = fit_text(CTA_TEXT, "b", W - 80 - pill_w - 60, 60, 38, 26, 1)
    d.text((40 + 40, y + h / 2), lines[0], font=f, fill=p["cta_fg"], anchor="lm")
    d.rounded_rectangle((W - 40 - pill_w - 12, y + 12, W - 40 - 12, y + h - 12), (h - 24) // 2, fill=p["cta_pill"])
    d.text((W - 40 - 12 - pill_w / 2, y + h / 2), "फॉलो करा", font=font("xb", 38), fill=p["cta_pill_fg"], anchor="mm")
    # footer band: faint brand + picture credit (YouTube's own UI covers part of this area)
    layer = Image.new("RGBA", (W, 260), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((W / 2, 130), f"{BRAND_A} {BRAND_B}", font=font("xb", 150),
                               fill=rgba(p["text"], 30), anchor="mm")
    blend(ctx.img, layer, (0, 1660))
    if ctx.photo_note:
        d.text((W / 2, 1668), ctx.photo_note, font=font("m", 28), fill=p["muted"], anchor="mm")


# ----------------------------------------------------------- layout structures
def s1_top_photo(ctx):
    p, d, plan = ctx.pal, ctx.d, ctx.plan
    draw_header(ctx)
    paste_photos(ctx, (40, 180, 1040, 740), radius=36, border=p["accent"])
    draw_chip(ctx, 66, 206, plan["category_mr"])
    d.rounded_rectangle((40, 760, 1040, 1000), 30, fill=p["panel"])
    text_block(ctx, plan["headline_card"], "xb", (72, 772, 1008, 990), 92, 54, p["panel_fg"], max_lines=3, valign="middle")
    draw_bullets(ctx, (40, 1022, 1040, 1262), p["text"])
    draw_meaning(ctx, (40, 1296, 1040, 1436), p["meaning_bg"], p["meaning_fg"], p["accent"], p["accent_fg"])


def s2_full_bleed(ctx):
    p, d, plan = ctx.pal, ctx.d, ctx.plan
    if ctx.photos:
        im = Image.open(ctx.photos[0]).convert("RGB")
        ctx.img.paste(ImageOps.fit(im, (W, H), method=Image.LANCZOS, centering=(0.5, 0.35)), (0, 0))
        ctx.redraw()
        fade_overlay(ctx.img, p["bg1"], 520, 1020, 244)
        blend(ctx.img, Image.new("RGBA", (W, 330), (0, 0, 0, 90)), (0, 0))
        ctx.redraw()
        for i, extra in enumerate(ctx.photos[1:3]):
            t = ImageOps.fit(Image.open(extra).convert("RGB"), (250, 250), method=Image.LANCZOS)
            x = W - 56 - 250 - i * 270
            ctx.img.paste(t, (x, 200), rounded_mask((250, 250), 28))
            d.rounded_rectangle((x, 200, x + 250, 450), 28, outline=p["accent"], width=6)
    else:
        fallback_art(ctx, (0, 0, W, 900), 0)
    draw_header(ctx)
    draw_chip(ctx, 56, 190, plan["category_mr"])
    d.rounded_rectangle((56, 748, 74, 1000), 9, fill=p["accent"])
    text_block(ctx, plan["headline_card"], "xb", (98, 740, 1030, 1008), 96, 54, "#FFFFFF", max_lines=3,
               valign="middle", stroke=3, stroke_fill=rgba("#000000", 200))
    draw_bullets(ctx, (56, 1030, 1030, 1262), "#FFFFFF")
    draw_meaning(ctx, (40, 1296, 1040, 1436), p["meaning_bg"], p["meaning_fg"], p["accent"], p["accent_fg"])


def s3_photo_middle(ctx):
    p, d, plan = ctx.pal, ctx.d, ctx.plan
    draw_header(ctx)
    d.rounded_rectangle((40, 200, 54, 560), 7, fill=p["accent"])
    text_block(ctx, plan["headline_card"], "xb", (80, 190, 1030, 570), 104, 56, p["text"], max_lines=4, valign="middle")
    paste_photos(ctx, (40, 590, 1040, 1000), radius=64, border=p["accent"], border_w=10)
    draw_chip(ctx, 70, 616, plan["category_mr"])
    draw_bullets(ctx, (50, 1022, 1030, 1262), p["text"])
    draw_meaning(ctx, (40, 1296, 1040, 1436), p["meaning_bg"], p["meaning_fg"], p["accent"], p["accent_fg"])


def s4_tv(ctx):
    p, d, plan = ctx.pal, ctx.d, ctx.plan
    d.rectangle((0, 0, W, 150), fill=rgba(p["panel"], 255))
    draw_logo(ctx, 40, 34, 82)
    draw_chip(ctx, W - 40, 40, "ताज्या बातम्या", bg=p["accent"], fg=p["accent_fg"], size=34, anchor_right=True)
    paste_photos(ctx, (0, 150, W, 700), radius=0)
    draw_chip(ctx, 40, 176, plan["category_mr"])
    d.rectangle((0, 700, W, 930), fill=rgba(p["accent"], 255))
    d.rectangle((0, 700, 22, 930), fill=rgba("#FFFFFF", 255))
    text_block(ctx, plan["headline_card"], "xb", (60, 708, 1030, 924), 90, 52, p["accent_fg"], max_lines=3, valign="middle")
    draw_bullets(ctx, (50, 950, 1030, 1172), p["text"])
    d.rectangle((0, 1186, W, 1256), fill=rgba(p["panel"], 255))
    ticker = f"{plan['category_mr']}  •  {ctx.time_label}  •  स्रोत: {ctx.source}"
    f, lines, _ = fit_text(ticker, "b", W - 80, 60, 34, 24, 1)
    d.text((40, 1221), lines[0], font=f, fill="#FFFFFF", anchor="lm")
    draw_meaning(ctx, (40, 1296, 1040, 1436), p["meaning_bg"], p["meaning_fg"], p["accent"], p["accent_fg"])


def s5_newspaper(ctx):
    p, d, plan = ctx.pal, ctx.d, ctx.plan
    f = font("xb", 124)
    d.text((W / 2, 232), f"{BRAND_A} {BRAND_B}", font=f, fill=p["text"], anchor="mm")
    d.rectangle((60, 312, W - 60, 318), fill=p["text"])
    d.rectangle((60, 326, W - 60, 329), fill=p["text"])
    d.text((W / 2, 362), f"{ctx.time_label}   •   {plan['category_mr']}", font=font("b", 34), fill=p["muted"], anchor="mm")
    text_block(ctx, plan["headline_card"], "xb", (60, 396, 1020, 652), 96, 54, p["text"], max_lines=3, valign="middle")
    paste_photos(ctx, (60, 672, 1020, 1086), radius=0, border=p["text"], border_w=5)
    # bullets separated by thin rules
    draw_bullets(ctx, (60, 1106, 1020, 1296), p["text"], max_size=46, gap=14, marker="square")
    draw_meaning(ctx, (60, 1322, 1020, 1440), p["meaning_bg"], p["meaning_fg"], p["text"], "#FFFFFF", border=p["text"])


def s6_tilted(ctx):
    p, d, plan = ctx.pal, ctx.d, ctx.plan
    draw_header(ctx)
    tw, th = 880, 430
    tile = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    tctx = Ctx(plan, ctx.photos, p, ctx.source, ctx.time_label, ctx.photo_note)
    tctx.img = tile
    tctx.d = ImageDraw.Draw(tile, "RGBA")
    paste_photos(tctx, (0, 0, tw, th), radius=18)
    frame = Image.new("RGBA", (tw + 36, th + 36), rgba("#FFFFFF", 255))
    frame.alpha_composite(tile, (18, 18))
    frame = frame.rotate(3, expand=True, resample=Image.BICUBIC)
    shadow = Image.new("RGBA", frame.size, (0, 0, 0, 0))
    shadow.putalpha(frame.getchannel("A").point(lambda v: min(v, 120)))
    shadow = shadow.filter(ImageFilter.GaussianBlur(14))
    px = (W - frame.width) // 2
    blend(ctx.img, shadow, (px + 10, 220 + 16))
    blend(ctx.img, frame, (px, 220))
    ctx.redraw()
    draw_chip(ctx, 70, 200, plan["category_mr"])
    text_block(ctx, plan["headline_card"], "xb", (60, 748, 1020, 1000), 96, 54, "#FFFFFF", max_lines=3,
               valign="middle", shadow=(2, 3, "#00000055"))
    d.rounded_rectangle((40, 1022, 1040, 1280), 34, fill=rgba("#FFFFFF", 38), outline=rgba("#FFFFFF", 90), width=2)
    draw_bullets(ctx, (60, 1030, 1020, 1272), "#FFFFFF", max_size=46, gap=12)
    draw_meaning(ctx, (40, 1312, 1040, 1440), p["meaning_bg"], p["meaning_fg"], p["accent"], p["accent_fg"])


STRUCTURES = {
    "s1": s1_top_photo, "s2": s2_full_bleed, "s3": s3_photo_middle,
    "s4": s4_tv, "s5": s5_newspaper, "s6": s6_tilted,
}


def pal(bg1, bg2, text, muted, accent, accent_fg, panel, panel_fg, chip_bg, chip_fg, cta_bg, cta_fg,
        cta_pill, cta_pill_fg, meaning_bg, meaning_fg, marker="dot", marker_c=None, marker_fg="#000000",
        decor="none"):
    return dict(bg1=bg1, bg2=bg2, text=text, muted=muted, accent=accent, accent_fg=accent_fg, panel=panel,
                panel_fg=panel_fg, chip_bg=chip_bg, chip_fg=chip_fg, cta_bg=cta_bg, cta_fg=cta_fg,
                cta_pill=cta_pill, cta_pill_fg=cta_pill_fg, meaning_bg=meaning_bg, meaning_fg=meaning_fg,
                marker=marker, marker_c=marker_c or accent, marker_fg=marker_fg, decor=decor)


DESIGNS = {
    "D01": ("s1", pal("#7A0010", "#D3001A", "#FFFFFF", "#FFD9DD", "#FFD400", "#1A1A1A", "#FFFFFF", "#B3000F",
                      "#FFD400", "#1A1A1A", "#FFFFFF", "#8E0012", "#FFD400", "#1A1A1A", "#FFF3C4", "#3A0008",
                      decor="halftone")),
    "D02": ("s2", pal("#07162E", "#0B2A57", "#FFFFFF", "#B8D4FF", "#3DD6FF", "#04202B", "#0B2A57", "#FFFFFF",
                      "#3DD6FF", "#04202B", "#0B2A57", "#FFFFFF", "#3DD6FF", "#04202B", "#E6F6FF", "#07162E",
                      marker="square")),
    "D03": ("s3", pal("#FF9A1F", "#C2410C", "#FFFFFF", "#FFE6C7", "#FFFFFF", "#7C2D12", "#7C2D12", "#FFFFFF",
                      "#7C2D12", "#FFFFFF", "#7C2D12", "#FFFFFF", "#FFFFFF", "#7C2D12", "#FFF4E0", "#5A1D0A",
                      marker="dot", decor="circles")),
    "D04": ("s4", pal("#06214A", "#0A3A7A", "#FFFFFF", "#BBD3F5", "#E11D2E", "#FFFFFF", "#04152F", "#FFFFFF",
                      "#E11D2E", "#FFFFFF", "#04152F", "#FFFFFF", "#E11D2E", "#FFFFFF", "#FFFFFF", "#06214A",
                      marker="bar", marker_c="#FFFFFF")),
    "D05": ("s5", pal("#F6F0E0", "#EDE4CC", "#141414", "#5A5446", "#B3000F", "#FFFFFF", "#FFFFFF", "#141414",
                      "#B3000F", "#FFFFFF", "#141414", "#F6F0E0", "#B3000F", "#FFFFFF", "#FFFFFF", "#141414",
                      marker="square", marker_c="#B3000F")),
    "D06": ("s6", pal("#3B0A6E", "#C026D3", "#FFFFFF", "#F0D4FF", "#FDE047", "#2B0A4D", "#3B0A6E", "#FFFFFF",
                      "#FDE047", "#2B0A4D", "#2B0A4D", "#FFFFFF", "#FDE047", "#2B0A4D", "#FFF7C2", "#2B0A4D",
                      marker="num", marker_c="#FDE047", marker_fg="#2B0A4D", decor="circles")),
    "D07": ("s1", pal("#052E1A", "#0B7A43", "#FFFFFF", "#C7F0D8", "#FACC15", "#1F2D00", "#FFFFFF", "#064E2B",
                      "#FACC15", "#1F2D00", "#FFFFFF", "#064E2B", "#FACC15", "#1F2D00", "#ECFFF3", "#053D22",
                      marker="num", marker_c="#FACC15", marker_fg="#1F2D00", decor="circles")),
    "D08": ("s3", pal("#04111A", "#0E7490", "#FFFFFF", "#A5E8F5", "#22D3EE", "#04202B", "#04202B", "#FFFFFF",
                      "#22D3EE", "#04202B", "#04202B", "#FFFFFF", "#22D3EE", "#04202B", "#E0FAFF", "#04111A",
                      marker="bar", decor="stripes")),
    "D09": ("s2", pal("#1A0507", "#4A0A12", "#FFFFFF", "#FFC9CF", "#EF4444", "#FFFFFF", "#2A0A0E", "#FFFFFF",
                      "#EF4444", "#FFFFFF", "#2A0A0E", "#FFFFFF", "#EF4444", "#FFFFFF", "#FFE4E6", "#1A0507",
                      marker="dot")),
    "D10": ("s4", pal("#111827", "#1F2937", "#FFFFFF", "#D1D5DB", "#F97316", "#111827", "#0B1220", "#FFFFFF",
                      "#F97316", "#111827", "#0B1220", "#FFFFFF", "#F97316", "#111827", "#FFEDD5", "#111827",
                      marker="num", marker_c="#F97316", marker_fg="#111827", decor="stripes")),
    "D11": ("s5", pal("#FFFFFF", "#F1F5F9", "#0F172A", "#475569", "#1D4ED8", "#FFFFFF", "#FFFFFF", "#0F172A",
                      "#1D4ED8", "#FFFFFF", "#0F172A", "#FFFFFF", "#1D4ED8", "#FFFFFF", "#EFF6FF", "#0F172A",
                      marker="dot", marker_c="#1D4ED8")),
    "D12": ("s6", pal("#1E1B4B", "#F43F5E", "#FFFFFF", "#FFE0E6", "#FCD34D", "#3B0A1B", "#1E1B4B", "#FFFFFF",
                      "#FCD34D", "#3B0A1B", "#2A0F2E", "#FFFFFF", "#FCD34D", "#3B0A1B", "#FFF1C2", "#3B0A1B",
                      marker="bar", marker_c="#FCD34D", decor="circles")),
}

CATEGORY_DESIGNS = {
    "महाराष्ट्र": ["D03", "D01", "D12"], "देश": ["D04", "D02", "D08"], "राजकारण": ["D01", "D05", "D09"],
    "अर्थकारण": ["D07", "D11", "D08"], "क्रीडा": ["D10", "D04", "D06"], "मनोरंजन": ["D06", "D12", "D02"],
    "तंत्रज्ञान": ["D08", "D02", "D11"], "आरोग्य": ["D07", "D11", "D03"], "शेती": ["D07", "D03", "D11"],
    "नोकरी": ["D11", "D08", "D05"], "शिक्षण": ["D11", "D05", "D08"], "हवामान": ["D08", "D04", "D07"],
    "जग": ["D04", "D09", "D02"],
}


# ------------------------------------------------------------------ rendering
def render_card(plan, photos, out_png, design_id, source, photo_note="", time_label=None):
    check_environment()
    structure, palette = DESIGNS[design_id]
    ctx = Ctx(plan, list(photos or [])[:3], palette, source, time_label or marathi_time_label(), photo_note)
    apply_decor(ctx)
    STRUCTURES[structure](ctx)
    draw_source_cta_footer(ctx)
    ctx.img.save(out_png, format="PNG")
    return out_png


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {r.stderr[-1500:]}")


def render_card_video(png_path, out_mp4, seconds=9.0):
    """Static card + siren bed. Uses assets/siren.mp3 if present, else a synthesized
    soft alert tone (no copyright). 1080x1920, 30fps, H.264 + AAC 44.1k stereo."""
    fade_out = max(seconds - 0.8, 0.1)
    if os.path.exists(SIREN_PATH):
        audio_in = ["-stream_loop", "-1", "-i", SIREN_PATH]
        vol = "volume=0.55,"
    else:
        expr = "0.30*sin(2*PI*720*t+300*sin(2*PI*0.7*t))"
        audio_in = ["-f", "lavfi", "-i", f"aevalsrc={expr}:s=44100:d={seconds}"]
        vol = "lowpass=f=2600,volume=0.55,"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-framerate", "30", "-t", str(seconds), "-i", png_path,
        *audio_in,
        "-vf", "format=yuv420p",
        "-af", f"{vol}atrim=0:{seconds},afade=t=in:d=0.3,afade=t=out:st={fade_out:.2f}:d=0.8",
        "-c:v", "libx264", "-tune", "stillimage", "-preset", "medium", "-crf", "18", "-r", "30",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "160k",
        "-t", str(seconds), "-movflags", "+faststart", out_mp4,
    ]
    _run(cmd)
    return out_mp4
