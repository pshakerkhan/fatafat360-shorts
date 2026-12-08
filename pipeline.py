import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import time
import urllib.parse
import edge_tts
import feedparser
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from gtts import gTTS
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat
import requests

STATE_FILE = "state/posted_urls.json"
FEEDS_FILE = "feeds.txt"
FONT_FILE = "assets/NotoSansDevanagari-Bold.ttf"
LOGO_FILE = "assets/logo.png"

# Permanent Fatafat 360 Broadcast Color Theme
THEME = {
    "outer_crimson": (185, 28, 28),      # #B91C1C rich newsroom crimson
    "top_bar": (127, 29, 29, 235),       # Deep crimson top header bar
    "white_card": (255, 255, 255),       # #FFFFFF crisp headline/points card
    "bullet_box": (254, 242, 242),       # #FEF2F2 soft warm tint inside card
    "accent_red": (220, 38, 38),         # #DC2626 high-contrast red
    "accent_amber": (217, 119, 6),       # #D97706 update badge accent
    "ink_dark": (17, 24, 39),            # #111827 primary dark text
    "ink_body": (55, 65, 81),            # #374151 secondary bullet text
    "ink_light": (255, 255, 255),
}

BAD_IMAGE_TOKENS = (
    "logo",
    "avatar",
    "icon",
    "sprite",
    "placeholder",
    "default",
    "banner-ad",
    "doubleclick",
    "googlesyndication",
    "1x1",
    "pixel",
    "favicon",
    "app-store",
    "play-store",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/*,*/*;q=0.8",
}


def load_history():
  if not os.path.exists(STATE_FILE):
    return [], set()
  with open(STATE_FILE, "r", encoding="utf-8") as f:
    raw = json.load(f)

  records = []
  seen_ids = set()
  for item in raw:
    if isinstance(item, str):
      records.append({"id": item, "topic": "", "facts": ""})
      seen_ids.add(item)
    elif isinstance(item, dict) and item.get("id"):
      records.append({
          "id": item["id"],
          "topic": item.get("topic", ""),
          "facts": item.get("facts", ""),
          "title": item.get("title", ""),
      })
      seen_ids.add(item["id"])
  return records, seen_ids


def save_history(records):
  os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
  with open(STATE_FILE, "w", encoding="utf-8") as f:
    json.dump(records[-500:], f, ensure_ascii=False, indent=2)


def is_plausible_news_image(url):
  if not url or not url.startswith(("http://", "https://")):
    return False
  lower = url.lower()
  return not any(tok in lower for tok in BAD_IMAGE_TOKENS)


