import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# Log ထဲမှာ bot token ပါတဲ့ httpx INFO request URL တွေကို လျှော့ချရန်
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE_DIR = Path(__file__).resolve().parent
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

_raw_map_file = os.environ.get("MAP_FILE", "movies_map.json").strip()
MAP_FILE = (
    Path(_raw_map_file)
    if Path(_raw_map_file).is_absolute()
    else BASE_DIR / _raw_map_file
)

ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

# Persistent pending deletes via GitHub Gist API (zero-cost, no repo commit noise)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GIST_ID = os.environ.get("GIST_ID", "").strip()
GIST_FILENAME = os.environ.get("GIST_FILENAME", "pending_deletes.json").strip()

_pending_cache: list[dict[str, Any]] = []
_pending_loaded = False
_pending_lock = asyncio.Lock()


def load_map() -> dict:
    if not MAP_FILE.exists():
        return {}
    with MAP_FILE.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_map(data: dict) -> None:
    MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    with MAP_FILE.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _gist_enabled() -> bool:
    return bool(GITHUB_TOKEN and GIST_ID)


def _gist_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def _fetch_pending_from_gist() -> list[dict[str, Any]]:
    url = f"https://api.github.com/gists/{GIST_ID}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_gist_headers())
        resp.raise_for_status()
        payload = resp.json()

    files = payload.get("files") or {}
    file_obj = files.get(GIST_FILENAME)
    if not file_obj:
        # Filename မတိုက်ရင် ပထမဆုံး JSON file ကို fallback အနေနဲ့ ယူမယ်
        for obj in files.values():
            if isinstance(obj, dict) and str(obj.get("filename", "")).endswith(".json"):
                file_obj = obj
                break

    if not file_obj:
        return []

    raw_content = file_obj.get("content")
    if raw_content is None and file_obj.get("raw_url"):
        async with httpx.AsyncClient(timeout=15.0) as client:
            raw_resp = await client.get(file_obj["raw_url"])
            raw_resp.raise_for_status()
            raw_content = raw_resp.text

    text = (raw_content or "").strip()
    if not text:
        return []

    data = json.loads(text)
    return data if isinstance(data, list) else []


async def _push_pending_to_gist(items: list[dict[str, Any]]) -> None:
    url = f"https://api.github.com/gists/{GIST_ID}"
    body = {
        "files": {
            GIST_FILENAME: {
                "content": json.dumps(items, ensure_ascii=False, indent=2),
            }
        }
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.patch(url, headers=_gist_headers(), json=body)
        resp.raise_for_status()


async def ensure_pending_loaded() -> list[dict[str, Any]]:
    global _pending_cache, _pending_loaded
    if _pending_loaded:
        return _pending_cache

    if not _gist_enabled():
        logging.warning("GITHUB_TOKEN or GIST_ID not set; pending deletes will be memory-only.")
        _pending_loaded = True
        return _pending_cache

    try:
        _pending_cache = await _fetch_pending_from_gist()
        _pending_loaded = True
        logging.info("Loaded %d pending delete items from Gist.", len(_pending_cache))
    except Exception as exc:
        logging.warning("Failed to load pending deletes from Gist: %s", exc)
    return _pending_cache


async def add_pending_delete(chat_id: int, message_id: int, delete_at: float) -> None:
    global _pending_cache, _pending_loaded
    async with _pending_lock:
        items = list(await ensure_pending_loaded())
        items.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "delete_at": delete_at,
            }
        )
        _pending_cache = items

        if _gist_enabled():
            try:
                await _push_pending_to_gist(items)
                _pending_loaded = True
            except Exception as exc:
                logging.warning("Failed to persist pending delete to Gist: %s", exc)


async def sweep_expired_deletes(context: ContextTypes.DEFAULT_TYPE) -> None:
    global _pending_cache, _pending_loaded
    async with _pending_lock:
        items = list(await ensure_pending_loaded())
        if not items:
            return

        now = time.time()
        remaining: list[dict[str, Any]] = []
        changed = False

        for item in items:
            chat_id = item.get("chat_id")
            message_id = item.get("message_id")
            delete_at = float(item.get("delete_at", 0))

            if not chat_id or not message_id:
                changed = True
                continue

            if now >= delete_at:
                changed = True
                try:
                    deleted = await context.bot.delete_message(
                        chat_id=chat_id,
                        message_id=message_id,
                    )
                    logging.info(
                        "Sweep-deleted message %s in chat %s: %s",
                        message_id,
                        chat_id,
                        deleted,
                    )
                except TelegramError as exc:
                    logging.warning(
                        "Sweep failed to delete message %s in chat %s: %s",
                        message_id,
                        chat_id,
                        exc,
                    )
            else:
                remaining.append(item)

        if changed:
            _pending_cache = remaining
            if _gist_enabled():
                try:
                    await _push_pending_to_gist(remaining)
                    _pending_loaded = True
                except Exception as exc:
                    logging.warning("Failed to sync swept pending deletes to Gist: %s", exc)


