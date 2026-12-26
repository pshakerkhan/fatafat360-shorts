"""
card_pipeline.py - Fatafat 360 static news-card Shorts.

One verified fact per card: 9-second silent card + low siren bed, 12 rotating designs.
Reuses the proven pieces of pipeline.py (article fetch, fact-check, number check,
YouTube upload). Writes only state/card_posts.json, so it never conflicts with the
voiced pipeline's state file; it reads both for de-duplication.

Env knobs (all optional):
  DRY_RUN=true             render only; no upload, no state change
  UPLOAD_PRIVACY=private   private | unlisted | public   (read by pipeline.py)
  CARD_SECONDS=9           video length, 8-10 recommended
  CARD_FEEDS=card_feeds.txt
  PHOTO_POLICY=article     article = Commons (licensed) -> article photos -> illustration
                           safe    = Commons (licensed) -> illustration (no publisher photos)
  PHOTO_CHECK_STRICT=true  reject a photo if the Gemini photo check itself fails
  ALLOW_SENSITIVE=false    sensitive stories only if a second outlet reports them
  ALLOW_AI_FALLBACK=true   generic AI illustration when no real photo is usable
"""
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

import feedparser
import requests
from google import genai
from google.genai import types
from PIL import Image

import card_render as cr
import pipeline as base

CARD_STATE_FILE = "state/card_posts.json"
CARD_FEEDS_FILE = os.environ.get("CARD_FEEDS", "card_feeds.txt")
CARD_SECONDS = float(os.environ.get("CARD_SECONDS", "9"))
PHOTO_POLICY = os.environ.get("PHOTO_POLICY", "article").lower()
PHOTO_CHECK_STRICT = os.environ.get("PHOTO_CHECK_STRICT", "true").lower() == "true"
ALLOW_SENSITIVE = os.environ.get("ALLOW_SENSITIVE", "false").lower() == "true"
OUT_PNG, OUT_MP4 = "card.png", "final_card.mp4"
CATEGORIES = list(cr.CATEGORY_DESIGNS)
BOT_UA = "Fatafat360NewsCards/1.0 (YouTube news channel; contact via channel page)"

CLICKBAIT_RE = re.compile(r"(\?\s*$|\bviral\b|व्हायरल)", re.I)
FORBID_RE = re.compile(r"(script|स्क्रिप्ट|json|headline|bullet|insufficient|lorem|\bTODO\b|^\s*\d+\s*[.)])", re.I)
OK_LICENSE = re.compile(r"^(CC BY \d|CC BY$|CC0|Public domain|PD)", re.I)


# ------------------------------------------------------------------- history
def load_card_history():
    if not os.path.exists(CARD_STATE_FILE):
        return []
    try:
        with open(CARD_STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError):
        return []
    return [r for r in raw if isinstance(r, dict) and r.get("id")]


