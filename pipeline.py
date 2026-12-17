"""
Fatafat 360 - verified Marathi news Shorts pipeline.

Flow: fresh RSS items -> Gemini ranks -> full article text (trafilatura)
-> Gemini writes script ONLY from that text -> number check + Gemini fact-check
-> real article photos (up to 3 distinct) -> generic illustration fallback ->
text-first graphics as the very last resort (never AI images of real events)
-> Marathi voice -> broadcast render (news_render.py) -> QA gates -> upload.

Env knobs (all optional):
  DRY_RUN=true            render only, no upload, no state change
  UPLOAD_PRIVACY=public   public (default) | unlisted | private
  ALLOW_SENSITIVE=true    set false to skip crime/death/communal/political-allegation stories
  ALLOW_AI_FALLBACK=true  when no real photo is found, use a generic AI illustration
                          (no people, not the event) instead of a text-only background
  MAX_AGE_HOURS=36        ignore older feed items
  GEMINI_MODEL / VERIFY_MODEL
"""
import asyncio
import calendar
import hashlib
import io
import json
import os
import random
import re
import subprocess
import time
import urllib.parse
from datetime import datetime, timezone

import edge_tts
import feedparser
import requests
import trafilatura
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from gtts import gTTS
from PIL import Image, ImageStat

from news_render import make_text_background, render_news_video

STATE_FILE = "state/posted_urls.json"
FEEDS_FILE = "feeds.txt"
REPORT_FILE = "run_report.json"

MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
VERIFY_MODEL = os.environ.get("VERIFY_MODEL", MODEL)
MAX_AGE_HOURS = int(os.environ.get("MAX_AGE_HOURS", "36"))
ALLOW_SENSITIVE = os.environ.get("ALLOW_SENSITIVE", "true").lower() == "true"
ALLOW_AI_FALLBACK = os.environ.get("ALLOW_AI_FALLBACK", "true").lower() == "true"
PRIVACY = os.environ.get("UPLOAD_PRIVACY", "public").lower()
MIN_ARTICLE_CHARS = 300
MAX_TRIES = 6

# Junk images are matched on whole path/filename tokens (so "Rubicon" or a CDN folder
# called "default" no longer rejects a real photo). Size and flatness checks do the rest.
BAD_IMAGE_RE = re.compile(
    r"(doubleclick|googlesyndication|gravatar\.com|/favicon|"
    r"(^|[/_\-.=])(logo|logos|avatar|icon|icons|sprite|placeholder|dummy|noimage|no-image|"
    r"default-image|default_image|banner-ad|1x1|pixel|app-store|play-store)([/_\-.?=]|$))",
    re.I,
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/*,*/*;q=0.8",
}

REPORT = {"started": datetime.now(timezone.utc).isoformat(), "events": []}


def log(msg, **kw):
    print(msg)
    REPORT["events"].append({"msg": msg, **kw})


# ------------------------------------------------------------------ history
def load_history():
    if not os.path.exists(STATE_FILE):
        return [], set()
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError:
        return [], set()
    records, seen = [], set()
    for item in raw:
        if isinstance(item, str):
            rec = {"id": item}
        elif isinstance(item, dict) and item.get("id"):
            rec = dict(item)
        else:
            continue
        records.append(rec)
        seen.add(rec["id"])
    return records, seen


def save_history(records):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(records[-500:], f, ensure_ascii=False, indent=2)


# ------------------------------------------------------------ feeds / dedupe
_STRIP = ".,:;!?\"'()[]-–—|‘’“”"


def _tokens(text):
    out = set()
    for t in (text or "").lower().split():
        t = t.strip(_STRIP)
        if len(t) > 1:
            out.add(t)
    return out


def is_similar(a, b, threshold=0.55):
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= threshold


def is_plausible_news_image(url):
    if not url or not url.startswith(("http://", "https://")):
        return False
    return not BAD_IMAGE_RE.search(url)


