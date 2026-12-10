# AGENTS.md

Guidance for coding agents working on simug: a private Telegram bot that converts `.webp` and
`.webm` files sent by allowlisted users. Static webp becomes a photo, animated webp an H.264
MP4 sent as an animation, and webm an H.264/AAC MP4 video. For setup and usage, see `README.md`.

## Commands

The project uses [uv](https://docs.astral.sh/uv/) and Python 3.15. `ffmpeg` and `ffprobe` 9 or
newer (for animated webp) must be on `PATH` for the tests.

```sh
uv sync                          # install runtime and dev dependencies
uv run pytest -q                 # tests (media tests run real ffmpeg/Pillow)
uv run ruff format src tests     # format
uv run ruff format --check src tests   # format check
uv run ruff check                # lint
uv run isort --check src tests   # import order (separate from ruff)
uv run mypy src tests            # type check
uv run python -m simug --config config.toml   # run locally (see note below)
docker compose up -d --build     # run as deployed
```

Run all of them before committing; they must pass cleanly. Running locally needs `[paths]` set
in the config: the defaults (`/workspace/simug/data`, `/workspace/simug/app`) only exist inside
Docker and aren't writable elsewhere.

## Layout

```
src/simug/
  __main__.py     click CLI: load config, set up logging, run_bot()
  app.py          Telethon client wiring, MessageHandler (incoming messages), shutdown
  config.py       pydantic Settings (one model per TOML table), load_settings
  allowlist.py    allowlist.txt parsing, re-read when the file changes
  state.py        state.json (pydantic models): in-progress and done messages per user; rolls back
                  in-memory state when a save fails
  classify.py     decides what to do with an incoming message (Action)
  telegram.py     TelethonAdapter: the real Telegram adapter
  jobs.py         JobManager: records, queues and runs jobs one at a time, owns status messages, resumes on start
  pipeline.py     one job's file work: download → detect → convert → (split) → upload; FileTransfer protocol
  progress.py     status-message text and the throttled StatusUpdater
  media/          probe.py (detect_kind, probe_video, probe_animation), process.py (spawn and reap subprocesses),
                  ffmpeg.py, images.py, video.py, errors.py
tests/            one test module per source module; fixtures in conftest.py
docs/design.md    design decisions, accepted trade-offs and release checks
```

Everything Telegram-specific sits behind the `FileTransfer` (`pipeline.py`) and `JobMessages` (`jobs.py`)
protocols, so nothing is tested against a live client: the pipeline is tested with a fake
`FileTransfer` (`FakeFileTransfer`), and `JobManager` with a fake `JobMessages` and pipeline. Code that
uses either protocol names the object `telegram`.

## Behaviour that must hold

The reasons behind these are in `docs/design.md`. Don't change them without being asked.

- **Fail closed and stay silent.** Non-allowlisted senders get no reply of any kind, and their
  message content is never logged (only "ignored message from <id>" at DEBUG). A missing or
  unreadable `allowlist.txt` allows nobody. Only private chats are handled.
- **Allowlist reloads without a restart.** The file is re-read when its inode, size or mtime
  changes. No inotify: it is unreliable on Docker bind mounts from macOS.
- **One job at a time, globally**, in FIFO order, so a large conversion can't starve the small VPS.
- **Restart safety.** `state.json` records in-progress and recently done message IDs per user,
  written atomically (temp file, fsync, rename). On start, in-progress jobs are re-queued in order
  and redone from scratch; messages already known are skipped. A clean stop clears a running job's
  `started` flag so it resumes; a job still marked `started` after a restart crashed the process,
  so it is reported as failed instead of retried. A corrupt `state.json` is moved to
  `state.json.corrupt` and the bot starts empty.
- **Temp files are always cleaned up**, including on failure. Free disk space is checked before
  download (4× the input size, if known) and again after it, per media kind (see `docs/design.md`).
  Each job gets its own directory under `work_dir`: input goes under `in/`, outputs under `out/`.
- **Telegram limits.** MP4 output over `MAX_PART_BYTES` (1.9 GB) is split into parts by time with
  stream copy. Photos must fit Telegram's limits, so static webp is downscaled and recompressed
  as needed. Animated webp over `limits.max_gif_pixels` (frames × width × height) is rejected; the key
  keeps its GIF-era name so existing configs still load.
- **Plain-text messages.** Telethon's `parse_mode` is `None`, so user file names in messages are
  never parsed as Markdown.
- **Status messages.** One status message per file, edited in place at most every 3 s (only the
  start of a phase is sent at once), and never re-sent with unchanged text. User-facing wording
  lives in `progress.py`; keep it consistent.
- **Stickers that belong to a sticker set are ignored**; webp files delivered with a sticker
  attribute but no set are converted.
- ffmpeg and ffprobe run only as async subprocesses (`asyncio.create_subprocess_exec`), never
  through a shell. CPU-bound Pillow work runs in `asyncio.to_thread`.

## Code conventions

Most of these are enforced by ruff, isort and mypy (see `pyproject.toml`).

- **Imports:** import stdlib and third-party modules whole (`import pathlib`, `import PIL.Image`,
  `import pydantic`) and use qualified names. `from` imports are allowed only for `__future__`,
  `typing`, `collections.abc` and the project's own `simug` modules. When adopting a new library,
  add it to `banned-from` in `pyproject.toml`.
- **Style:** single quotes, 120-character lines, full type hints everywhere (mypy runs with `strict = true`).
- **Names:** spell names out. No single-letter variable, parameter or lambda names (`path`, not `p`; `error`,
  not `e`), except `i`/`j`-style loop indices and `_` for a discarded value. No abbreviations either (`message`,
  not `msg`; `source`/`destination`, not `src`/`dst`; `image`, not `im`), unless the name comes from an
  established API, OS term or Python convention: `fd`, `pid`, `stdout`, `mtime`, `args`/`kwargs`, `exc_info`,
  Pillow's `xy` and `n_frames`, Telethon's `thumb=`. Persisted names (`state.json` keys, `config.toml` keys) keep
  their spelling. Not enforced by a linter, so check by hand.
- **Sizes:** KB, MB and GB are binary (1024-based) in code, comments and user-facing text; use `KB`/`MB`/`GB`
  from `progress.py` rather than literals. Telegram's own limits are binary too: a photo of exactly 10 MB is
  accepted and one byte more is refused.
- **Order:** top-down. After the imports and `_logger` come constants (public, then private), then types in
  dependency order (exceptions, enums, dataclasses and pydantic models, protocols, type aliases), then functions and
  behaviour classes. Those start with the entry points (names nothing else in the module calls), followed by their
  helpers, depth-first in order of first call; a helper with several callers goes after the last of them. A module
  with independent parts (the status texts and `StatusUpdater` in `progress.py`) orders each part this way.
  Anything evaluated at import time, such as a validator used in an `Annotated` alias, still comes before its use.
  In a class: `__init__`, other dunders, public properties and methods in lifecycle order, then private methods by
  the same depth-first rule. A class implementing a protocol keeps the protocol's method order. Test modules
  roughly follow the order of their source module. Not enforced by a linter, so check by hand.
- **Data:** use pydantic models for anything parsed from outside: the TOML config and
  `state.json`. Use strict mode for config so values aren't silently coerced. Plain frozen
  `dataclasses` are fine for internal values (`PendingJob`, `VideoInfo`, `Job`); `Job` is frozen, so
  build a new one instead of mutating it.
- **Config:** Python field names match the TOML keys exactly, with one model per TOML table, so
  `settings.limits.max_gif_pixels` is `[limits] max_gif_pixels`. Keys a user may already have in
  `config.toml` shouldn't be renamed casually: unknown keys stop the bot from starting.
- **Errors for users:** raise `ConversionError` (`media/errors.py`) with a short reason that
  `JobManager` shows as `❌ Conversion failed: <reason>`. Reasons are `*_REASON` constants in
  `progress.py`, with the rest of the user-facing wording.
- **Enums:** `enum.StrEnum` with `enum.auto()` values. Branch on one with `match` and a `case` per member,
  ending in `case _: assert_never(value)` (from `typing`), so mypy reports a member that isn't handled.
- **CLI:** click.
- **Walrus operator:** use it where a value is computed and immediately tested, if that stays
  readable. Don't use it for long or nested expressions.
- Comments explain *why* something is done, not what the code does.

## Tests

- pytest with `asyncio_mode = "auto"`: async tests need no marker.
- Media tests generate real inputs (webp via Pillow, webm via ffmpeg `lavfi`) in `tmp_path`;
  don't add binary fixtures to the repo.
- Cover edge cases with a test when touching the relevant code: webm with no audio or odd
  dimensions, file names with spaces, unicode or none at all, allowlist replaced by rename or
  deleted, and corrupt or wrongly shaped `state.json`.

## Commits

- Subject in the form `type: summary` (`feat`, `fix`, `refactor`, `chore`, `docs`, `test`),
  then a brief body of one or two paragraphs.
- Never commit `config.toml`, `data/` or `*.session` files: they hold secrets and the Telegram session.