def save_card_history(records):
    os.makedirs(os.path.dirname(CARD_STATE_FILE), exist_ok=True)
    with open(CARD_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(records[-800:], f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------- feeds
def read_feeds():
    path = CARD_FEEDS_FILE if os.path.exists(CARD_FEEDS_FILE) else base.FEEDS_FILE
    feeds = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = re.split(r"\s+#", line.strip())[0].strip()  # drop inline comments
            if line and not line.startswith("#"):
                feeds.append(line)
    return feeds


def clean_title(title, src):
    """Google News appends ' - Publisher' to every title; strip it so dedupe works."""
    t = (title or "").strip()
    if src:
        for sep in (" - ", " – ", " — ", " | "):
            if t.endswith(sep + src):
                return t[: -len(sep + src)].strip()
    return t


def fetch_candidates(seen_ids, history):
    recent_titles = [r.get("title", "") for r in history[-150:] if r.get("title")]
    now = time.time()
    cands = []
    for url in read_feeds():
        try:
            parsed = feedparser.parse(url, agent=base.HEADERS["User-Agent"])
        except Exception as e:
            base.log(f"Feed error ({url[:70]}): {e}")
            continue
        feed_title = (parsed.feed.get("title") if parsed.feed else "") or urllib.parse.urlparse(url).netloc
        kept = 0
        for entry in parsed.entries[:10]:
            raw_title = (entry.get("title") or "").strip()
            link = entry.get("link") or ""
            src = ((entry.get("source") or {}).get("title") or feed_title).strip()
            title = clean_title(raw_title, src)
            if not title or not link or CLICKBAIT_RE.search(title):
                continue
            story_id = hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
            if story_id in seen_ids:
                continue
            ts = entry.get("published_parsed") or entry.get("updated_parsed")
            age_h = None
            if ts:
                age_h = (now - calendar.timegm(ts)) / 3600.0
                if age_h > base.MAX_AGE_HOURS:
                    continue
            if any(base.is_similar(title, t) for t in recent_titles):
                continue
            if any(base.is_similar(title, c["title"]) and c["source"] == src for c in cands):
                continue
            summary = re.sub(r"<[^>]+>", " ", entry.get("summary") or "")
            summary = re.sub(r"\s+", " ", summary).strip()[:300]
            cands.append({
                "id": story_id, "title": title, "summary": summary, "link": link, "source": src,
                "age_hours": round(age_h, 1) if age_h is not None else None,
                "image_url": base.extract_entry_image(entry),
            })
            kept += 1
        base.log(f"Feed {url[:75]}: {len(parsed.entries)} entries, {kept} new")
    cands.sort(key=lambda c: (c["age_hours"] is None, c["age_hours"] or 0))
    return cands[:40]


def corroborated(cand, candidates):
    """Sensitive stories need a second, different outlet reporting the same thing."""
    return any(
        c["source"] != cand["source"] and base.is_similar(cand["title"], c["title"], threshold=0.3)
        for c in candidates
    )


# -------------------------------------------------------------------- editor
def select_card_stories(candidates, history):
    recent = [{"topic": r.get("topic") or r.get("title", "")} for r in history[-30:]
              if (r.get("topic") or r.get("title")) and not r.get("rejected")]
    recent_cats = [r.get("category") for r in history[-12:] if r.get("category")]
    view = [{k: c[k] for k in ("id", "title", "summary", "source", "age_hours")} for c in candidates]
    prompt = f"""
You are the news editor of 'Fatafat 360', a Marathi news-card channel: one verified fact per card,
for ordinary people in Maharashtra and India.

Already covered (do NOT repeat unless there is a concrete NEW development):
{json.dumps(recent, ensure_ascii=False)}
Recent categories (do not choose the same category more than twice in a row): {json.dumps(recent_cats, ensure_ascii=False)}

Candidates:
{json.dumps(view, ensure_ascii=False)}

Choose up to 6 stories, best first. Aim for a balanced mix: Maharashtra/state news and national
news, across sectors. Prefer concrete, useful, verifiable facts: government decisions and schemes,
prices, results, deadlines, jobs and exams, weather alerts, safety notices, business, sports
results, technology and health announcements.
Reject: opinion, speculation, rumours, "viral claims", clickbait, celebrity gossip, graphic crime
details, anything that is only a question or a prediction.
For each choice give:
 "id",
 "category_mr": EXACTLY one of {json.dumps(CATEGORIES, ensure_ascii=False)},
 "is_update": true only if it adds NEW facts to an already-covered topic,
 "sensitive": true for crime/accusations, deaths/casualties, communal or religious tension,
   political allegations, unverified health claims.
If nothing is worth publishing return an empty list.
Return ONLY JSON: {{"ranked": [ ... ]}}
"""
    data = base.gemini_json(prompt)
    out = []
    for p in data.get("ranked", []):
        if isinstance(p, dict) and p.get("id"):
            if p.get("category_mr") not in CATEGORIES:
                p["category_mr"] = "देश"
            out.append(p)
    return out[: base.MAX_TRIES]


def write_card(cand, article_text, pick):
    prompt = f"""
You write the text for one news card of 'Fatafat 360', a factual Marathi news-card channel.

SOURCE: {cand['source']}
ARTICLE TITLE: {cand['title']}
ARTICLE TEXT (may be Marathi or English):
\"\"\"
{article_text}
\"\"\"

STRICT RULES
1. Use ONLY facts stated in ARTICLE TEXT. No outside knowledge, guesses or background.
2. Keep every name, number, date, place and unit exactly as the article gives it
   (never convert or round). If the article is English, translate faithfully into Marathi.
3. Keep attribution when the article attributes a claim ("पोलिसांच्या माहितीनुसार", "अहवालानुसार").
4. Neutral tone. No exaggeration, no question headlines, no speculation.
5. If the article is too thin, an opinion piece, paywalled or unclear, return {{"insufficient": true}}.
6. Output only the requested fields. Never write labels, numbering, "script", or notes.

OUTPUT (JSON). All text fields are Marathi in Devanagari script:
 "headline_card": 5-8 words, accurate and punchy
 "key_points_mr": array of EXACTLY 3 facts from the article, 4-7 words each
 "kaay_arth": 8-14 words saying what this means for ordinary readers (who is affected, what changes,
   from when), using ONLY what the article states. If it states no consequence, give the most useful
   date or next step from the article. Never speculate.
 "summary_mr": 30-45 words, plain summary for the video description
 "yt_title": Marathi title under 70 characters, no hashtags, no question mark
 "topic_key": 4-7 word English topic label
 "key_facts": one short English sentence with the main facts
 "subject_en": the single main person, organisation or place of the story in English
   (for example "Devendra Fadnavis" or "Reserve Bank of India"), or "" if there is none
 "image_theme_en": English phrase, max 12 words, for a GENERIC flat illustration that fits the sector
   (for example "wheat field and tractor at sunrise"). No people, no real persons, no logos, no flags,
   and it must NOT depict the specific event or place in the article.
"""
    plan = base.gemini_json(prompt)
    plan["category_mr"] = pick["category_mr"]
    return plan


def _deva_ratio(s):
    letters = [c for c in s if c.isalpha()]
    return sum("\u0900" <= c <= "\u097f" for c in letters) / len(letters) if letters else 0.0


def valid_card_plan(p):
    try:
        head, pts, meaning = p["headline_card"], p["key_points_mr"], p["kaay_arth"]
        summary, title = p["summary_mr"], p["yt_title"]
    except KeyError:
        return False, "missing field"
    if not isinstance(pts, list) or len(pts) != 3:
        return False, "need exactly 3 key points"
    texts = [head, meaning, summary, title, *pts]
    if not all(isinstance(t, str) and t.strip() for t in texts):
        return False, "empty text"
    if not 3 <= len(head.split()) <= 11:
        return False, "headline length"
    if any(not 2 <= len(t.split()) <= 10 for t in pts):
        return False, "key point length"
    if not 5 <= len(meaning.split()) <= 24:
        return False, "meaning length"
    if not 20 <= len(summary.split()) <= 80 or len(title) > 90:
        return False, "summary/title length"
    if any(FORBID_RE.search(t) for t in texts):
        return False, "leaked prompt/label text"
    if any(_deva_ratio(t) < 0.8 for t in texts):
        return False, "not Marathi (Devanagari) enough"
    return True, ""


def check_view(plan):
    """Shape the card plan the way pipeline.py's checkers expect."""
    return {
        "headline_card": plan["headline_card"],
        "key_points_mr": list(plan["key_points_mr"]) + [plan["kaay_arth"]],
        "narration_mr": plan["summary_mr"],
    }


# ------------------------------------------------------------------- photos
_vclient = None


def vision_json(prompt, image_path):
    global _vclient
    if _vclient is None:
        _vclient = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    with open(image_path, "rb") as f:
        data = f.read()
    last = None
    for attempt in range(3):
        try:
            resp = _vclient.models.generate_content(
                model=base.MODEL,
                contents=[types.Part.from_bytes(data=data, mime_type="image/jpeg"), prompt],
                config={"response_mime_type": "application/json", "temperature": 0},
            )
            txt = re.sub(r"^```(?:json)?|```$", "", (resp.text or "").strip(), flags=re.M).strip()
            return json.loads(txt)
        except Exception as e:
            last = e
            time.sleep(4 * (attempt + 1))
    raise last


def photo_ok(path, title, subject):
    """Gemini checks that the picture fits the story and is not a screenshot/thumbnail/watermarked.
    It is told NOT to identify people by face; it judges scene and setting only."""
    prompt = f"""
You are the photo editor of a news channel. Do NOT identify any real person from their face.
STORY HEADLINE: {title}
MAIN SUBJECT: {subject or "n/a"}
Look at the picture and return ONLY JSON:
{{"relevant": true|false, "bad_overlay": true|false, "reason": "<short>"}}
relevant=true only if the scene, objects and setting plausibly fit this story (a cricket ground for a
cricket story, a farm for an agriculture story, a government building or press event for a policy
story). A generic but fitting picture is fine; a picture of an unrelated event, product, place or topic
is NOT relevant.
bad_overlay=true if it shows another channel's logo or watermark, a video-player screen or duration
badge, a large text banner, a collage, or looks like a screenshot or thumbnail.
"""
    try:
        v = vision_json(prompt, path)
    except Exception as e:
        base.log(f"Photo check failed ({e}); strict={PHOTO_CHECK_STRICT}")
        return (not PHOTO_CHECK_STRICT), "check failed"
    ok = bool(v.get("relevant")) and not v.get("bad_overlay")
    return ok, str(v.get("reason", ""))


def commons_photo(subject, out_path):
    """Licensed photo (CC BY / CC0 / public domain) from Wikimedia Commons for a named subject."""
    if not subject:
        return None
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query", "format": "json", "generator": "search",
                "gsrsearch": f"{subject} filetype:bitmap", "gsrnamespace": 6, "gsrlimit": 10,
                "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 1280,
            },
            headers={"User-Agent": BOT_UA}, timeout=25,
        )
        pages = (r.json().get("query") or {}).get("pages") or {}
    except Exception as e:
        base.log(f"Commons lookup failed: {e}")
        return None
    toks = [t for t in re.findall(r"\w+", subject.lower()) if len(t) > 2]
    for pg in sorted(pages.values(), key=lambda p: p.get("index", 99)):
        info = (pg.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        lic = (meta.get("LicenseShortName") or {}).get("value", "")
        if info.get("mime") not in ("image/jpeg", "image/png") or not OK_LICENSE.match(lic):
            continue
        if str((meta.get("NonFree") or {}).get("value", "")).lower() == "true":
            continue
        if (info.get("width") or 0) < 700:
            continue
        text = (pg.get("title", "") + " " + (meta.get("ImageDescription") or {}).get("value", "")).lower()
        if toks and sum(t in text for t in toks) < max(1, round(len(toks) * 0.6)):
            continue
        try:
            img_r = requests.get(info.get("thumburl") or info["url"], headers={"User-Agent": BOT_UA}, timeout=40)
            img_r.raise_for_status()
            img = Image.open(io.BytesIO(img_r.content))
            img.load()
            img = img.convert("RGB")
            if img.width < 600 or base.is_flat(img):
                continue
            img.save(out_path, format="JPEG", quality=95)
        except Exception as e:
            base.log(f"Commons download failed: {e}")
            continue
        artist = re.sub(r"<[^>]+>", "", (meta.get("Artist") or {}).get("value", "")).strip()
        base.log(f"Commons photo: {pg.get('title')} ({lic})")
        return {"credit": f"फोटो: {artist or 'अज्ञात'} / Wikimedia Commons ({lic})",
                "short": "फोटो: Wikimedia Commons"}
    return None


def pick_photos(cand, art, plan):
    """Returns (paths, short_note, long_credit_lines, kind)."""
    title, subject = cand["title"], (plan.get("subject_en") or "").strip()
    photos, credits, kind = [], [], "graphic"
    note = ""

    c = commons_photo(subject, "photo_c1.jpg")
    if c:
        ok, why = photo_ok("photo_c1.jpg", title, subject)
        if ok:
            photos.append("photo_c1.jpg")
            credits.append(c["credit"])
            note, kind = c["short"], "commons"
        else:
            base.log(f"Commons photo rejected: {why}")

    if PHOTO_POLICY != "safe":
        for p in base.gather_real_photos(cand, art, max_photos=3):
            if len(photos) >= 3:
                break
            ok, why = photo_ok(p, title, subject)
            if ok:
                photos.append(p)
                if kind == "graphic":
                    kind, note = "article", f"फोटो: {cand['source']}"
                    credits.append(f"फोटो: {cand['source']}")
            else:
                base.log(f"Article photo rejected ({p}): {why}")

    if not photos and base.ALLOW_AI_FALLBACK:
        ills = base.make_illustrations(plan.get("image_theme_en"), n=1)
        if ills:
            photos, kind, note = [ills[0]], "illustration", "प्रतिकात्मक चित्र (AI-निर्मित)"
            credits.append("चित्र: प्रतिकात्मक, AI-निर्मित")
    return photos, note, credits, kind


# ------------------------------------------------------------------ design/QA
def choose_design(category, history, story_id):
    recent = [r.get("design") for r in history[-8:] if r.get("design")]
    pool = cr.CATEGORY_DESIGNS.get(category) or list(cr.DESIGNS)
    opts = ([d for d in pool if d not in recent[-3:]]
            or [d for d in cr.DESIGNS if d not in recent[-4:]]
            or list(cr.DESIGNS))
    return random.Random(story_id).choice(opts)


def qa_card(path):
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path]))
    vs = [s for s in info["streams"] if s["codec_type"] == "video"]
    au = [s for s in info["streams"] if s["codec_type"] == "audio"]
    if not vs or not au:
        raise RuntimeError("QA: missing video or audio stream")
    if (vs[0]["width"], vs[0]["height"]) != (1080, 1920):
        raise RuntimeError("QA: wrong size")
    dur = float(info["format"]["duration"])
    if not 6 <= dur <= 12:
        raise RuntimeError(f"QA: duration {dur:.1f}s")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur / 2:.2f}", "-i", path,
                    "-frames:v", "1", "qa_card_frame.png"], check=True)
    if base.is_flat(Image.open("qa_card_frame.png")):
        raise RuntimeError("QA: blank frame detected")
    vd = subprocess.run(["ffmpeg", "-i", path, "-af", "volumedetect", "-vn", "-f", "null", "-"],
                        capture_output=True, text=True).stderr
    m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", vd)
    if not m or float(m.group(1)) < -45:
        raise RuntimeError("QA: audio silent")
    base.log(f"QA passed: {dur:.1f}s, mean volume {m.group(1)} dB")