def extract_entry_image(entry):
  for attr in ("media_content", "media_thumbnail", "enclosures"):
    items = getattr(entry, attr, None) or []
    for item in items:
      url = item.get("url") if isinstance(item, dict) else getattr(item, "url", None)
      if is_plausible_news_image(url):
        return url

  summary = getattr(entry, "summary", "") or ""
  for match in re.finditer(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', summary, re.I):
    url = match.group(1)
    if is_plausible_news_image(url):
      return url
  return None


def fetch_article_images(article_url, fallback_rss_url=None):
  found_urls = []
  if fallback_rss_url and is_plausible_news_image(fallback_rss_url):
    found_urls.append(fallback_rss_url)

  if not article_url or "news.google.com" in article_url:
    return found_urls

  try:
    resp = requests.get(article_url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    html = resp.text

    meta_patterns = [
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image["\']',
    ]
    for pat in meta_patterns:
      for m in re.finditer(pat, html, re.I):
        full_u = urllib.parse.urljoin(article_url, m.group(1).strip())
        if is_plausible_news_image(full_u) and full_u not in found_urls:
          found_urls.insert(0, full_u)

    for m in re.finditer(r'<img[^>]+(?:src|data-src)=["\']([^"\']+)["\']', html, re.I):
      full_u = urllib.parse.urljoin(article_url, m.group(1).strip())
      if is_plausible_news_image(full_u) and full_u not in found_urls:
        found_urls.append(full_u)
      if len(found_urls) >= 6:
        break
  except Exception as e:
    print(f"Article page scrape failed for {article_url}: {e}")

  return found_urls


def fetch_fresh_candidates(seen_ids):
  with open(FEEDS_FILE, "r", encoding="utf-8") as f:
    feeds = [
        line.strip() for line in f if line.strip() and not line.startswith("#")
    ]

  candidates = []
  for url in feeds:
    try:
      parsed = feedparser.parse(url)
    except Exception as e:
      print(f"Feed parse error ({url}): {e}")
      continue

    for entry in parsed.entries[:5]:
      title = (getattr(entry, "title", "") or "").strip()
      if not title:
        continue
      story_id = hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
      if story_id in seen_ids:
        continue
      clean_summary = re.sub(
          r"<[^>]+>", " ", getattr(entry, "summary", "") or ""
      )
      clean_summary = re.sub(r"\s+", " ", clean_summary).strip()[:450]
      candidates.append({
          "id": story_id,
          "title": title,
          "summary": clean_summary,
          "link": getattr(entry, "link", ""),
          "image_url": extract_entry_image(entry),
      })
  return candidates[:15]


def generate_script_and_prompts(candidates, recent_records):
  client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
  recent_topics = [
      {
          "topic": r.get("topic") or r.get("title", ""),
          "facts": r.get("facts", ""),
      }
      for r in recent_records[-30:]
      if r.get("topic") or r.get("title") or r.get("facts")
  ]

  prompt = f"""
    You are the editor of 'Fatafat 360', a fast-paced, factual Marathi news Shorts channel covering ALL sectors (Maharashtra & regional news, business/economy, sports/cricket, entertainment/cinema, technology/auto, health, agriculture, jobs)—NOT just politics.

    Previously covered stories/topics (DO NOT repeat these unless there is a concrete NEW development):
    {json.dumps(recent_topics, ensure_ascii=False)}

    Candidate news items from this run:
    {json.dumps(candidates, ensure_ascii=False)}

    Rules for selecting and writing:
    1. Pick the SINGLE most impactful or engaging story across all sectors that is NOT already covered—OR if a candidate continues a previously covered topic, ONLY pick it if there is a clear new update (new decision, result, ruling, launch, price/score/figure update, or next phase). Rotate across sectors rather than defaulting only to politics. If nothing is new or a genuine update, set "skip_publish": true.
    2. If "skip_publish" is false:
       - "sector_mr": short Marathi sector label (e.g., "व्यापार", "क्रीडा", "मनोरंजन", "तंत्रज्ञान", "आरोग्य", "कृषी", "महाराष्ट्र").
       - "is_update": true if it continues an earlier topic with new facts, else false.
       - "topic_key": concise 4-7 word English topic label for deduplication.
       - "key_facts": 1 short sentence summarizing the specific facts/figures reported now.
       - "yt_title": catchy Marathi + English YouTube Shorts title under 85 chars including #Shorts #Maharashtra #Fatafat360
       - "headline_card": short 6-8 word punchy Marathi headline for the white card.
       - "key_points_mr": array of 3 crisp Marathi bullet points (each 6-10 words) summarizing the key facts inside the card.
       - "narration_mr": 45-55 word natural spoken Marathi script (approx 18-22 seconds) in factual news style. If "is_update" is true, explicitly state what is NEW in this update.
       - "scene1_prompt", "scene2_prompt", "scene3_prompt": concrete, literal visual descriptions tied directly to the story's sector and subject (landscape framing, bright natural lighting, no text, no watermarks, no real politicians' faces).

    Return ONLY valid JSON with keys:
    "skip_publish", "selected_id", "sector_mr", "is_update", "topic_key", "key_facts", "yt_title", "headline_card", "key_points_mr", "narration_mr", "scene1_prompt", "scene2_prompt", "scene3_prompt".
    """

  last_err = None
  for attempt in range(4):
    try:
      resp = client.models.generate_content(
          model="gemini-3.5-flash-lite",
          contents=prompt,
          config={"response_mime_type": "application/json"},
      )
      return json.loads(resp.text)
    except Exception as e:
      last_err = e
      wait_secs = 5 * (2**attempt)
      print(
          f"Gemini attempt {attempt + 1} failed ({e}). Retrying in {wait_secs}s..."
      )
      time.sleep(wait_secs)

  raise last_err


def is_image_blank_or_flat(img):
  stat = ImageStat.Stat(img.convert("RGB"))
  avg_stddev = sum(stat.stddev) / 3.0
  return avg_stddev < 8.0


def try_download_image(url, out_path, timeout=30):
  if not is_plausible_news_image(url):
    return False
  r = requests.get(
      url,
      headers={
          "User-Agent": HEADERS["User-Agent"],
          "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
      },
      timeout=timeout,
  )
  r.raise_for_status()
  content_type = (r.headers.get("Content-Type") or "").lower()
  if "text/html" in content_type:
    raise ValueError("URL returned HTML instead of an image")

  img = Image.open(io.BytesIO(r.content)).convert("RGB")
  w, h = img.size
  if w < 380 or h < 220:
    raise ValueError(f"Image resolution too small ({w}x{h})")
  ratio = max(w / max(h, 1), h / max(w, 1))
  if ratio > 3.5:
    raise ValueError(f"Image aspect ratio too extreme ({w}x{h})")
  if is_image_blank_or_flat(img):
    raise ValueError("Image appears blank or near-uniform color")

  img.save(out_path, format="JPEG", quality=93)
  return True


def build_fallback_logo_badge():
  """Creates a clean FATAFAT 360 logo badge if assets/logo.png is not yet uploaded."""
  badge = Image.new("RGBA", (240, 76), (255, 255, 255, 245))
  d = ImageDraw.Draw(badge)
  d.rounded_rectangle(
      [(0, 0), (239, 75)],
      radius=16,
      fill=(255, 255, 255, 250),
      outline=(220, 38, 38, 255),
      width=3,
  )
  d.polygon(
      [(14, 18), (38, 38), (14, 58), (23, 58), (47, 38), (23, 18)],
      fill=(220, 38, 38, 255),
  )
  d.polygon(
      [(31, 18), (55, 38), (31, 58), (40, 58), (64, 38), (40, 18)],
      fill=(217, 119, 6, 255),
  )
  try:
    f_main = ImageFont.truetype(FONT_FILE, 24)
  except Exception:
    f_main = ImageFont.load_default()
  d.text((74, 22), "FATAFAT 360", font=f_main, fill=(17, 24, 39, 255))
  return badge


def paste_channel_logo(canvas_rgba, logo_path=LOGO_FILE):
  try:
    if logo_path and os.path.exists(logo_path):
      logo = Image.open(logo_path).convert("RGBA")
      logo.thumbnail((230, 86), Image.Resampling.LANCZOS)
    else:
      logo = build_fallback_logo_badge()
    x = canvas_rgba.width - logo.width - 36
    y = 28
    canvas_rgba.paste(logo, (x, y), logo)
  except Exception as e:
    print(f"Could not apply logo overlay: {e}")
  return canvas_rgba


def wrap_text(draw, text, font, max_width):
  words = text.split()
  lines, current = [], ""
  for w in words:
    test = f"{current} {w}".strip()
    if draw.textlength(test, font=font) <= max_width:
      current = test
    else:
      if current:
        lines.append(current)
      current = w
  if current:
    lines.append(current)
  return lines


def build_emergency_fallback_raw(out_path, sector_text="मराठी बातमी", scene_idx=1):
  """Rich non-blank newsroom visual card when remote photos are unavailable."""
  img = Image.new("RGB", (1080, 960), (153, 27, 27))
  draw = ImageDraw.Draw(img)
  for y in range(0, 960, 48):
    draw.line([(0, y), (1080, y)], fill=(185, 28, 28), width=2)
  draw.rounded_rectangle(
      [(70, 150), (1010, 810)],
      radius=28,
      fill=(255, 255, 255),
      outline=(245, 158, 11),
      width=8,
  )
  draw.rounded_rectangle(
      [(115, 205), (430, 275)],
      radius=14,
      fill=(220, 38, 38),
  )
  try:
    f_tag = ImageFont.truetype(FONT_FILE, 34)
    f_main = ImageFont.truetype(FONT_FILE, 58)
    f_sub = ImageFont.truetype(FONT_FILE, 38)
  except Exception:
    f_tag = f_main = f_sub = ImageFont.load_default()

  draw.text((140, 220), f"FATAFAT 360 • {scene_idx}", font=f_tag, fill=(255, 255, 255))
  lines = wrap_text(draw, f"{sector_text} — विशेष वृत्त", f_main, 820)
  y = 340
  for line in lines[:3]:
    draw.text((120, y), line, font=f_main, fill=(17, 24, 39))
    y += 78
  draw.text((120, 660), "महाराष्ट्र व देश-विदेशातील महत्त्वाच्या घडामोडी", font=f_sub, fill=(185, 28, 28))
  img.save(out_path, format="JPEG", quality=93)


def build_split_card(
    source_img_path, out_path, headline_mr, bullet_points, tag_text, accent_rgb
):
  """
  Permanent Fatafat 360 1080x1920 Layout:
  - Top Header Bar (0..130): Sector/Update pill + Fatafat 360 logo in top-right
  - Framed News Photo (150..940): Crisp rounded photo frame over crimson ground
  - Overlapping White Editorial Card (910..1835): Bold headline + 3 bullet points
  """
  src = Image.open(source_img_path).convert("RGB")
  if is_image_blank_or_flat(src):
    build_emergency_fallback_raw(source_img_path, tag_text, 1)
    src = Image.open(source_img_path).convert("RGB")

  photo_box = ImageOps.fit(
      src,
      (988, 790),
      method=Image.Resampling.LANCZOS,
      centering=(0.5, 0.35),
  )

  canvas = Image.new("RGBA", (1080, 1920), (*THEME["outer_crimson"], 255))
  overlay = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
  draw_ov = ImageDraw.Draw(overlay)

  draw_ov.rectangle([(0, 0), (1080, 130)], fill=THEME["top_bar"])
  draw_ov.rounded_rectangle(
      [(40, 146), (1040, 944)], radius=24, fill=(255, 255, 255, 255)
  )
  draw_ov.rounded_rectangle(
      [(40, 912), (1040, 1835)], radius=28, fill=(*THEME["white_card"], 255)
  )
  draw_ov.rounded_rectangle(
      [(72, 1265), (1008, 1795)], radius=20, fill=(*THEME["bullet_box"], 255)
  )

  canvas = Image.alpha_composite(canvas, overlay)

  framed_rgb = Image.new("RGB", (988, 790), THEME["white_card"])
  framed_rgb.paste(photo_box, (0, 0))
  canvas.paste(framed_rgb.convert("RGBA"), (46, 152))

  canvas = paste_channel_logo(canvas)

  rgb_canvas = canvas.convert("RGB")
  draw = ImageDraw.Draw(rgb_canvas)

  badge_font = ImageFont.truetype(FONT_FILE, 32)
  head_font = ImageFont.truetype(FONT_FILE, 54)
  bullet_font = ImageFont.truetype(FONT_FILE, 39)

  pill_w = min(int(draw.textlength(tag_text, font=badge_font)) + 40, 740)
  draw.rounded_rectangle(
      [(36, 30), (36 + pill_w, 98)], radius=14, fill=accent_rgb
  )
  draw.text((56, 44), tag_text, font=badge_font, fill=THEME["ink_light"])

  y = 945
  head_lines = wrap_text(draw, headline_mr, head_font, 910)
  for line in head_lines[:3]:
    draw.text((76, y), line, font=head_font, fill=THEME["ink_dark"])
    y += 72

  y = max(y + 10, 1215)
  draw.rectangle([(76, y), (310, y + 8)], fill=accent_rgb)

  by = 1295
  points = [p.strip() for p in (bullet_points or []) if p and p.strip()][:3]
  for pt in points:
    if by > 1730:
      break
    draw.ellipse([(96, by + 14), (114, by + 32)], fill=accent_rgb)
    pt_lines = wrap_text(draw, pt, bullet_font, 845)
    for b_line in pt_lines[:2]:
      if by > 1755:
        break
      draw.text((132, by), b_line, font=bullet_font, fill=THEME["ink_body"])
      by += 52
    by += 18

  rgb_canvas.save(out_path, quality=95)


def prepare_scene_cards(plan, candidates):
  selected_id = plan.get("selected_id")
  selected_item = next((c for c in candidates if c["id"] == selected_id), None)
  sector = (plan.get("sector_mr") or "मराठी बातमी").strip()

  real_article_urls = []
  if selected_item:
    real_article_urls = fetch_article_images(
        selected_item.get("link"), selected_item.get("image_url")
    )
    print(f"Found {len(real_article_urls)} candidate image(s) for selected story.")

  secondary_rss_urls = [
      c["image_url"]
      for c in candidates
      if c.get("image_url") and c["image_url"] not in real_article_urls
  ]

  prompts = [
      plan.get("scene1_prompt", "Maharashtra news scene"),
      plan.get("scene2_prompt", "Maharashtra sector activity and impact"),
      plan.get("scene3_prompt", "Maharashtra citizens and daily life"),
  ]

  downloaded_real = []
  for img_u in real_article_urls:
    tmp_path = f"article_real_{len(downloaded_real) + 1}.jpg"
    try:
      if try_download_image(img_u, tmp_path, timeout=20):
        downloaded_real.append(tmp_path)
        print(f"Downloaded real article image: {img_u}")
        if len(downloaded_real) >= 3:
          break
    except Exception as e:
      print(f"Skipped article image ({img_u}): {e}")

  raw_paths = []
  for idx, p_text in enumerate(prompts, start=1):
    raw_file = f"raw_{idx}.jpg"
    loaded = False

    if idx - 1 < len(downloaded_real):
      Image.open(downloaded_real[idx - 1]).convert("RGB").save(
          raw_file, quality=93
      )
      loaded = True

    if not loaded:
      encoded = urllib.parse.quote(p_text)
      poll_url = f"https://image.pollinations.ai/prompt/{encoded}?width=1280&height=1024&nologo=true&enhance=true"
      for attempt in range(2):
        try:
          loaded = try_download_image(poll_url, raw_file, timeout=45)
          if loaded:
            break
        except Exception as e:
          print(f"Pollinations scene {idx} attempt {attempt + 1} failed: {e}")
          time.sleep(3)

    if not loaded and secondary_rss_urls:
      for s_url in secondary_rss_urls:
        try:
          loaded = try_download_image(s_url, raw_file, timeout=20)
          if loaded:
            break
        except Exception:
          pass

    if not loaded and raw_paths:
      Image.open(raw_paths[-1]).convert("RGB").save(raw_file, quality=93)
      loaded = True

    if not loaded:
      build_emergency_fallback_raw(raw_file, sector, idx)
      print(f"Using emergency newsroom graphic for scene {idx}.")
      loaded = True

    if loaded:
      raw_paths.append(raw_file)

  is_update = bool(plan.get("is_update"))
  suffix = "अपडेट" if is_update else "रिपोर्ट"
  tags = [
      f"{sector} {suffix}",
      f"{sector} ठळक मुद्दे",
      f"{sector} माहिती",
  ]
  accents = [
      THEME["accent_amber"] if is_update else THEME["accent_red"],
      THEME["accent_red"],
      THEME["accent_amber"],
  ]

  card_paths = []
  for idx, r_path in enumerate(raw_paths):
    c_path = f"card_{idx + 1}.jpg"
    build_split_card(
        r_path,
        c_path,
        plan["headline_card"],
        plan.get("key_points_mr", []),
        tags[idx % len(tags)],
        accents[idx % len(accents)],
    )
    card_paths.append(c_path)

  return card_paths


async def _edge_tts_male(text_mr, out_mp3):
  communicate = edge_tts.Communicate(
      text_mr, voice="mr-IN-ManoharNeural", rate="+5%"
  )
  await communicate.save(out_mp3)


def generate_voiceover(text_mr, out_mp3):
  for attempt in range(3):
    try:
      asyncio.run(_edge_tts_male(text_mr, out_mp3))
      if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 500:
        print(
            "Generated Marathi male voiceover via Edge TTS (mr-IN-ManoharNeural)."
        )
        return
    except Exception as e:
      print(f"Edge TTS attempt {attempt + 1} failed ({e}).")
      time.sleep(3)

  print("Falling back to gTTS for Marathi narration...")
  tts = gTTS(text=text_mr, lang="mr", slow=False)
  tts.save(out_mp3)


def build_video(card_paths, voice_mp3, out_mp4):
  if not card_paths:
    raise RuntimeError("No card images generated; cannot build video.")

  probe = (
      subprocess.check_output([
          "ffprobe",
          "-v",
          "error",
          "-show_entries",
          "format=duration",
          "-of",
          "default=noprint_wrappers=1:nokey=1",
          voice_mp3,
      ])
      .decode()
      .strip()
  )
  total_dur = max(float(probe) + 1.0, 12.0)
  n_clips = len(card_paths)
  clip_dur = total_dur / n_clips
  frames = max(int(clip_dur * 30), 30)

  inputs = []
  filters = []
  concat_inputs = ""

  for i, c_path in enumerate(card_paths):
    inputs.extend(["-loop", "1", "-t", str(clip_dur), "-i", c_path])
    expr = f"scale=1120:1992,zoompan=z='min(zoom+0.0007,1.05)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30[v{i}]"
    filters.append(expr)
    concat_inputs += f"[v{i}]"

  voice_idx = len(card_paths)
  inputs.extend(["-i", voice_mp3])
  filters.append(f"{concat_inputs}concat=n={n_clips}:v=1:a=0[v]")
  filters.append(f"[{voice_idx}:a]volume=1.25[a]")

  cmd = [
      "ffmpeg",
      "-y",
      *inputs,
      "-filter_complex",
      ";".join(filters),
      "-map",
      "[v]",
      "-map",
      "[a]",
      "-c:v",
      "libx264",
      "-pix_fmt",
      "yuv420p",
      "-r",
      "30",
      "-c:a",
      "aac",
      "-b:a",
      "192k",
      "-shortest",
      out_mp4,
  ]
  subprocess.run(cmd, check=True)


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
          "description": description,
          "tags": [
              "Maharashtra",
              "MarathiNews",
              "Shorts",
              "Fatafat360",
              "BreakingNews",
          ],
          "categoryId": "25",
      },
      "status": {
          "privacyStatus": "public",
          "selfDeclaredMadeForKids": False,
      },
      "paidProductPlacementDetails": {
          "hasPaidProductPlacement": False,
      },
  }
  media = MediaFileUpload(
      video_path, chunksize=-1, resumable=True, mimetype="video/mp4"
  )
  req = youtube.videos().insert(
      part="snippet,status,paidProductPlacementDetails",
      body=body,
      media_body=media,
  )
  resp = req.execute()
  print("Uploaded Short ID:", resp["id"])


def main():
  dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
  history, seen_ids = load_history()
  candidates = fetch_fresh_candidates(seen_ids)
  if not candidates:
    print("No new stories found.")
    return

  plan = generate_script_and_prompts(candidates, history)
  if plan.get("skip_publish"):
    print("No genuinely new story or material update found; skipping publish.")
    return

  card_paths = prepare_scene_cards(plan, candidates)
  generate_voiceover(plan["narration_mr"], "voice.mp3")
  build_video(card_paths, "voice.mp3", "final_short.mp4")

  desc = (
      f"{plan['narration_mr']}\n\n"
      "#Maharashtra #MarathiNews #Shorts #Fatafat360"
  )

  if dry_run:
    print("DRY_RUN enabled: rendered final_short.mp4 without uploading.")
    return

  upload_to_youtube("final_short.mp4", plan["yt_title"], desc)
  history.append({
      "id": plan["selected_id"],
      "topic": plan.get("topic_key", ""),
      "facts": plan.get("key_facts", ""),
  })
  save_history(history)


if __name__ == "__main__":
  main()