def extract_entry_image(entry):
    for attr in ("media_content", "media_thumbnail", "enclosures"):
        for item in getattr(entry, attr, None) or []:
            url = item.get("url") if isinstance(item, dict) else getattr(item, "url", None)
            if is_plausible_news_image(url):
                return url
    summary = getattr(entry, "summary", "") or ""
    for m in re.finditer(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', summary, re.I):
        if is_plausible_news_image(m.group(1)):
            return m.group(1)
    return None


def fetch_fresh_candidates(seen_ids, history):
    with open(FEEDS_FILE, "r", encoding="utf-8") as f:
        feeds = [l.strip() for l in f if l.strip() and not l.startswith("#")]

    recent_titles = [r.get("title", "") for r in history[-80:] if r.get("title")]
    now = time.time()
    candidates = []
    for url in feeds:
        try:
            parsed = feedparser.parse(url, agent=HEADERS["User-Agent"])
        except Exception as e:
            log(f"Feed parse error ({url}): {e}")
            continue
        source = (parsed.feed.get("title") if parsed.feed else "") or urllib.parse.urlparse(url).netloc
        for entry in parsed.entries[:6]:
            title = (getattr(entry, "title", "") or "").strip()
            link = getattr(entry, "link", "") or ""
            if not title or not link:
                continue
            story_id = hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
            if story_id in seen_ids:
                continue
            ts = entry.get("published_parsed") or entry.get("updated_parsed")
            age_h = None
            if ts:
                age_h = (now - calendar.timegm(ts)) / 3600.0
                if age_h > MAX_AGE_HOURS:
                    continue
            if any(is_similar(title, t) for t in recent_titles):
                continue
            if any(is_similar(title, c["title"]) for c in candidates):
                continue
            summary = re.sub(r"<[^>]+>", " ", getattr(entry, "summary", "") or "")
            summary = re.sub(r"\s+", " ", summary).strip()[:300]
            candidates.append({
                "id": story_id,
                "title": title,
                "summary": summary,
                "link": link,
                "source": source.strip(),
                "age_hours": round(age_h, 1) if age_h is not None else None,
                "image_url": extract_entry_image(entry),
            })
    candidates.sort(key=lambda c: (c["age_hours"] is None, c["age_hours"] or 0))
    return candidates[:20]


# ------------------------------------------------------------------ article
def og_image(html, base_url):
    pats = [
        r'<meta[^>]+property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image["\']',
    ]
    for pat in pats:
        m = re.search(pat, html, re.I)
        if m:
            u = urllib.parse.urljoin(base_url, m.group(1).strip())
            if is_plausible_news_image(u):
                return u
    return None


def collect_page_images(html, base_url, limit=12):
    """Every plausible photo URL on the page, best candidates first:
    og/twitter image, image_src, JSON-LD images, then <img> tags (lazy-load aware)."""
    found = []

    def add(u):
        if not u or not isinstance(u, str):
            return
        u = urllib.parse.urljoin(base_url, u.strip().replace("&amp;", "&"))
        if is_plausible_news_image(u) and u not in found:
            found.append(u)

    add(og_image(html, base_url))
    m = re.search(r'<link[^>]+rel=["\']image_src["\'][^>]+href=["\']([^"\']+)["\']', html, re.I)
    if m:
        add(m.group(1))

    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.I | re.S):
        try:
            data = json.loads(block)
        except Exception:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                img = node.get("image") or node.get("thumbnailUrl")
                if isinstance(img, str):
                    add(img)
                elif isinstance(img, list):
                    for i in img:
                        add(i if isinstance(i, str) else (i or {}).get("url"))
                elif isinstance(img, dict):
                    add(img.get("url"))
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))

    for tag in re.findall(r"<img[^>]+>", html, re.I):
        for attr in ("data-src", "data-lazy-src", "data-original", "src"):
            mm = re.search(rf'(?<![\w-]){attr}=["\']([^"\']+)["\']', tag, re.I)
            if mm:
                add(mm.group(1))
                break
        if len(found) >= limit:
            break
    return found[:limit]


def _resolve_url(url):
    """Google News RSS links are redirect stubs; decode them to the real publisher URL."""
    if not url:
        return None
    if "news.google.com" not in url:
        return url
    try:
        from googlenewsdecoder import gnewsdecoder
        res = gnewsdecoder(url, interval=1)
        if res.get("decoded_url"):  # key is "success" or "status" depending on version
            return res["decoded_url"]
        log(f"Google News link could not be decoded: {res}")
    except Exception as e:
        log(f"Google News decode error: {e}")
    return None


def _extract_text(content):
    try:
        return (trafilatura.extract(
            content, include_comments=False, include_tables=False) or "").strip()
    except Exception:
        return ""


