import asyncio
import hashlib
import json
import math
import os
import subprocess
import time
import urllib.parse
import edge_tts
import feedparser
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from PIL import Image, ImageDraw, ImageFont
import requests

STATE_FILE = "state/posted_urls.json"
FEEDS_FILE = "feeds.txt"
MUSIC_FILE = "assets/bg_music.mp3"
FONT_FILE = "assets/NotoSansDevanagari-Bold.ttf"


def load_posted():
  if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r", encoding="utf-8") as f:
      return json.load(f)
  return []


def save_posted(posted_list):
  os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
  with open(STATE_FILE, "w", encoding="utf-8") as f:
    json.dump(posted_list[-500:], f, ensure_ascii=False, indent=2)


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
    - "scene1_prompt": English prompt for a dramatic 9:16 editorial digital illustration representing the story (NO text, NO real politicians' faces, modern newsroom illustration style)
    - "scene2_prompt": English prompt for a second complementary 9:16 editorial illustration showing the broader impact in Maharashtra (NO text, modern illustration style)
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


def create_fallback_visual(out_path, variant=1):
  w, h = 1080, 1920
  img = Image.new("RGB", (w, h), (15, 23, 42))
  draw = ImageDraw.Draw(img)

  for y in range(0, h, 4):
    t = y / max(h - 1, 1)
    if variant == 1:
      r = int(15 + 25 * t)
      g = int(23 + 35 * t)
      b = int(42 + 58 * math.sin(t * math.pi))
    else:
      r = int(20 + 40 * math.sin(t * math.pi))
      g = int(20 + 25 * t)
      b = int(45 + 50 * (1 - t))
    draw.rectangle([(0, y), (w, y + 3)], fill=(r, g, b))

  accent = (225, 29, 72) if variant == 1 else (245, 158, 11)
  draw.ellipse([(140, 420), (940, 1220)], outline=accent, width=4)
  draw.ellipse([(260, 540), (820, 1100)], outline=(71, 85, 105), width=2)
  draw.line([(0, 960), (w, 960)], fill=(51, 65, 85), width=2)
  draw.line([(540, 260), (540, 1220)], fill=(51, 65, 85), width=2)

  img.save(out_path, quality=92)


def download_ai_image(prompt_text, out_path, variant=1):
  encoded = urllib.parse.quote(prompt_text)
  url = f"https://image.pollinations.ai/prompt/{encoded}?width=1080&height=1920&nologo=true&enhance=true"

  for attempt in range(3):
    try:
      r = requests.get(url, timeout=60)
      r.raise_for_status()
      with open(out_path, "wb") as f:
        f.write(r.content)
      return
    except Exception as e:
      wait_secs = 4 * (2**attempt)
      print(
          f"Image download attempt {attempt + 1} failed ({e}). Retrying in {wait_secs}s..."
      )
      time.sleep(wait_secs)

  print(f"Pollinations unavailable; generating fallback visual for {out_path}.")
  create_fallback_visual(out_path, variant=variant)


def overlay_card(bg_path, out_path, headline_mr):
  img = Image.open(bg_path).convert("RGBA").resize((1080, 1920))
  overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
  draw = ImageDraw.Draw(overlay)

  draw.rectangle([(0, 0), (1080, 260)], fill=(18, 22, 28, 215))
  draw.rectangle([(0, 1220), (1080, 1720)], fill=(18, 22, 28, 225))
  draw.rectangle([(60, 1220), (1020, 1232)], fill=(225, 29, 72, 255))

  combined = Image.alpha_composite(img, overlay).convert("RGB")
  draw = ImageDraw.Draw(combined)

  badge_font = ImageFont.truetype(FONT_FILE, 42)
  head_font = ImageFont.truetype(FONT_FILE, 64)

  draw.text(
      (70, 110),
      "FATAFAT 360  |  महाराष्ट्र अपडेट",
      font=badge_font,
      fill=(251, 113, 133),
  )

  words = headline_mr.split()
  lines, current = [], ""
  for w in words:
    test = f"{current} {w}".strip()
    if draw.textlength(test, font=head_font) <= 920:
      current = test
    else:
      lines.append(current)
      current = w
  if current:
    lines.append(current)

  y = 1275
  for line in lines[:4]:
    draw.text((70, y), line, font=head_font, fill=(255, 255, 255))
    y += 88

  combined.save(out_path, quality=95)


async def generate_voiceover(text_mr, out_mp3):
  communicate = edge_tts.Communicate(
      text_mr, voice="mr-IN-AarohiNeural", rate="+5%"
  )
  await communicate.save(out_mp3)


def build_video(img1, img2, voice_mp3, out_mp4):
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
  total_dur = max(float(probe) + 1.2, 12.0)
  half_dur = total_dur / 2.0

  cmd = [
      "ffmpeg",
      "-y",
      "-loop",
      "1",
      "-t",
      str(half_dur),
      "-i",
      img1,
      "-loop",
      "1",
      "-t",
      str(half_dur),
      "-i",
      img2,
      "-i",
      voice_mp3,
      "-stream_loop",
      "-1",
      "-i",
      MUSIC_FILE,
      "-filter_complex",
      f"[0:v]scale=1150:2044,zoompan=z='min(zoom+0.001,1.08)':d={int(half_dur*30)}:s=1080x1920:fps=30[v0];"
      f"[1:v]scale=1150:2044,zoompan=z='min(zoom+0.001,1.08)':d={int(half_dur*30)}:s=1080x1920:fps=30[v1];"
      f"[v0][v1]concat=n=2:v=1:a=0[v];"
      f"[3:a]volume=0.12,atrim=0:{total_dur}[bg];"
      f"[2:a]volume=1.3[vo];"
      f"[vo][bg]amix=inputs=2:duration=first:dropout_transition=2[a]",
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
  download_ai_image(plan["scene1_prompt"], "raw1.jpg", variant=1)
  download_ai_image(plan["scene2_prompt"], "raw2.jpg", variant=2)

  overlay_card("raw1.jpg", "card1.jpg", plan["headline_card"])
  overlay_card("raw2.jpg", "card2.jpg", plan["headline_card"])

  asyncio.run(generate_voiceover(plan["narration_mr"], "voice.mp3"))
  build_video("card1.jpg", "card2.jpg", "voice.mp3", "final_short.mp4")

  desc = f"{plan['narration_mr']}\n\n#Maharashtra #MarathiNews #Shorts #Fatafat360\n(Editorial illustrations generated with AI)"

  if dry_run:
    print("DRY_RUN enabled: rendered final_short.mp4 without uploading.")
    return

  upload_to_youtube("final_short.mp4", plan["yt_title"], desc)
  posted.append(plan["selected_id"])
  save_posted(posted)


if __name__ == "__main__":
  main()