# ---------------------------------------------------------------------- main
def process_pick(pick, by_id, candidates, history, rejects):
    cand = by_id.get(pick["id"])
    if not cand:
        return None

    def reject(why, permanent=True):
        base.log(f"REJECTED '{cand['title'][:60]}': {why}")
        if permanent:
            rejects.append({"id": cand["id"], "title": cand["title"], "rejected": why})

    if pick.get("sensitive"):
        if not ALLOW_SENSITIVE:
            reject("sensitive topic skipped (ALLOW_SENSITIVE=false)", False)
            return None
        if not corroborated(cand, candidates):
            reject("sensitive story not confirmed by a second outlet", False)
            return None

    art = base.fetch_article(cand["link"])
    if not art or len(art["text"]) < base.MIN_ARTICLE_CHARS:
        reject("article text unavailable or too short", False)
        return None
    cand["link"] = art.get("url") or cand["link"]

    plan = write_card(cand, art["text"], pick)
    if plan.get("insufficient"):
        reject("article insufficient for a card")
        return None
    ok, why = valid_card_plan(plan)
    if not ok:
        reject(f"card text invalid: {why}")
        return None
    view = check_view(plan)
    bad = base.unsupported_numbers(art["text"], view)
    if bad:
        reject(f"numbers not in article: {bad}")
        return None
    supported, issues = base.verify_script(art["text"], view)
    if not supported:
        reject(f"fact-check failed: {issues}")
        return None
    base.log(f"VERIFIED: {cand['title'][:70]}")

    photos, note, credits, kind = pick_photos(cand, art, plan)
    design = choose_design(plan["category_mr"], history, cand["id"])
    base.log(f"Design {design}, photos: {photos} ({kind})")
    try:
        cr.render_card(plan, photos, OUT_PNG, design, cand["source"], photo_note=note)
    except cr.CardTextOverflow as e:
        reject(f"card text overflow: {e}")
        return None
    cr.render_card_video(OUT_PNG, OUT_MP4, CARD_SECONDS)
    qa_card(OUT_MP4)
    base.REPORT["image_source"] = kind
    return {"cand": cand, "plan": plan, "design": design, "credits": credits, "kind": kind}