def fetch_article(url):
    """Full article text + photo URLs, with fallbacks. None if every attempt fails."""
    url = _resolve_url(url)
    if not url:
        return None
    images, final_url, text = [], url, ""

    # 1) direct fetch with browser-like headers
    try:
        r = requests.get(url, headers={**HEADERS, "Accept-Language": "mr-IN,mr;q=0.9,en;q=0.8"}, timeout=25)
        log(f"Article GET {r.status_code} {len(r.content)}B {url}")
        if r.ok:
            final_url = r.url
            text = _extract_text(r.content)
            images = collect_page_images(r.text, r.url)
            log(f"  extracted {len(text)} chars, {len(images)} image candidates")
    except Exception as e:
        log(f"Article direct fetch failed ({url}): {e}")

    # 2) trafilatura's own downloader
    if len(text) < MIN_ARTICLE_CHARS:
        try:
            dl = trafilatura.fetch_url(url)
            if dl:
                text = max(text, _extract_text(dl), key=len)
                log(f"  trafilatura fetch -> {len(text)} chars")
        except Exception as e:
            log(f"  trafilatura fetch failed: {e}")

    # 3) free reader proxy as last resort (bypasses many bot blocks)
    if len(text) < MIN_ARTICLE_CHARS or not images:
        try:
            jr = requests.get("https://r.jina.ai/" + url, headers={"Accept": "text/plain"}, timeout=40)
            if jr.ok and "<html" not in jr.text[:800].lower():
                for u in re.findall(r"!\[[^\]]*\]\((https?://[^)\s]+)", jr.text):
                    if is_plausible_news_image(u) and u not in images:
                        images.append(u)
                if len(text) < MIN_ARTICLE_CHARS and len(jr.text) > len(text):
                    body = jr.text.split("Markdown Content:", 1)[-1]
                    body = re.sub(r"!?\[[^\]]*\]\([^)]*\)", " ", body)   # strip links/images
                    body = re.sub(r"[#*_>`]", " ", body)
                    body = re.sub(r"\s+", " ", body).strip()
                    text = body
                    log(f"  reader fallback -> {len(text)} chars")
        except Exception as e:
            log(f"  reader fallback failed: {e}")

    if not text:
        return None
    return {
        "text": text[:7000],
        "image": images[0] if images else None,
        "images": images,
        "url": final_url,
    }


# ------------------------------------------------------------------- gemini
_client = None


def gemini_json(prompt, model=MODEL, retries=4):
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    last = None
    for attempt in range(retries):
        try:
            resp = _client.models.generate_content(
                model=model,
                contents=prompt,
                config={"response_mime_type": "application/json", "temperature": 0.2},
            )
            txt = (resp.text or "").strip()
            txt = re.sub(r"^```(?:json)?|```$", "", txt, flags=re.M).strip()
            return json.loads(txt)
        except Exception as e:
            last = e
            wait = 5 * (2 ** attempt)
            log(f"Gemini attempt {attempt + 1} failed ({e}); retry in {wait}s")
            time.sleep(wait)
    raise last


def select_stories(candidates, history):
    recent = [
        {"topic": r.get("topic") or r.get("title", ""), "facts": r.get("facts", "")}
        for r in history[-30:]
        if (r.get("topic") or r.get("title")) and not r.get("rejected")
    ]
    view = [
        {k: c[k] for k in ("id", "title", "summary", "source", "age_hours")}
        for c in candidates
    ]
    prompt = f"""
You are the news editor of 'Fatafat 360', a fast, factual Marathi news Shorts channel
(Maharashtra, business, sports, entertainment, tech/auto, health, agriculture, jobs).

Already covered (do NOT repeat unless there is a concrete NEW development):
{json.dumps(recent, ensure_ascii=False)}

Candidates:
{json.dumps(view, ensure_ascii=False)}

Choose up to 6 stories, best first. Prefer concrete, verifiable facts (decisions, results,
launches, figures, dates). Avoid opinion pieces, rumours, speculation, clickbait, listicles.
Rotate across sectors. For each choice give:
 "id", "sector_mr" (short Marathi label), "is_update" (true only if it adds NEW facts to an
 already-covered topic), "sensitive" (true for crime/accusations, deaths/casualties,
 communal or religious tension, political allegations, unverified health claims).
If nothing is worth publishing return an empty list.
Return ONLY JSON: {{"ranked": [ ... ]}}
"""
    data = gemini_json(prompt)
    return [p for p in data.get("ranked", []) if isinstance(p, dict) and p.get("id")][:MAX_TRIES]


