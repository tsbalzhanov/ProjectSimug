# Design notes

Why simug works the way it does: the decisions behind the code, the trade-offs that were accepted on
purpose, and the checks to run before a release. For conventions and commands, see `AGENTS.md`.

## Intent

An allowlisted user sends a `.webp` or `.webm` **file**, and the bot replies with a native Telegram
message that shows or plays inline. Everyone else is ignored. Files up to Telegram's 2 GB limit
must work, and on long conversions the user should see progress.

| Input | Output | Accepted trade-off |
|---|---|---|
| Static webp | Photo | Transparency is lost (flattened on white), and Telegram recompresses photos as JPEG |
| Animated webp | MP4 (H.264), sent as an animation | Transparency is flattened on white |
| webm | MP4 (H.264 + AAC), sent as a video | Re-encoding VP9/AV1 often makes the file 1.5–2× larger, hence splitting |

**Out of scope:** stickers, other input formats, group chats, webhooks or any public endpoint.

**Must never happen:** replying to, or otherwise revealing the bot to, someone not on the
allowlist; one large conversion starving the host; converted or downloaded files piling up on disk.

## Why Telethon (MTProto) and not the Bot API

| Option | For | Against |
|---|---|---|
| aiogram + a self-hosted Bot API server | Official Bot API, modern typed framework | A second container and a shared volume, a one-time `logOut` from the cloud API, and no download or upload progress |
| **Telethon, logged in as a bot (chosen)** | One container, 2 GB transfers with no extra server, progress callbacks for download and upload | Older and less typed API, a session file to persist, depends on `cryptg` for usable transfer speed |

The owner chose Telethon for the progress bar across every stage and the simpler single-container
deployment. The bot authenticates with its own token. `api_id` and `api_hash` come from
my.telegram.org and only identify the application. python-telegram-bot with a local server was
ruled out for the same reasons as aiogram, and webhooks because they need public HTTPS.

## Decisions and their reasons

- **One owner for a job's lifecycle.** `JobManager` (`jobs.py`) does everything from the first reply
  to the final edit: the duplicate check, every `state.json` transition, the FIFO worker, the time
  limit, turning errors into user text, the status message, and resume on start. `run_pipeline`
  only does the file work and raises on failure. It is injected into `JobManager` as a callable, so
  neither module imports the other and each is tested alone. Each job's `StatusUpdater` opens when
  the job is accepted, so queue positions go through the same throttle as progress. Earlier, this
  logic was split across the message handler, the queue, resume and the pipeline, held together by
  fields that existed only for coordination. Two alternatives were rejected. An explicit phase
  enum added ceremony, because progress within a conversion isn't a phase. A single coordinator
  task fed by a command queue added a hop to every interaction and cut the handler off from its
  reply.
- **Allowlist in a file, keyed by numeric user ID.** IDs don't change, unlike usernames. Managing
  the list from inside Telegram could be added later. The file is re-read when it changes on disk,
  checked on each message; inotify is unreliable on Docker bind mounts from macOS.
- **Private chats only.** The allowlist is checked against the sender, and group messages are ignored.
- **Type detection checks content, not just the name.** The MIME type or extension selects a
  candidate, then Pillow (webp) or ffprobe (webm) confirms it. A misnamed file, such as a PNG
  named `.webp`, is rejected the same way as an unsupported one.
- **Stickers.** Some clients deliver a small webp sent as a file with a sticker attribute. Only
  stickers that belong to a sticker set are ignored, so files sent as files are always converted.
- **Restarts.** `state.json` keeps, per user, the in-progress messages (with their status
  messages) in queue order and the last 200 done message IDs. On start, in-progress jobs are
  redone from scratch in order. If the original message is gone, the status message says so and
  the entry is dropped. A job that was running when the bot stopped is resumed only after a clean
  stop; after a crash or OOM kill it is reported as failed, since retrying it could kill the bot
  again on every start. Catch-up processes messages sent while the bot was offline, and anything
  already known is skipped. Failures shown to the user count as done; they are not retried.
- **Resumed multi-part videos are redone whole**, so parts sent before a restart are sent again.
  This is accepted as a rare edge case rather than tracking state per part.
