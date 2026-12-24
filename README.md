# ton-autopost

Daily auto-posting for one cartoon series. Written by `autopost/push.py` in the project on the PC; edits here get overwritten.

- Clips, covers, captions and refs are encrypted (`*.enc`, AES-256-GCM, see `locker.py`). The key is the secret `CLIP_KEY`.
- `post` workflow: YouTube and the Facebook Page are uploaded early and published by the platform at 17:00 or 18:00 Thai time;
  Instagram goes out on the first run after that time, through a random temporary link removed right after (`templink.py`).
  Tick `test` with an `ep` to check a clip end to end without publishing it.
- `stats` workflow: refreshes the dashboard numbers.
- All rights reserved: no permission to reuse the code or the media.