def write_script(cand, article_text, pick):
    prompt = f"""
You write scripts for 'Fatafat 360', a factual Marathi news Shorts channel.

SOURCE: {cand['source']}
ARTICLE TITLE: {cand['title']}
ARTICLE TEXT:
\"\"\"
{article_text}
\"\"\"

STRICT RULES
1. Use ONLY facts stated in ARTICLE TEXT. No outside knowledge, no guesses, no background.
2. Copy every name, number, date, place and unit exactly as the article gives it
   (e.g. keep "१.२५ लाख" or "2 कोटी" as written; never convert or round).
3. Keep attribution when the article attributes a claim ("पोलिसांच्या माहितीनुसार", "अहवालानुसार").
4. Neutral tone. No exaggeration, no adjectives the article does not support.
5. If the article is too thin, an opinion piece, paywalled, or unclear, return {{"insufficient": true}}.

OUTPUT (Marathi, JSON only):
 "headline_card": 6-8 words, punchy but accurate
 "key_points_mr": array of 3 points, 6-10 words each, each a fact from the article
 "narration_mr": 45-55 words, natural spoken news style. {"State clearly what is NEW in this update." if pick.get("is_update") else ""}
 "yt_title": Marathi title under 70 chars (no hashtags)
 "topic_key": 4-7 word English topic label
 "key_facts": one short English sentence with the main facts
 "image_theme_en": English phrase, max 12 words, for a GENERIC flat illustration that fits the
   story's sector (for example "wheat field and tractor at sunrise" or "stock market chart
   with rupee coins"). It must contain no people, no real persons, no logos, no flags, and
   must NOT depict the specific event or place in the article.
"""
    return gemini_json(prompt)


def verify_script(article_text, plan):
    script = {
        "headline_card": plan["headline_card"],
        "key_points_mr": plan["key_points_mr"],
        "narration_mr": plan["narration_mr"],
    }
    prompt = f"""
You are a strict news fact-checker. Compare the SCRIPT with the ARTICLE.

ARTICLE:
\"\"\"
{article_text}
\"\"\"

SCRIPT:
{json.dumps(script, ensure_ascii=False)}

Check every claim: names, numbers, dates, places, who did what, causes, quotes, attribution.
Flag anything not directly supported, any exaggeration, and any headline that says more
than the article does. Be strict: when in doubt, flag it.
Return ONLY JSON: {{"all_supported": true|false, "issues": ["short description", ...]}}
"""
    data = gemini_json(prompt, model=VERIFY_MODEL)
    return bool(data.get("all_supported")) and not data.get("issues"), data.get("issues", [])


_DEV_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def _numbers(text):
    t = (text or "").translate(_DEV_DIGITS)
    t = re.sub(r"(?<=\d),(?=\d)", "", t)
    return set(re.findall(r"\d+(?:\.\d+)?", t))


def unsupported_numbers(article_text, plan):
    art = _numbers(article_text)
    script = " ".join([plan["headline_card"], *plan["key_points_mr"], plan["narration_mr"]])
    return sorted(
        n for n in _numbers(script)
        if (len(n.replace(".", "")) >= 2 or "." in n) and n not in art
    )


def valid_plan(p):
    for k in ("headline_card", "key_points_mr", "narration_mr", "yt_title"):
        if not p.get(k):
            return False
    if not isinstance(p["key_points_mr"], list) or len(p["key_points_mr"]) < 2:
        return False
    if not 30 <= len(p["narration_mr"].split()) <= 80:
        return False
    chars = [c for c in p["narration_mr"] if not c.isspace()]
    dev = sum("\u0900" <= c <= "\u097f" for c in chars)
    return bool(chars) and dev / len(chars) >= 0.6


# ------------------------------------------------------------------- images
def is_flat(img):
    st = ImageStat.Stat(img.convert("RGB"))
    return sum(st.stddev) / 3.0 < 8.0


def _ahash(img):
    """Tiny perceptual hash, used to skip the same photo served at two sizes."""
    px = list(img.convert("L").resize((8, 8)).getdata())
    avg = sum(px) / 64.0
    return sum(1 << i for i, v in enumerate(px) if v > avg)


def _same_image(h1, h2):
    return bin(h1 ^ h2).count("1") <= 6


