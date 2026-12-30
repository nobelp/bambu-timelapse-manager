"""What happens to a video after download: ffmpeg conversion and Telegram upload."""
import asyncio
import logging
import os
import shutil
import subprocess

log = logging.getLogger(__name__)

TELEGRAM_MAX_BYTES = 49 * 1024 * 1024  # bots cannot send files larger than ~50 MB
MIN_DURATION_SECONDS = 1.0


def ffmpeg_available():
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _ffprobe(path, *args):
    result = subprocess.run(
        ["ffprobe", "-v", "error", *args, path],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def get_duration(path):
    """Video length in seconds, or None when it cannot be determined."""
    try:
        return float(_ffprobe(
            path, "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
        ))
    except (subprocess.CalledProcessError, ValueError, OSError):
        return None


def get_fps(path):
    rate = _ffprobe(
        path, "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0",
    ).split(",")[0]
    num, _, den = rate.partition("/")
    return float(num) / float(den or 1)


def convert(src, dst, *, speed, upscale, no_gpu):
    """Re-encode src to an H.265 .mp4 at dst. Returns True on success.

    Same ffmpeg settings as the original timelapse_downloader project.
    """
    tmp = os.path.splitext(dst)[0] + ".converting.mp4"
    try:
        target_fps = max(1, get_fps(src) * speed)
        filters = f"fps={target_fps}" + (",scale=1920:1080" if upscale else "")
        if no_gpu:
            codec = ["-c:v", "libx265", "-preset", "slow", "-x265-params", "log-level=error"]
            hwaccel = []
        else:
            codec = ["-c:v", "hevc_nvenc", "-preset", "p7", "-tune", "hq"]
            hwaccel = ["-hwaccel", "cuda"]
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *hwaccel,
            "-i", src, "-vf", filters, *codec, "-b:v", "5M",
            "-tag:v", "hvc1", "-video_track_timescale", "90000", tmp,
        ]
        log.info("Converting %s", os.path.basename(src))
        subprocess.run(cmd, check=True)
        os.replace(tmp, dst)
        return True
    except (subprocess.CalledProcessError, ValueError, ZeroDivisionError, OSError) as e:
        log.error("Conversion of %s failed, keeping the original: %s", src, e)
        if os.path.exists(tmp):
            os.remove(tmp)
        return False


async def _send_video(token, chat_id, path, caption):
    from telegram import Bot

    async with Bot(token=token) as bot:
        with open(path, "rb") as video:
            await bot.send_video(
                chat_id=chat_id, video=video, supports_streaming=True, caption=caption
            )


async def _check_telegram(token, chat_id, result):
    from telegram import Bot

    async with Bot(token=token) as bot:
        result["bot"] = (await bot.get_me()).username
        if chat_id:
            chat = await bot.get_chat(chat_id)
            result["chat"] = chat.title or chat.username or str(chat.id)


def check_telegram(token, chat_id):
    """Check a bot token (and, when given, that the bot can see the chat). Sends no message.

    Returns {"ok", "bot", "chat", "error", "detail"}; error is one of
    invalid_token, chat_not_found, network, or None. "bot" is filled in as
    soon as the token was accepted, also when the chat check fails.
    """
    from telegram.error import BadRequest, Forbidden, InvalidToken, TelegramError

    result = {"ok": False, "bot": None, "chat": None, "error": None, "detail": None}
    try:
        asyncio.run(_check_telegram(token.strip(), chat_id.strip(), result))
        result["ok"] = True
    except InvalidToken:
        result["error"] = "invalid_token"
    except (BadRequest, Forbidden) as e:
        # Telegram answered and refused: the token if it was not accepted yet, else the chat.
        result["error"] = "chat_not_found" if result["bot"] else "invalid_token"
        result["detail"] = str(e)
    except TelegramError as e:  # timeouts and other connection problems
        result["error"], result["detail"] = "network", str(e)
    return result


def upload_to_telegram(config, path, caption):
    """Returns True when the video was uploaded."""
    token = config.get("telegram_bot_token")
    chat_id = config.get("telegram_channel_id")
    if not token or not chat_id:
        return False
    size = os.path.getsize(path)
    if size > TELEGRAM_MAX_BYTES:
        log.warning(
            "%s is %.1f MB, too large for Telegram (limit ~49 MB). Upload skipped, file kept.",
            path, size / 1024 / 1024,
        )
        return False
    try:
        asyncio.run(_send_video(token, chat_id, path, caption))
        log.info("Uploaded to Telegram: %s", os.path.basename(path))
        return True
    except Exception as e:  # network or Telegram API errors must not stop the watcher
        log.error("Telegram upload failed, file kept: %s", e)
        return False


def process_video(path, converted_path, args, config, caption):
    """Convert (unless disabled) and upload a downloaded video.

    Returns the path of the file left on disk, or None when it was removed
    after a successful Telegram upload.
    """
    duration = get_duration(path) if ffmpeg_available() else None
    if duration is not None and duration < MIN_DURATION_SECONDS:
        log.info("%s is too short (%.2fs): kept as is, not converted or uploaded", path, duration)
        return path

    if not args.no_make_streamable:
        if convert(path, converted_path, speed=args.speed,
                   upscale=args.upscale, no_gpu=args.no_gpu):
            # The original stays: it is the saved copy that the app checks against the printer,
            # and "Originaldateien bleiben erhalten" is the rule of this app.
            path = converted_path

    if upload_to_telegram(config, path, caption) and not args.keep_after_upload:
        os.remove(path)
        log.info("Removed local file after upload: %s", path)
        return None
    log.info("Saved: %s", path)
    return path
