# simug

A private Telegram bot that converts `.webp` and `.webm` files sent by allowlisted users.
Static webp becomes a photo, animated webp an animation, webm a video.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the bot token.
2. Log in at <https://my.telegram.org>, open "API development tools", and create an
   application to get `api_id` and `api_hash`. The bot logs in with these and the bot
   token; no personal account is used.
3. Find your numeric user ID, for example by messaging [@userinfobot](https://t.me/userinfobot).
4. Configure and start:

```sh
cp config.example.toml config.toml   # fill in the token, api_id and api_hash
mkdir data
echo "123456789 # me" > data/allowlist.txt
chown 1000 data config.toml     # Linux only: the container runs as uid 1000
docker compose up -d --build
docker compose logs -f
```

## Allowlist

`data/allowlist.txt` has one numeric user ID per line. Anything after `#` is a comment.
Edits apply without a restart.

```
123456789 # me
987654321 # a friend
```

Messages from anyone else are ignored. If `allowlist.txt` is missing or unreadable,
nobody can use the bot.

## Large results

Telegram limits uploads to 2 GB. If a converted video would be larger than about 1.9 GB,
it is split into several video files named `<name> (part 1 of N).mp4`, and so on, sent in order.

## Notes

- Session and state live in `data/`; keep it private and back it up if you care about
  resuming. Jobs interrupted by a restart resume on next start. A file that was being converted
  when the bot crashed is reported as failed instead, so send it again if needed.
- Settings live in `config.toml` (mounted read-only into the container); optional ones are
  listed in `config.example.toml`. Outside Docker, run `python -m simug --config path/to/config.toml`
  with `[paths]` pointing at writable directories, since the defaults (`/workspace/simug/data`,
  `/workspace/simug/app`) only exist in the container. `ffmpeg` and `ffprobe` 9 or newer must be
  on `PATH`; older versions can't read animated webp.
- Static images larger than 64 million pixels are rejected as too large. Animated webp
  is limited by `limits.max_gif_pixels` (frames × width × height, default 60 000 000),
  which bounds how long one conversion can keep a small server busy.
