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
from PIL import Image, ImageDraw, ImageFilter, ImageFont
import requests

STATE_FILE = "state/posted_urls.json"
FEEDS_FILE = "feeds.txt"
FONT_FILE = "assets/NotoSansDevanagari-Bold.ttf"

# Fatafat 360 Unified Broadcast Color Theme
THEME = {
    "bg_dark": (15, 23, 42),
    "panel_dark": (12, 16, 24, 232),
    "header_dark": (12, 16, 24, 225),
    "accent_primary": (225, 29, 72),      # Crimson Red
    "accent_secondary": (245, 158, 11),    # Warm Amber
    "frame_border": (225, 29, 72, 180),
    "text_primary": (255, 255, 255),
    "text_muted": (226, 232, 240),
}


def load_posted():
  if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r", encoding="utf-8") as f:
      return json.load(f)
  return []


def save_posted(posted_list):
  os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
  with open(STATE_FILE, "w", encoding="utf-8") as f:
    json.dump(posted_list[-500:], f, ensure_ascii=False, indent=2)


def extract_entry_image(entry):
  for attr in ("media_content", "media_thumbnail", "enclosures"):
    items = getattr(entry, attr, None) or []
    for item in items:
      url = item.get("url") if isinstance(item, dict) else getattr(item, "url", None)
      if url and url.startswith("http"):
        return url

  summary = getattr(entry, "summary", "") or ""
  match = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', summary, re.I)
  if match:
    return match.group(1)
  return None


def fetch_fresh_story(posted_hashes):
  with open(FEEDS_FILE, "r", encoding="utf-8") as f:
    feeds = [
        line.strip() for line in f if line.strip() and not line.startswith("#")
    ]

  candidates = []
  for url in feeds:
    parsed = feedparser.parse(url)
    for entry in parsed.entries[:8]:
      story_id = hashlib.sha256(entry.title.encode("utf-8")).hexdigest()[:16]
      if story_id not in posted_hashes:
        candidates.append({
            "id": story_id,
            "title": entry.title,
            "summary": getattr(entry, "summary", "")[:400],
            "link": entry.link,
            "image_url": extract_entry_image(entry),
        })
  return candidates[:6]


