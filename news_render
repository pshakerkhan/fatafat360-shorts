"""
Fatafat 360 - broadcast-style news Short renderer (free: Pillow + ffmpeg only).

Look: full-bleed photo with slow Ken Burns zoom, crossfades between scenes,
navy panel, red LIVE-style tag, big white headline, key points that slide in
one by one, scrolling ticker, progress bar, music ducked under the voice.
Layout respects YouTube Shorts UI safe zones (right ~120px, bottom ~300px).

Usage (from main.py):
    from news_render import render_news_video
    render_news_video(plan, raw_paths, "voice.mp3", "short.mp4")
"""
import glob
import os
import random
import subprocess

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, features

W, H = 1080, 1920
PHOTO_H = 1020
FPS = 30
XFADE = 0.4
TICKER_Y, TICKER_H, TICKER_LABEL_W = 1565, 70, 230
TICKER_SPEED = 160  # px/sec

BASE = os.path.dirname(os.path.abspath(__file__))
FONT_FILE = os.path.join(BASE, "assets/NotoSansDevanagari-Bold.ttf")
LOGO_FILE = os.path.join(BASE, "assets/logo.png")
MUSIC_DIR = os.path.join(BASE, "assets/music")  # drop royalty-free .mp3 files here

NAVY = (8, 14, 36)
NAVY2 = (14, 24, 58)
RED = (225, 6, 0)
DARK_RED = (140, 8, 8)
YELLOW = (255, 196, 0)
WHITE = (255, 255, 255)
GREY = (214, 222, 240)


# ----------------------------------------------------------------- helpers
def font(size):
    # Devanagari conjuncts/matras need the RAQM layout engine (libfribidi).
    eng = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC
    return ImageFont.truetype(FONT_FILE, size, layout_engine=eng)