def try_download_image(url, out_path, referer=None, timeout=25):
    """Download + validate one photo. Raises with the reason if it is unusable."""
    if not is_plausible_news_image(url):
        raise ValueError("url looks like a logo/icon/ad")
    base_headers = {
        "User-Agent": HEADERS["User-Agent"],
        "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
    }
    variants = [{**base_headers, "Referer": referer}, base_headers] if referer else [base_headers]
    r, last = None, None
    for hdrs in variants:  # some hosts need the Referer, some reject it
        try:
            r = requests.get(url, headers=hdrs, timeout=timeout)
            r.raise_for_status()
            break
        except requests.RequestException as e:
            last, r = e, None
    if r is None:
        raise last
    if "text/html" in (r.headers.get("Content-Type") or "").lower():
        raise ValueError("HTML instead of image")
    if len(r.content) < 8_000:
        raise ValueError(f"file too small ({len(r.content)}B)")
    img = Image.open(io.BytesIO(r.content))
    img.load()
    img = img.convert("RGB")
    w, h = img.size
    if w < 400 or h < 250:
        raise ValueError(f"too small ({w}x{h})")
    if max(w / h, h / w) > 3.5:
        raise ValueError(f"extreme aspect ({w}x{h})")
    if is_flat(img):
        raise ValueError("blank/flat image")
    img.save(out_path, format="JPEG", quality=95)
    return True


def gather_real_photos(cand, art, max_photos=3, max_tries=10):
    """Up to 3 distinct, validated photos from this article (lead image first)."""
    urls = []
    extra = (art or {}).get("images") or []
    for u in [(art or {}).get("image"), cand.get("image_url"), *extra]:
        if u and u not in urls:
            urls.append(u)
    referer = (art or {}).get("url") or cand.get("link")
    saved, hashes = [], []
    for u in urls[:max_tries]:
        path = f"photo_{len(saved) + 1}.jpg"
        try:
            try_download_image(u, path, referer)
            h = _ahash(Image.open(path))
            if any(_same_image(h, o) for o in hashes):
                log(f"Duplicate photo skipped: {u}")
                continue
            hashes.append(h)
            saved.append(path)
            log(f"Using article photo {len(saved)}: {u}")
            if len(saved) >= max_photos:
                break
        except Exception as e:
            log(f"Photo rejected ({u}): {e}")
    return saved


def make_illustrations(theme, n=3):
    """Generic flat illustrations for the story's sector. Never depicts the real event.
    Landscape 16:9, like a normal article photo, so the renderer lays it out the same way."""
    theme = (theme or "").strip() or "modern news studio with abstract glowing shapes"
    prompt = (
        f"{theme}, flat vector illustration, bold clean colors, soft gradient background, "
        "wide composition, no text, no letters, no people, no faces, no logos, no flags"
    )
    encoded = urllib.parse.quote(prompt, safe="")
    paths = []
    for i in range(n):
        path = f"illus_{i + 1}.jpg"
        for attempt in range(4):
            seed = random.randint(1, 2_000_000_000)
            url = (
                f"https://image.pollinations.ai/prompt/{encoded}"
                f"?width=1280&height=720&model=flux&seed={seed}&nologo=true"
            )
            try:
                r = requests.get(url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=120)
                ctype = r.headers.get("Content-Type", "")
                if r.status_code == 200 and ctype.startswith("image/") and len(r.content) > 50 * 1024:
                    img = Image.open(io.BytesIO(r.content))
                    img.load()
                    img = img.convert("RGB")
                    if not is_flat(img):
                        img.save(path, format="JPEG", quality=95)
                        paths.append(path)
                        log(f"Illustration {i + 1} ready (seed {seed})")
                        break
                log(f"Illustration attempt {attempt + 1}: HTTP {r.status_code} {ctype} {len(r.content)}B")
            except Exception as e:
                log(f"Illustration attempt {attempt + 1} failed: {e}")
            time.sleep(3 * (attempt + 1))
    return paths