def generate_script_and_prompts(candidates):
  client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
  prompt = f"""
    You are the editor of 'Fatafat 360', a fast-paced, factual Maharashtra news Shorts channel.
    Review these recent Maharashtra news items and pick the SINGLE most impactful story for people across Maharashtra:
    {json.dumps(candidates, ensure_ascii=False)}

    Return ONLY valid JSON with these exact keys:
    - "selected_id": the exact "id" from the chosen item
    - "yt_title": catchy Marathi + English YouTube Shorts title under 85 chars including #Shorts #Maharashtra #Fatafat360
    - "headline_card": short 6-8 word punchy Marathi headline to display on the video card
    - "narration_mr": 45-55 word natural spoken Marathi script (approx 18-22 seconds) explaining: 1) What happened, 2) Why it matters to Maharashtra citizens, 3) What happens next. Do NOT copy publisher text verbatim.
    - "scene1_prompt": English prompt for a dramatic 9:16 editorial photo/illustration representing the story (NO text, NO real politicians' faces, dark slate and crimson newsroom lighting, Maharashtra setting)
    - "scene2_prompt": English prompt for a second complementary 9:16 editorial scene showing the broader impact across Maharashtra (NO text, dark slate and warm amber/crimson lighting)
    - "scene3_prompt": English prompt for a third visual angle showing citizens, infrastructure, or public impact in Maharashtra (NO text, cohesive newsroom color tone)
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


def try_download_image(url, out_path, timeout=45):
  if not url:
    return False
  headers = {
      "User-Agent": (
          "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
      )
  }
  r = requests.get(url, headers=headers, timeout=timeout)
  r.raise_for_status()
  img = Image.open(io.BytesIO(r.content)).convert("RGB")
  w, h = img.size
  if w < 200 or h < 200:
    raise ValueError(f"Downloaded image too small ({w}x{h})")
  img.save(out_path, format="JPEG", quality=92)
  return True


def build_rich_photo_card(source_img_path, out_path, headline_mr, tag_text, accent_rgb):
  src = Image.open(source_img_path).convert("RGB")

  # Full-bleed blurred background blended into the unified dark slate theme
  bg = src.resize((1080, 1920)).filter(ImageFilter.GaussianBlur(radius=24))
  theme_fill = Image.new("RGB", (1080, 1920), THEME["bg_dark"])
  bg = Image.blend(bg, theme_fill, alpha=0.58)

  target_w = 1000
  aspect = src.height / max(src.width, 1)
  target_h = min(max(int(target_w * aspect), 520), 860)
  hero = src.resize((target_w, target_h), Image.Resampling.LANCZOS)

  canvas = bg.convert("RGBA")
  overlay = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
  draw_ov = ImageDraw.Draw(overlay)

  hero_y = 260
  card_top = max(hero_y + target_h + 45, 1180)
  if card_top > 1360:
    card_top = 1240

  # Consistent top header, accent border, and bottom headline panel
  draw_ov.rectangle([(0, 0), (1080, 220)], fill=THEME["header_dark"])
  draw_ov.rectangle([(0, 40), (16, 180)], fill=(*accent_rgb, 255))
  draw_ov.rectangle(
      [(36, hero_y - 4), (1044, hero_y + target_h + 4)],
      fill=(*accent_rgb, 140),
  )
  draw_ov.rectangle([(0, card_top), (1080, 1820)], fill=THEME["panel_dark"])
  draw_ov.rectangle(
      [(60, card_top), (1020, card_top + 12)],
      fill=(*THEME["accent_primary"], 255),
  )

  canvas = Image.alpha_composite(canvas, overlay).convert("RGB")
  canvas.paste(hero, (40, hero_y))

  draw = ImageDraw.Draw(canvas)
  badge_font = ImageFont.truetype(FONT_FILE, 38)
  head_font = ImageFont.truetype(FONT_FILE, 62)

  draw.text((60, 92), tag_text, font=badge_font, fill=accent_rgb)

  words = headline_mr.split()
  lines, current = [], ""
  for w in words:
    test = f"{current} {w}".strip()
    if draw.textlength(test, font=head_font) <= 940:
      current = test
    else:
      lines.append(current)
      current = w
  if current:
    lines.append(current)

  y = card_top + 45
  for line in lines[:4]:
    draw.text((60, y), line, font=head_font, fill=THEME["text_primary"])
    y += 84

  canvas.save(out_path, quality=95)


def prepare_scene_cards(plan, candidates):
  prompts = [
      plan.get("scene1_prompt", "Dramatic Maharashtra news scene"),
      plan.get("scene2_prompt", "Maharashtra city life and public impact"),
      plan.get("scene3_prompt", "Maharashtra infrastructure and citizens"),
  ]
  rss_images = [c["image_url"] for c in candidates if c.get("image_url")]

  raw_paths = []
  for idx, p_text in enumerate(prompts, start=1):
    raw_file = f"raw_{idx}.jpg"
    loaded = False

    encoded = urllib.parse.quote(p_text)
    poll_url = f"https://image.pollinations.ai/prompt/{encoded}?width=1080&height=1920&nologo=true&enhance=true"
    for attempt in range(2):
      try:
        loaded = try_download_image(poll_url, raw_file, timeout=45)
        if loaded:
          break
      except Exception as e:
        print(f"Pollinations scene {idx} attempt {attempt + 1} failed: {e}")
        time.sleep(3)

    if not loaded and rss_images:
      rss_url = rss_images[(idx - 1) % len(rss_images)]
      try:
        loaded = try_download_image(rss_url, raw_file, timeout=25)
        if loaded:
          print(f"Using RSS photo for scene {idx}: {rss_url}")
      except Exception as e:
        print(f"RSS photo download failed for scene {idx}: {e}")

    if not loaded and raw_paths:
      Image.open(raw_paths[-1]).convert("RGB").save(raw_file, quality=92)
      print(f"Reusing prior photo for scene {idx}.")
      loaded = True

    if loaded:
      raw_paths.append(raw_file)

  card_paths = []
  tags = [
      "FATAFAT 360  |  महाराष्ट्र अपडेट",
      "FATAFAT 360  |  सविस्तर बातमी",
      "FATAFAT 360  |  महत्त्वाची माहिती",
  ]
  accents = [
      THEME["accent_primary"],
      THEME["accent_secondary"],
      THEME["accent_primary"],
  ]
  for idx, r_path in enumerate(raw_paths):
    c_path = f"card_{idx + 1}.jpg"
    build_rich_photo_card(
        r_path,
        c_path,
        plan["headline_card"],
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
        print("Generated Marathi male voiceover via Edge TTS (mr-IN-ManoharNeural).")
        return
    except Exception as e:
      print(f"Edge TTS attempt {attempt + 1} failed ({e}).")
      time.sleep(3)

  print("Falling back to gTTS for Marathi narration...")
  tts = gTTS(text=text_mr, lang="mr", slow=False)
  tts.save(out_mp3)


def build_video(card_paths, voice_mp3, out_mp4):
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
    if i % 2 == 0:
      expr = f"scale=1160:2064,zoompan=z='min(zoom+0.0012,1.10)':x='iw/2-(iw/zoom/2)+sin(on/25)*18':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30[v{i}]"
    else:
      expr = f"scale=1160:2064,zoompan=z='min(zoom+0.0012,1.10)':x='iw/2-(iw/zoom/2)-sin(on/25)*18':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30[v{i}]"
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
  posted = load_posted()
  candidates = fetch_fresh_story(set(posted))
  if not candidates:
    print("No new stories found.")
    return

  plan = generate_script_and_prompts(candidates)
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
  posted.append(plan["selected_id"])
  save_posted(posted)


if __name__ == "__main__":
  main()