LATIN_CANDIDATES = (
    os.path.join(BASE, "assets/NotoSans-Bold.ttf"),
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def latin_font(size):
    """Noto Sans Devanagari often has no A-Z glyphs; use a Latin font for brand text."""
    for c in LATIN_CANDIDATES:
        if os.path.exists(c):
            return ImageFont.truetype(c, size)
    return font(size)


def pick_font(text, size):
    return latin_font(size) if text.isascii() else font(size)


def make_text_background(sector, out, variant=0):
    """Photo-less 'text-first' backdrop: dark gradient, diagonal stripes, huge faint sector word."""
    pal = [((8, 14, 36), (125, 6, 12)), ((12, 20, 52), (150, 10, 10)), ((6, 10, 28), (95, 4, 22))][variant % 3]
    img = v_gradient(W, PHOTO_H, pal[0], pal[1])
    ov = Image.new("RGBA", (W, PHOTO_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    for k in range(-2, 8):
        x = k * 220 + variant * 70
        d.polygon([(x, 0), (x + 90, 0), (x + 90 - 420, PHOTO_H), (x - 420, PHOTO_H)], fill=(255, 255, 255, 14))
    gx = (200, 760, 480)[variant % 3]
    d.ellipse([(gx - 380, 180), (gx + 380, 940)], fill=(225, 6, 0, 46))
    size = 320
    while size > 120:
        f = font(size)
        if d.textlength(sector, font=f) <= W - 120:
            break
        size -= 20
    d.text((60, 300 + variant * 40), sector, font=f, fill=(255, 255, 255, 40))
    img.alpha_composite(ov)
    img.convert("RGB").save(out)


def wrap(draw, text, f, max_w):
    lines, cur = [], ""
    for w in text.split():
        t = f"{cur} {w}".strip()
        if draw.textlength(t, font=f) <= max_w:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def audio_duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", path])
    return float(out.decode().strip())


def v_gradient(w, h, c1, c2, a1=255, a2=255):
    """Vertical RGBA gradient c1->c2, alpha a1->a2."""
    g = Image.new("RGBA", (1, h))
    px = g.load()
    for y in range(h):
        k = y / max(h - 1, 1)
        px[0, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * k) for i in range(3)) + (
            int(a1 + (a2 - a1) * k),)
    return g.resize((w, h))


# ------------------------------------------------------------ image layers
def photo_layer(src, out):
    """1080x1020 photo. Landscape/low-res photos get a blurred fill so they
    never look stretched or pixelated."""
    im = Image.open(src).convert("RGB")
    w, h = im.size
    box = (W, PHOTO_H)
    if w / h >= 1.15:
        bg = ImageOps.fit(im, box, Image.Resampling.LANCZOS, centering=(0.5, 0.4))
        bg = bg.filter(ImageFilter.GaussianBlur(30)).point(lambda v: int(v * 0.5))
        fg = im.resize((W, int(h * W / w)), Image.Resampling.LANCZOS)
        if fg.height > PHOTO_H:
            fg = ImageOps.fit(fg, box, Image.Resampling.LANCZOS, centering=(0.5, 0.35))
        bg.paste(fg, (0, (PHOTO_H - fg.height) // 2 - 30))
        im = bg
    else:
        im = ImageOps.fit(im, box, Image.Resampling.LANCZOS, centering=(0.5, 0.3))
    im.save(out)


def draw_logo(canvas):
    try:
        if os.path.exists(LOGO_FILE):
            logo = Image.open(LOGO_FILE).convert("RGBA")
            logo.thumbnail((300, 84), Image.Resampling.LANCZOS)
            canvas.alpha_composite(logo, (40, 36))
            return
    except Exception as e:
        print("logo failed:", e)
    d = ImageDraw.Draw(canvas)
    f = latin_font(42)
    d.rounded_rectangle([(40, 36), (40 + 250, 36 + 70)], radius=12, fill=RED)
    d.text((58, 46), "FATAFAT", font=f, fill=WHITE)
    d.rounded_rectangle([(40 + 250, 36), (40 + 250 + 120, 36 + 70)], radius=12, fill=YELLOW)
    d.text((40 + 250 + 16, 46), "360", font=f, fill=NAVY)


def panel_layer(plan, out):
    sector = (plan.get("sector_mr") or "बातमी").strip()
    tag = f"{sector} अपडेट" if plan.get("is_update") else sector
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))

    # top shade for logo, fade from photo into panel
    canvas.alpha_composite(v_gradient(W, 260, (0, 0, 0), (0, 0, 0), 190, 0), (0, 0))
    canvas.alpha_composite(v_gradient(W, 300, NAVY, NAVY, 0, 255), (0, PHOTO_H - 300))
    canvas.alpha_composite(v_gradient(W, H - PHOTO_H, NAVY, NAVY2), (0, PHOTO_H))

    d = ImageDraw.Draw(canvas)
    d.rectangle([(0, PHOTO_H), (W, PHOTO_H + 6)], fill=RED)
    d.rectangle([(0, PHOTO_H), (260, PHOTO_H + 6)], fill=YELLOW)

    # sector chip straddling photo/panel
    chip_f = font(36)
    tw = d.textlength(tag, font=chip_f)
    cw = int(tw) + 110
    d.rounded_rectangle([(48, PHOTO_H - 42), (48 + cw, PHOTO_H + 30)], radius=14, fill=RED)
    d.ellipse([(72, PHOTO_H - 12), (90, PHOTO_H + 6)], fill=WHITE)
    d.text((106, PHOTO_H - 33), tag, font=chip_f, fill=WHITE)

    # headline: biggest size that fits in 3 lines
    headline = (plan.get("headline_card") or "").strip()
    max_w = 880
    y0 = PHOTO_H + 62
    for size in (68, 62, 56, 50, 46):
        hf = font(size)
        lines = wrap(d, headline, hf, max_w)
        if len(lines) <= 3:
            break
    lines = lines[:3]
    lh = int(size * 1.32)
    y = y0
    d.rectangle([(48, y + 6), (56, y + lh * len(lines) - 10)], fill=YELLOW)
    for ln in lines:
        d.text((76, y), ln, font=hf, fill=WHITE)
        y += lh
    div_y = y + 14
    d.rectangle([(76, div_y), (76 + 110, div_y + 8)], fill=RED)
    d.rectangle([(76 + 110, div_y), (76 + 150, div_y + 8)], fill=YELLOW)

    # fixed ticker label (scrolling text is a separate moving layer)
    d.rectangle([(0, TICKER_Y), (TICKER_LABEL_W, TICKER_Y + TICKER_H)], fill=YELLOW)
    lf = font(34)
    lab = "ताजी बातमी"
    d.text(((TICKER_LABEL_W - d.textlength(lab, font=lf)) / 2, TICKER_Y + 8), lab, font=lf, fill=NAVY)

    draw_logo(canvas)
    canvas.save(out)
    return div_y + 40  # y where bullets may start


def bullet_layers(points, y_start, prefix):
    """Cards sized to fit between y_start and the ticker. Returns [(path, y)]."""
    points = [p.strip() for p in (points or []) if p and p.strip()][:3]
    if not points:
        return []
    avail = TICKER_Y - 24 - y_start
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    for size in (38, 35, 32, 29, 26):
        bf = font(size)
        wrapped = [wrap(probe, p, bf, 760)[:2] for p in points]
        lh = int(size * 1.3)
        heights = [len(w) * lh + 26 for w in wrapped]
        if sum(heights) + 14 * (len(points) - 1) <= avail:
            break
    out, y = [], y_start
    for i, (lines, hh) in enumerate(zip(wrapped, heights)):
        img = Image.new("RGBA", (880, hh), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([(0, 0), (879, hh - 1)], radius=14, fill=(255, 255, 255, 30))
        d.rounded_rectangle([(0, 0), (10, hh - 1)], radius=5, fill=YELLOW)
        ty = 13
        for ln in lines:
            d.text((34, ty), ln, font=bf, fill=WHITE)
            ty += lh
        path = f"{prefix}_b{i + 1}.png"
        img.save(path)
        out.append((path, y))
        y += hh + 14
    return out


def ticker_layer(plan, out):
    """Scrolling band. Segments mix Devanagari and Latin fonts; dots are drawn."""
    sector = (plan.get("sector_mr") or "बातमी").strip()
    f_dev, f_lat = font(34), latin_font(32)
    segs = [(sector, f_dev), ("FATAFAT 360", f_lat),
            (plan.get("headline_card", ""), f_dev)]
    src = (plan.get("source_name") or "").strip()
    if src:
        segs += [("स्रोत:", f_dev), (src, pick_font(src, 32))]
    segs.append(("महाराष्ट्र व देश-विदेशातील घडामोडी", f_dev))
    return _retile(plan, segs, 70, out)


def _retile(plan, segs, gap, out):
    d0 = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    widths = [int(d0.textlength(t, font=f)) for t, f in segs]
    uw = sum(gap + 24 + w + gap - 24 for w in widths)
    reps = (uw + W) // uw + 2
    img = Image.new("RGB", (uw * reps, TICKER_H), DARK_RED)
    d = ImageDraw.Draw(img)
    x = 0
    for _ in range(reps):
        for (t, f), w in zip(segs, widths):
            d.ellipse([(x + gap - 10, TICKER_H // 2 - 7), (x + gap + 4, TICKER_H // 2 + 7)], fill=YELLOW)
            x += gap + 24
            d.text((x, 8), t, font=f, fill=WHITE)
            x += w + gap - 24
    img.save(out)
    return uw


# ------------------------------------------------------------------ render
def render_news_video(plan, raw_paths, voice_mp3, out_mp4, workdir="."):
    if not raw_paths:
        raise RuntimeError("No scene images.")
    os.makedirs(workdir, exist_ok=True)
    p = lambda name: os.path.join(workdir, name)

    voice_dur = audio_duration(voice_mp3)
    D = round(voice_dur + 1.0, 2)
    n = len(raw_paths)
    s = (D + (n - 1) * XFADE) / n          # seconds per scene (incl. overlap)
    F = int(round(s * FPS))

    layers = []
    for i, rp in enumerate(raw_paths):
        lp = p(f"layer_{i}.png")
        photo_layer(rp, lp)
        layers.append(lp)
    panel = p("panel.png")
    bullets_y = panel_layer(plan, panel)
    bullets = bullet_layers(plan.get("key_points_mr"), bullets_y, p("bl"))
    ticker = p("ticker.png")
    uw = ticker_layer(plan, ticker)

    music = sorted(glob.glob(os.path.join(MUSIC_DIR, "*.mp3")) +
                   glob.glob(os.path.join(MUSIC_DIR, "*.m4a")) +
                   glob.glob(os.path.join(MUSIC_DIR, "*.wav")))
    music_file = random.choice(music) if music else None

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for lp in layers:
        cmd += ["-i", lp]
    idx = n

    def still(path):
        nonlocal idx
        cmd.extend(["-loop", "1", "-framerate", str(FPS), "-t", str(D), "-i", path])
        idx += 1
        return idx - 1

    panel_i = still(panel)
    bullet_is = [still(bp) for bp, _ in bullets]
    ticker_i = still(ticker)
    cmd += ["-f", "lavfi", "-i", f"color=c=0xFFC400:s={W}x8:r={FPS}:d={D}"]
    prog_i = idx
    idx += 1
    cmd += ["-i", voice_mp3]
    voice_i = idx
    idx += 1
    if music_file:
        cmd += ["-stream_loop", "-1", "-i", music_file]
        music_i = idx
        idx += 1

    fc = []
    # Ken Burns per scene (alternating zoom-in-center / slow pan)
    for i in range(n):
        x = "(iw-iw/zoom)/2" if i % 2 == 0 else f"(iw-iw/zoom)*on/{F}"
        fc.append(
            f"[{i}:v]scale={W*2}:{PHOTO_H*2}:flags=lanczos,"
            f"zoompan=z='1+0.12*on/{F}':x='{x}':y='(ih-ih/zoom)/2':d={F}:s={W}x{PHOTO_H}:fps={FPS},"
            f"setsar=1,format=yuv420p[s{i}]")
    last = "s0"
    for i in range(1, n):
        off = round(i * (s - XFADE), 3)
        fc.append(f"[{last}][s{i}]xfade=transition=fade:duration={XFADE}:offset={off}[x{i}]")
        last = f"x{i}"
    fc.append(f"[{last}]pad={W}:{H}:0:0:color=0x080E24,format=yuv420p[base]")
    fc.append(f"[base][{panel_i}:v]overlay=0:0:format=auto[v0]")
    cur = "v0"
    n_b = len(bullets)
    for k, ((bp, by), bi) in enumerate(zip(bullets, bullet_is)):
        t0 = round(0.9 + k * (D - 2.2) / max(n_b, 1) * 0.8, 2)
        fc.append(f"[{bi}:v]format=rgba,fade=t=in:st={t0}:d=0.45:alpha=1[bf{k}]")
        fc.append(f"[{cur}][bf{k}]overlay=x='60-max(0,({t0}+0.45-t)*160)':y={by}:format=auto[vb{k}]")
        cur = f"vb{k}"
    fc.append(f"[{ticker_i}:v]crop={W - TICKER_LABEL_W}:{TICKER_H}:x='mod(t*{TICKER_SPEED},{uw})':y=0[tk]")
    fc.append(f"[{cur}][tk]overlay={TICKER_LABEL_W}:{TICKER_Y}[vt]")
    fc.append(f"[vt][{prog_i}:v]overlay=x='-{W}+{W}*t/{D}':y=0,format=yuv420p[vout]")

    # audio: voice (after a short beat) over ducked music, normalised to -14 LUFS
    if music_file:
        fc.append(f"[{voice_i}:a]aresample=48000,adelay=350:all=1,asplit=2[va][vb]")
        fc.append(f"[{music_i}:a]aresample=48000,volume=0.30[mu]")
        fc.append("[mu][va]sidechaincompress=threshold=0.03:ratio=10:attack=15:release=400[duck]")
        fc.append("[duck][vb]amix=inputs=2:duration=longest:normalize=0,"
                  "loudnorm=I=-14:TP=-1.5:LRA=11[aout]")
    else:
        fc.append(f"[{voice_i}:a]aresample=48000,adelay=350:all=1,"
                  "loudnorm=I=-14:TP=-1.5:LRA=11[aout]")

    cmd += ["-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]",
            "-t", str(D), "-r", str(FPS),
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart",
            out_mp4]
    subprocess.run(cmd, check=True)
    print(f"Rendered {out_mp4} ({D}s, {n} scenes, music={bool(music_file)})")
    return out_mp4