- **Oversized MP4s are split, not rejected.** The number of parts is ceil(size / 1.9 GB), split
  by time with stream copy using the output's duration, which is always known after encoding even
  when the webm had none. Parts are named `<name> (part i of n).mp4` and captioned `Part i/n`.
  Keyframes are forced every 2 s so the cuts land close to the planned points.
- **Static webp over Telegram's photo limits** (10 MB; width + height ≤ 10 000; aspect ratio ≤ 20)
  is downscaled and recompressed until it fits, rather than failing or being sent as a document.
- **Animated webp is sent as an MP4 animation, not a GIF.** It used to be a Pillow-made GIF, which
  lost quality twice: 256 colours per frame (banding) with all-or-nothing transparency, then
  Telegram's own conversion of every GIF to MP4. ffmpeg 9 reads animated webp directly and encodes
  it to H.264 with the original frame timings; with `DocumentAttributeAnimated` it plays inline,
  looping and silent, exactly as a GIF did. There is no GIF fallback and no splitting: if Telegram
  refuses the upload, the job fails with an error.
- **webm encoding** is tuned for inline playback on every Telegram client, on a small CPU. See
  [encoding settings](#encoding-settings).
- **Thumbnails.** The MP4 thumbnail is a JPEG frame scaled to fit within 320×320 (Telegram's limit)
  with even sides; if extraction fails the video or animation is sent without one.
- **Plain-text messages.** The bot sends plain text (Telethon `parse_mode` is `None`), so a file name
  such as `a_b_c*.webm` is shown as-is and never interpreted as Markdown.
- **State write failures.** If `state.json` can't be saved, the in-memory change is rolled back and
  the user sees an error instead of a queued job, because a job that isn't recorded can't survive a
  restart.
- **Progress:** conversion percent comes from ffmpeg's `-progress` `out_time` against the ffprobe
  duration. webm files without a duration, common for browser and screen recordings, show elapsed
  time and amount processed instead. Animated webp gets its duration from the sum of its frame
  durations, since ffprobe reports none. Static webp shows "Converting…" with no bar.
  Progress and queue-position updates are throttled to one edit per 3 s, latest text wins; the
  start of a phase (download, convert, split, error) is sent at once, as the one deliberate
  exception. Uploads go through the throttled path.
- **Accepted timing edges.** The work-dir removal runs inside the job time limit, so a limit expiring
  in the few ms after delivery can show the time-limit error although the media was sent (rare).
  A job's first status edit can wait for its own earlier queued-position edit still in flight,
  bounded by the 30 s status-edit timeout.

## Encoding settings

Telegram plays the MP4 the bot uploads as it is. Servers may add lower-quality copies for streaming,
but they don't replace the original, so these settings decide what the user sees.

| Setting | Why |
|---|---|
| `-c:v libx264 -pix_fmt yuv420p`, `-c:a aac`, MP4 | The only combination that plays inline on every client (iOS, Android, desktop, web). VP9 or AV1 in MP4, HEVC, and 4:4:4 H.264 play only on some clients, or arrive as a file to download. |
| `scale=trunc(iw/2)*2:trunc(ih/2)*2` | yuv420p needs even width and height, and x264 refuses odd ones. |
| `-movflags +faststart` | The index goes at the front, so playback starts before the download ends. The upload claims `supports_streaming`, which is only true with this. |
| `-force_key_frames expr:gte(t,n_forced*2)` | A keyframe at least every 2 s lets streamed playback seek quickly, and lets the stream-copy split cut near its planned points (it can only cut on keyframes). It costs a few percent in size. |
| `-preset veryfast` | Jobs run one at a time, so encoding time blocks everyone else. `medium` saves roughly 10–20% in size for 2–3 times the CPU, which a small VPS can't spare. |
| `-crf 23` | x264's default balance of size and quality. The source is already lossy VP9, so a lower CRF would keep more of it, but files would be larger and split more often. |
| `-maxrate`, `-bufsize` (twice the max rate) | CRF alone lets the bitrate spike in noisy or fast scenes, which stalls streaming on mobile connections. The cap is 7.5 bit/s per pixel of frame area (0.25 bits per pixel at 30 fps, about 3 times CRF 23's typical average), with a 500 kbps floor: 15.6 Mbps at 1080p. Ordinary footage never reaches it. |
| `-b:a 160k` | The source audio is usually Opus at 96–160 kbps; 160 kbps AAC avoids audible loss from converting it a second time. |
| `-map 0:v:0 -map 0:a:0?` | First video track, plus the first audio track if any: many webm files are silent, and Telegram ignores extra tracks. |

**Animated webp** uses the same H.264 settings without audio (`-an`), at CRF 20: animations are short,
so better quality costs little. Transparency is flattened on white by drawing the white layer on a
copy of each frame (`split`, `drawbox`, `overlay`). A `color` source would be simpler, but it
produces a constant 25 fps and would replace the animation's own frame timings.
`-enc_time_base:v demux` keeps the webp's millisecond time base; without it the muxer picks one that
rounds frame times, shortening the last frame of each loop (30 ms became 25 ms).

**Not used:** `-tune` (`film`, `animation`, `stillimage`). It would help screen recordings, whose
text blurs at CRF 23, but nothing in the file says whether a webm is a screen recording or
camera footage, and the wrong tune makes the other kind look worse.

## Hosts and resource limits

- **Production:** a small cloud VPS, assumed amd64 with 1–2 vCPU, 1–2 GB RAM and limited disk.
  **Development:** an Apple Silicon Mac (arm64) running Docker Desktop. The image must build
  natively on both. Its dependencies (`cryptg`, Pillow, pydantic-core) ship prebuilt wheels for
  Python 3.15 on linux/amd64 and linux/arm64, so no compiler stage is needed. Check this again
  when upgrading Python.
- **CPU:** one job at a time, with `veryfast` encoding. A 2 GB video can still take a long time on
  1–2 vCPU; that is accepted because the user sees progress. `limits.job_time_limit_seconds`
  (default 3 h) stops runaway jobs.
- **Disk:** before downloading, if the size is known, the work directory must have at least 4× the
  input size free. After the download the real size is used: webm needs 3× (full MP4 plus parts),
  an animated webp `2 × limits.max_gif_pixels` bytes (its MP4 follows the decoded pixels, not the
  webp's size, and stays under 2 bytes per pixel), a static webp the 10 MB photo cap. Input and
  output live in separate `in/` and `out/` directories. The input is deleted after encoding, and the
  full MP4 as soon as the parts exist.
- **Memory and CPU:** ffmpeg streams an animation's frames, so memory stays small; animations
  whose decoded size (frames × width × height) exceeds `limits.max_gif_pixels` are still rejected,
  to bound the encoding work. The key keeps its name so existing `config.toml` files load. Static
  images over 64 million pixels are rejected too.

## Release checks

These can't run in CI, so do them by hand before deploying a change that affects packaging or
Telegram behaviour.

**Build for both architectures** with Docker running:

```sh
docker buildx build --platform linux/arm64,linux/amd64 -t simug:test .
docker run --rm --platform linux/arm64 simug:test python -c "import cryptg, PIL, pydantic, telethon; print('ok')"
docker run --rm --platform linux/arm64 simug:test ffmpeg -version
docker run --rm --platform linux/amd64 simug:test ffmpeg -version
```

Both platforms should build without compiling Rust or C, and both should report `ffmpeg version 9.1`
(copied from `mwader/static-ffmpeg`; Debian's 7.1 can't read animated webp).

**Live check** with a real bot token in `config.toml`, run with `docker compose up --build`:

- [ ] `/start` from an allowlisted account returns the help text.
- [ ] A message from an account not on the allowlist gets no reply, and the logs show no message content.
- [ ] Static webp becomes a photo, animated webp an animation, and webm a video. The status
      message goes through ⬇️, 🎞 and (except for a photo) ⬆️, then is deleted.
- [ ] Two webm files sent back to back: the second shows `⏳ Queued (2nd in line)`.
- [ ] A user added to `data/allowlist.txt` while the bot runs can use it immediately.
- [ ] `docker compose restart` during a conversion: the status shows `🔁 Resumed after restart`
      and the job completes, and no file is converted twice.
- [ ] A sticker is ignored. A PDF gets `Only .webp and .webm files are supported`.
