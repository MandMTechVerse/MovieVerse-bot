import asyncio
import json
import logging
import os
from pathlib import Path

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


def load_map() -> dict:
    if not MAP_FILE.exists():
        return {}
    with MAP_FILE.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_map(data: dict) -> None:
    MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    with MAP_FILE.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


async def delete_later(context: ContextTypes.DEFAULT_TYPE) -> None:
    job = context.job
    if not job or not job.data:
        return

    chat_id = job.data.get("chat_id")
    message_id = job.data.get("message_id")
    if not chat_id or not message_id:
        return

    try:
        deleted = await context.bot.delete_message(
            chat_id=chat_id,
            message_id=message_id,
        )
        logging.info(
            "Auto-deleted message %s in chat %s: %s",
            message_id,
            chat_id,
            deleted,
        )
    except TelegramError as exc:
        logging.warning(
            "Failed to auto-delete message %s in chat %s: %s",
            message_id,
            chat_id,
            exc,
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
    if delay > 0 and context.job_queue:
        mins = max(1, int((delay + 59) // 60))
        notice_msg = await update.message.reply_text(
            f"⏳ Copyright/storage ထိန်းသိမ်းဖို့ ဒီဖိုင်ကို {mins} မိနစ်ကြာရင် အလိုလို ဖျက်ပါမယ်။",
            protect_content=True,
        )
        context.job_queue.run_once(
            delete_later,
            when=delay,
            name=f"del_{chat_id}_{sent.message_id}",
            data={"chat_id": chat_id, "message_id": sent.message_id},
        )
        context.job_queue.run_once(
            delete_later,
            when=delay,
            name=f"del_notice_{chat_id}_{notice_msg.message_id}",
            data={"chat_id": chat_id, "message_id": notice_msg.message_id},
        )
    elif delay > 0 and not context.job_queue:
        logging.warning("JobQueue is not available; cannot schedule auto-delete.")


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
        "auto_delete_seconds": 300,
    }
    save_map(data)
    await update.message.reply_text(f"✅ {movie_id} ({title}) ကို သိမ်းပြီးပါပြီ။")


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable မထည့်ရသေးပါ။")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("addmovie", add_movie))

    webhook_base = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    port = int(os.environ.get("PORT", "10000"))

    if webhook_base:
        # Render Free Web Service အတွက် webhook mode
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
        # Local စမ်းသပ်ချိန်အတွက် polling mode
        logging.info("RENDER_EXTERNAL_URL not set; falling back to polling.")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