def main():
    cr.check_environment()
    dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
    cards = load_card_history()
    voiced, _ = base.load_history()
    history = voiced + cards
    seen = {r["id"] for r in history if r.get("id")}

    candidates = fetch_candidates(seen, history)
    if not candidates:
        base.log("No new stories found.")
        return
    # the same story from two outlets shares an id: show the editor one copy (the freshest),
    # but keep every copy in `candidates` so corroboration can see the second outlet
    unique = {}
    for c in candidates:
        unique.setdefault(c["id"], c)
    ranked = select_card_stories(list(unique.values()), history)
    if not ranked:
        base.log("Editor found nothing worth publishing.")
        return

    by_id = unique
    rejects, result = [], None
    try:
        for pick in ranked:
            result = process_pick(pick, by_id, candidates, history, rejects)
            if result:
                break
    finally:
        if rejects and not dry_run:
            cards.extend(rejects)
            save_card_history(cards)
    if not result:
        base.log("No story produced a valid card; nothing published.")
        return

    cand, plan = result["cand"], result["plan"]
    credit_lines = "\n".join(dict.fromkeys(result["credits"]))
    desc = (
        f"{plan['summary_mr']}\n\n"
        f"स्रोत: {cand['source']} — {cand['link']}\n"
        f"{credit_lines}\n"
        "सारांश AI च्या मदतीने तयार केला आहे; तथ्ये मूळ बातमीतून घेतली आहेत.\n\n"
        "#Maharashtra #MarathiNews #Shorts #Fatafat360"
    )
    base.REPORT["plan"] = plan
    base.REPORT["source"] = {"title": cand["title"], "link": cand["link"]}
    if dry_run:
        base.log(f"DRY_RUN: rendered {OUT_MP4} (design {result['design']}); not uploading.")
        return

    base.upload_to_youtube(OUT_MP4, plan["yt_title"], desc)
    cards.append({
        "id": cand["id"], "topic": plan.get("topic_key", ""), "facts": plan.get("key_facts", ""),
        "title": cand["title"], "link": cand["link"], "format": "card",
        "design": result["design"], "category": plan["category_mr"], "photo_kind": result["kind"],
        "uploaded": datetime.now(timezone.utc).isoformat(),
    })
    save_card_history(cards)


if __name__ == "__main__":
    try:
        main()
    finally:
        with open(base.REPORT_FILE, "w", encoding="utf-8") as f:
            json.dump(base.REPORT, f, ensure_ascii=False, indent=2, default=str)
