# Fatafat 360 news cards - setup

Files in this folder go into the ROOT of your repo (next to pipeline.py):
  card_render.py, card_pipeline.py, card_feeds.txt, fonts/, assets/, .github/workflows/cards.yml

Needs the updated pipeline.py from earlier (it provides gather_real_photos, make_illustrations, etc.).
requirements.txt needs no changes.

1. Copy the files in and commit.
2. Optional: put assets/logo.png (your logo) and assets/siren.mp3 (royalty-free) in assets/.
3. Actions tab -> "News Cards" -> Run workflow (dry_run ticked). Open the run, download the
   "card-preview" artifact and look at card.png / final_card.mp4. Check the log lines:
     "Feed ...: N entries, M new"   (a feed with 0 entries is dead: remove it)
     "Design D0x, photos: [...] (article|commons|illustration|graphic)"
4. Run it 3-4 times. When the cards look right, leave UPLOAD_PRIVACY: private for a few days and
   review the uploads in YouTube Studio. Then change it to public in cards.yml.
5. Cut your existing voiced workflow to 2-3 runs a day (Plan B).
6. Raise the cadence only after reviewing retention. cards.yml starts at 12 posts a day.

Switches (env in cards.yml): PHOTO_POLICY=safe (no publisher photos), ALLOW_SENSITIVE, CARD_SECONDS.