async def post_init(application: Application) -> None:
    class _Ctx:
        def __init__(self, bot):
            self.bot = bot

    await sweep_expired_deletes(_Ctx(application.bot))  # type: ignore[arg-type]

    if application.job_queue:
        application.job_queue.run_repeating(
            sweep_expired_deletes,
            interval=60,
            first=30,
            name="sweep_expired_deletes",
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "MovieVerse Bot မှ ကြိုဆိုပါတယ်။\n"
            "Website ပေါ်က Watch ခလုတ်ကို နှိပ်ပြီး ဝင်လာပါ။"
        )
        return

    movie_id = args[0].strip()
    movies_map = load_map()
    entry = movies_map.get(movie_id)

    if not entry:
        await update.message.reply_text(f"'{movie_id}' အတွက် ဇာတ်ကား မတွေ့သေးပါ။")
        return

    chat_id = update.effective_chat.id
    status_msg = await update.message.reply_text(
        f"🎬 {entry.get('title', movie_id)} ကို ပို့ပေးနေပါတယ်..."
    )

    try:
        sent = await context.bot.copy_message(
            chat_id=chat_id,
            from_chat_id=int(entry["storage_chat_id"]),
            message_id=int(entry["message_id"]),
            protect_content=True,
        )
    except (TelegramError, KeyError, ValueError):
        logging.exception("Failed to copy movie %s", movie_id)
        await status_msg.edit_text(
            "ဖိုင်ပို့ရာမှာ အခက်အခဲရှိနေပါတယ်။ ခဏနေမှ ပြန်စမ်းကြည့်ပါ။"
        )
        return

    try:
        await status_msg.delete()
    except TelegramError:
        pass

    delay = float(entry.get("auto_delete_seconds", 0))
    if delay > 0:
        mins = max(1, int((delay + 59) // 60))
        notice_msg = await update.message.reply_text(
            f"⏳ Copyright/Storage ထိန်းသိမ်းဖို့ ဒီဖိုင်ကို {mins} မိနစ်ကြာရင် အလိုအလျောက် ဖျက်သွားပါမယ်။",
            protect_content=True,
        )
        delete_at = time.time() + delay
        await add_pending_delete(chat_id, sent.message_id, delete_at)
        await add_pending_delete(chat_id, notice_msg.message_id, delete_at)


async def add_movie(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if ADMIN_IDS and update.effective_user.id not in ADMIN_IDS:
        return

    # Usage: /addmovie m10002 -1001234567890 25 Movie Title Here
    args = context.args or []
    if len(args) < 4:
        await update.message.reply_text(
            "အသုံးပြုပုံ: /addmovie <id> <storage_chat_id> <message_id> <title>"
        )
        return

    movie_id = args[0].strip()
    try:
        storage_chat_id = int(args[1])
        message_id = int(args[2])
    except ValueError:
        await update.message.reply_text("storage_chat_id နဲ့ message_id က ဂဏန်းဖြစ်ရပါမယ်။")
        return

    title = " ".join(args[3:]).strip()
    data = load_map()
    data[movie_id] = {
        "title": title,
        "storage_chat_id": storage_chat_id,
        "message_id": message_id,
        "auto_delete_seconds": 10800,  # ၃ နာရီ
    }
    save_map(data)
    await update.message.reply_text(f"✅ {movie_id} ({title}) ကို သိမ်းပြီးပါပြီ။")


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable မထည့်ရသေးပါ။")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("addmovie", add_movie))

    webhook_base = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    port = int(os.environ.get("PORT", "10000"))

    if webhook_base:
        url_path = os.environ.get("WEBHOOK_PATH", "telegram-webhook").strip().strip("/")
        webhook_url = f"{webhook_base}/{url_path}"
        logging.info("Starting webhook on port %s with URL %s", port, webhook_url)
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path=url_path,
            webhook_url=webhook_url,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        logging.info("RENDER_EXTERNAL_URL not set; falling back to polling.")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