def prepare_scene_images(cand, art, plan):
    """Returns (image_paths, source). Order: real article photos -> generic illustrations
    -> text-first graphics. Never AI art of the real event."""
    sector = (plan.get("sector_mr") or "बातमी").strip()

    photos = gather_real_photos(cand, art)
    if photos:
        REPORT["image_source"] = "article"
        if len(photos) >= 3:
            return photos[:3], "article"
        if len(photos) == 2:
            return [photos[0], photos[1], photos[0]], "article"
        base = photos[0]
        im = Image.open(base)
        w, h = im.size
        crop = im.crop((int(w * 0.19), int(h * 0.08), int(w * 0.81), int(h * 0.70)))
        if crop.width >= 400:
            crop.save("photo_crop.jpg", quality=95)
            return [base, "photo_crop.jpg", base], "article"
        return [base, base, base], "article"

    if ALLOW_AI_FALLBACK:
        log("No usable article photo; generating generic illustrations.")
        ills = make_illustrations(plan.get("image_theme_en"))
        if ills:
            while len(ills) < 3:
                ills.append(ills[len(ills) % len(ills)])
            REPORT["image_source"] = "illustration"
            return ills[:3], "illustration"

    log("No usable image at all; using text-first graphics.")
    REPORT["image_source"] = "text"
    paths = []
    for i in range(3):
        p = f"textbg_{i + 1}.jpg"
        make_text_background(sector, p, variant=i)
        paths.append(p)
    return paths, "text"


# -------------------------------------------------------------------- voice
def normalize_for_tts(text):
    t = text
    t = re.sub(r"₹\s*([\d,\.]+)((?:\s*(?:लाख|कोटी|हजार|अब्ज))*)", lambda m: f"{m.group(1)}{m.group(2)} रुपये ", t)
    t = re.sub(r"([\d\.]+)\s*%", r"\1 टक्के", t)
    t = re.sub(r"(?<=\d),(?=\d)", "", t)
    t = t.replace("&", " आणि ")
    t = re.sub(r"#\w+", "", t)
    t = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", t)
    return re.sub(r"\s+", " ", t).strip()


async def _edge_tts(text, out_mp3):
    await edge_tts.Communicate(text, voice="mr-IN-ManoharNeural", rate="+5%").save(out_mp3)


def generate_voiceover(text_mr, out_mp3):
    text = normalize_for_tts(text_mr)
    for attempt in range(3):
        try:
            asyncio.run(_edge_tts(text, out_mp3))
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 500:
                return
        except Exception as e:
            log(f"Edge TTS attempt {attempt + 1} failed ({e})")
            time.sleep(3)
    log("Falling back to gTTS")
    gTTS(text=text, lang="mr", slow=False).save(out_mp3)


# ---------------------------------------------------------------------- QA
def qa_video(path):
    """Raise if the render looks broken, so nothing bad gets uploaded."""
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_streams", "-show_format", path]))
    vs = [s for s in info["streams"] if s["codec_type"] == "video"]
    au = [s for s in info["streams"] if s["codec_type"] == "audio"]
    if not vs or not au:
        raise RuntimeError("QA: missing video or audio stream")
    if (vs[0]["width"], vs[0]["height"]) != (1080, 1920):
        raise RuntimeError(f"QA: wrong size {vs[0]['width']}x{vs[0]['height']}")
    dur = float(info["format"]["duration"])
    if not 10 <= dur <= 59:
        raise RuntimeError(f"QA: duration {dur:.1f}s outside 10-59s")
    if os.path.getsize(path) < 150_000:
        raise RuntimeError("QA: file suspiciously small")
    for frac in (0.25, 0.7):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur * frac:.2f}",
                        "-i", path, "-frames:v", "1", "qa_frame.png"], check=True)
        if is_flat(Image.open("qa_frame.png")):
            raise RuntimeError("QA: blank frame detected")
    vd = subprocess.run(["ffmpeg", "-i", path, "-af", "volumedetect", "-f", "null", "-"],
                        capture_output=True, text=True).stderr
    m = re.search(r"mean_volume:\s*(-?[\d\.]+) dB", vd)
    if not m or float(m.group(1)) < -45:
        raise RuntimeError("QA: audio is silent")
    log(f"QA passed: {dur:.1f}s, mean volume {m.group(1)} dB")


# ------------------------------------------------------------------ upload
def upload_to_youtube(video_path, title, description):
    creds = Credentials(
        token=None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": title[:98],
            "description": description[:4900],
            "tags": ["Maharashtra", "MarathiNews", "Shorts", "Fatafat360", "BreakingNews"],
            "categoryId": "25",
        },
        "status": {
            "privacyStatus": PRIVACY if PRIVACY in ("private", "unlisted", "public") else "private",
            "selfDeclaredMadeForKids": False,
        },
        "paidProductPlacementDetails": {"hasPaidProductPlacement": False},
    }
    media = MediaFileUpload(video_path, chunksize=-1, resumable=True, mimetype="video/mp4")
    resp = youtube.videos().insert(
        part="snippet,status,paidProductPlacementDetails", body=body, media_body=media
    ).execute()
    log(f"Uploaded Short ID: {resp['id']} ({PRIVACY})", video_id=resp["id"])
    return resp["id"]


# -------------------------------------------------------------------- main
def pick_verified_story(candidates, history, ranked):
    """Walk the ranked picks until one passes every check. Returns (cand, art, plan, rejects)."""
    by_id = {c["id"]: c for c in candidates}
    rejects = []

    def reject(cand, why, permanent=True):
        log(f"REJECTED '{cand['title'][:60]}': {why}")
        if permanent:  # fetch problems are transient: let the story be tried again later
            rejects.append({"id": cand["id"], "title": cand["title"], "rejected": why})

    for pick in ranked:
        cand = by_id.get(pick["id"])
        if not cand:
            continue
        if pick.get("sensitive") and not ALLOW_SENSITIVE:
            reject(cand, "sensitive topic (ALLOW_SENSITIVE=false)", permanent=False)
            continue
        art = fetch_article(cand["link"])
        if not art or len(art["text"]) < MIN_ARTICLE_CHARS:
            got = len(art["text"]) if art else 0
            reject(cand, f"article text unavailable or too short ({got} chars)", permanent=False)
            continue
        cand["link"] = art.get("url") or cand["link"]
        plan = write_script(cand, art["text"], pick)
        if plan.get("insufficient") or not valid_plan(plan):
            reject(cand, "script insufficient or invalid")
            continue
        bad_nums = unsupported_numbers(art["text"], plan)
        if bad_nums:
            reject(cand, f"numbers not in article: {bad_nums}")
            continue
        ok, issues = verify_script(art["text"], plan)
        if not ok:
            reject(cand, f"fact-check failed: {issues}")
            continue
        plan["selected_id"] = cand["id"]
        plan["source_name"] = cand["source"]
        plan["sector_mr"] = (pick.get("sector_mr") or plan.get("sector_mr") or "बातमी").strip()
        plan["is_update"] = bool(pick.get("is_update"))
        log(f"VERIFIED: {cand['title'][:70]}")
        return cand, art, plan, rejects
    return None, None, None, rejects


def main():
    dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
    history, seen_ids = load_history()
    candidates = fetch_fresh_candidates(seen_ids, history)
    if not candidates:
        log("No new stories found.")
        return

    ranked = select_stories(candidates, history)
    if not ranked:
        log("Editor found nothing worth publishing.")
        return

    cand, art, plan, rejects = pick_verified_story(candidates, history, ranked)
    if rejects and not dry_run:
        history.extend(rejects)
        save_history(history)
    if not cand:
        log("No story passed verification; nothing published.")
        return

    raw_paths, image_source = prepare_scene_images(cand, art, plan)
    log(f"Scene images: {raw_paths} (source: {image_source})")
    generate_voiceover(plan["narration_mr"], "voice.mp3")
    render_news_video(plan, raw_paths, "voice.mp3", "final_short.mp4")
    qa_video("final_short.mp4")

    note = "चित्र: प्रतिकात्मक (AI-निर्मित)\n\n" if image_source == "illustration" else ""
    desc = (
        f"{plan['narration_mr']}\n\n"
        f"{note}"
        f"स्रोत: {cand['source']} — {cand['link']}\n\n"
        "#Maharashtra #MarathiNews #Shorts #Fatafat360"
    )
    REPORT["plan"] = plan
    REPORT["source"] = {"title": cand["title"], "link": cand["link"]}

    if dry_run:
        log("DRY_RUN: rendered final_short.mp4, not uploading.")
        return

    upload_to_youtube("final_short.mp4", plan["yt_title"], desc)
    history.append({
        "id": cand["id"],
        "topic": plan.get("topic_key", ""),
        "facts": plan.get("key_facts", ""),
        "title": cand["title"],
        "link": cand["link"],
        "uploaded": datetime.now(timezone.utc).isoformat(),
    })
    save_history(history)


if __name__ == "__main__":
    try:
        main()
    finally:
        with open(REPORT_FILE, "w", encoding="utf-8") as f:
            json.dump(REPORT, f, ensure_ascii=False, indent=2, default=str)
