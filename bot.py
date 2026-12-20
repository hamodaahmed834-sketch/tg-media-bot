
import asyncio
import hashlib
import json
import os
import random
import shutil
import string
import sys
import threading
import time
import zipfile
from pathlib import Path

import requests
from pyrogram import Client, compose, enums, filters
from pyrogram.errors import FloodWait
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

asyncio.set_event_loop(asyncio.new_event_loop())

# =====================================
# تحديد مسار FFmpeg تلقائياً
# =====================================
try:
    import imageio_ffmpeg

    FFMPEG_BIN = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
except ImportError:
    FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"

# =====================================
# الإعدادات الأساسية (يفضّل ضبطها عبر متغيرات البيئة على السيرفر)
# =====================================
def _env_required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        print(f"[FATAL] Missing required environment variable: {name}", flush=True)
        sys.exit(1)
    return value


API_ID = int(_env_required("TG_API_ID"))
API_HASH = _env_required("TG_API_HASH")
BOT_TOKEN = _env_required("TG_BOT_TOKEN")
ADMIN_ID = int(_env_required("TG_ADMIN_ID"))
USER_SESSION_STRING = _env_required("TG_USER_SESSION_STRING")

DATA_DIR = Path(os.getenv("TG_DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)
HISTORY_FILE = str(DATA_DIR / os.getenv("TG_HISTORY_FILE", "converted_gifs_history.json"))
RESUME_FILE = str(DATA_DIR / os.getenv("TG_RESUME_FILE", "resume_state.json"))

# =====================================
# قائمة القنوات الممنوعة (hard block)
# =====================================
BLOCK_MSG = "\U0001F6AB هذه القناة غير مدعومة في هذا البوت."
BLOCKED_CHAT_IDS = {-1004228112774}
BLOCKED_CHANNEL_KEYS = {
    "mazag7alb",
    "7albmazag",
    "7albmazaj",
    "7albmazg",
    "7albmzaj",
    "7albmzag",
    "\u062d\u0644\u0628\u0645\u0632\u0627\u062c",
    "\u062d\u0644\u0628\u0645\u0632\u062c",
}


def _norm_key(value) -> str:
    if not value:
        return ""
    return "".join(ch for ch in str(value).lower() if ch.isalnum())


def is_blocked_chat(chat) -> bool:
    if chat is None:
        return False
    try:
        if int(getattr(chat, "id", 0)) in BLOCKED_CHAT_IDS:
            return True
    except Exception:
        pass
    for attr in ("username", "title", "first_name"):
        if _norm_key(getattr(chat, attr, None)) in BLOCKED_CHANNEL_KEYS:
            return True
    return False


async def chat_allowed(chat_id: int) -> bool:
    try:
        chat = await user_app.get_chat(chat_id)
    except Exception:
        return True
    if is_blocked_chat(chat):
        print(f"[BLOCKED] refused channel {getattr(chat, 'title', None)!r} ({chat_id})", flush=True)
        return False
    return True

user_app = Client(
    "user_session",
    api_id=API_ID,
    api_hash=API_HASH,
    session_string=USER_SESSION_STRING if USER_SESSION_STRING else None,
    no_updates=True,
)

bot_app = Client(
    "bot_session",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
)

USER_STATES = {}
ACTIVE_EXTRACTIONS = set()
CANCEL_REQUESTS = set()
FILE_IO_LOCK = asyncio.Lock()


# =====================================
# دوال الحفظ الذري والسجل الدائم
# =====================================
def atomic_write_json(path_str: str, payload: dict):
    target = Path(path_str)
    tmp = Path(f"{path_str}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def load_json_dict(path_str: str) -> dict:
    p = Path(path_str)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_history_file() -> dict:
    return load_json_dict(HISTORY_FILE)


def save_history_file(history_data: dict):
    try:
        atomic_write_json(HISTORY_FILE, history_data)
    except Exception as e:
        print(f"[History Save Error]: {e}")


def get_channel_converted_set(chat_id: int) -> set:
    history = load_history_file()
    return set(history.get(str(chat_id), []))


def add_to_channel_converted(chat_id: int, anim_unique_id: str):
    history = load_history_file()
    key = str(chat_id)
    history.setdefault(key, [])
    if anim_unique_id not in history[key]:
        history[key].append(anim_unique_id)
        save_history_file(history)


def get_channel_stickers_set(chat_id: int) -> set:
    history = load_history_file()
    return set(history.get(f"stickers_{chat_id}", []))


def add_to_channel_stickers(chat_id: int, sticker_set_or_id: str):
    history = load_history_file()
    key = f"stickers_{chat_id}"
    history.setdefault(key, [])
    if sticker_set_or_id not in history[key]:
        history[key].append(sticker_set_or_id)
        save_history_file(history)


def get_resume_state(key: str) -> dict:
    data = load_json_dict(RESUME_FILE)
    state = data.get(key, {})
    return {
        "last_msg_id": int(state.get("last_msg_id", 0) or 0),
        "seen_ids": list(state.get("seen_ids", [])),
        "seen_hashes": list(state.get("seen_hashes", [])),
        "sent_count": int(state.get("sent_count", 0) or 0),
        "completed": bool(state.get("completed", False)),
    }


def save_resume_state(key: str, state: dict):
    try:
        data = load_json_dict(RESUME_FILE)
        data[key] = {
            "last_msg_id": int(state.get("last_msg_id", 0) or 0),
            "seen_ids": list(state.get("seen_ids", []))[-10000:],
            "seen_hashes": list(state.get("seen_hashes", []))[-10000:],
            "sent_count": int(state.get("sent_count", 0) or 0),
            "completed": bool(state.get("completed", False)),
        }
        atomic_write_json(RESUME_FILE, data)
    except Exception as e:
        print(f"[Resume Save Error]: {e}")


def clear_resume_state(key: str):
    data = load_json_dict(RESUME_FILE)
    if key in data:
        data.pop(key, None)
        atomic_write_json(RESUME_FILE, data)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


# =====================================
# دالة التحويل الذكية لضمان حجم أقل من 250KB دائماً
# =====================================
async def convert_gif_to_valid_webm(input_path: str, output_path: str) -> bool:
    compression_presets = [
        ("200k", "30", "512", "2.9"),
        ("120k", "24", "512", "2.9"),
        ("75k", "20", "512", "2.8"),
        ("45k", "15", "384", "2.5"),
        ("30k", "12", "256", "2.5"),
    ]

    for bitrate, fps, dim, duration in compression_presets:
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except Exception:
                pass

        cmd = [
            FFMPEG_BIN,
            "-y",
            "-i",
            input_path,
            "-c:v",
            "libvpx-vp9",
            "-vf",
            f"scale='if(gt(iw,ih),{dim},-2)':'if(gt(iw,ih),-2,{dim})',fps={fps}",
            "-pix_fmt",
            "yuva420p",
            "-t",
            duration,
            "-an",
            "-b:v",
            bitrate,
            "-maxrate",
            bitrate,
            "-bufsize",
            bitrate,
            "-deadline",
            "realtime",
            "-cpu-used",
            "4",
            output_path,
        ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()

            if os.path.exists(output_path):
                file_size = os.path.getsize(output_path)
                if 0 < file_size <= 250 * 1024:
                    return True
        except Exception as e:
            print(f"[FFmpeg Error]: {e}")
            return False

    return False


# =====================================
# دوال التخاطب مع Bot API
# =====================================
def create_pack_api(bot_token, user_id, pack_name, title, s_format, file_path):
    url = f"https://api.telegram.org/bot{bot_token}/createNewStickerSet"
    try:
        with open(file_path, "rb") as f:
            data = {
                "user_id": user_id,
                "name": pack_name,
                "title": title,
                "sticker_format": s_format,
                "stickers": json.dumps([{"sticker": "attach://file", "emoji_list": ["✨"]}]),
            }
            res = requests.post(url, data=data, files={"file": f}, timeout=30).json()
            if not res.get("ok"):
                print(f"[CreatePack Error]: {res}")
            return res
    except Exception as e:
        print(f"[CreatePack Exception]: {e}")
        return {"ok": False, "description": str(e)}


def add_to_pack_api(bot_token, user_id, pack_name, file_path):
    url = f"https://api.telegram.org/bot{bot_token}/addStickerToSet"
    try:
        with open(file_path, "rb") as f:
            data = {
                "user_id": user_id,
                "name": pack_name,
                "sticker": json.dumps({"sticker": "attach://file", "emoji_list": ["✨"]}),
            }
            res = requests.post(url, data=data, files={"file": f}, timeout=30).json()
            if not res.get("ok"):
                print(f"[AddSticker Error]: {res}")
            return res
    except Exception as e:
        print(f"[AddSticker Exception]: {e}")
        return {"ok": False, "description": str(e)}


async def send_pack_sample_immediately(client: Client, chat_id_to_send: int, pack_name: str, count_in_pack: int):
    try:
        res = await asyncio.to_thread(
            requests.get,
            f"https://api.telegram.org/bot{BOT_TOKEN}/getStickerSet?name={pack_name}",
            timeout=20,
        )
        pack_data = res.json()
        if pack_data.get("ok") and pack_data["result"]["stickers"]:
            first_sticker = pack_data["result"]["stickers"][0]["file_id"]
            pack_title = pack_data["result"]["title"]
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"📦 إضافة ({pack_title}) [{count_in_pack} ملصق]",
                            url=f"https://t.me/addstickers/{pack_name}",
                        )
                    ]
                ]
            )
            await client.send_sticker(
                chat_id=chat_id_to_send,
                sticker=first_sticker,
                reply_markup=markup,
            )
            return True
    except Exception as e:
        print(f"[SendPackSample Error]: {e}")
    return False


async def create_pack_api_id_safe(bot_token, user_id, pack_name, title, s_format, file_id, emoji="✨"):
    url = f"https://api.telegram.org/bot{bot_token}/createNewStickerSet"
    data = {
        "user_id": user_id,
        "name": pack_name,
        "title": title,
        "sticker_format": s_format,
        "stickers": json.dumps([{"sticker": file_id, "emoji_list": [emoji]}]),
    }
    for _ in range(5):
        try:
            res = await asyncio.to_thread(requests.post, url, data=data, timeout=30)
            res_json = res.json()
            if not res_json.get("ok") and res_json.get("error_code") == 429:
                wait = res_json.get("parameters", {}).get("retry_after", 3)
                await asyncio.sleep(wait + 1)
                continue
            return res_json
        except Exception:
            return {"ok": False}
    return {"ok": False}


async def add_to_pack_api_id_safe(bot_token, user_id, pack_name, file_id, emoji="✨"):
    url = f"https://api.telegram.org/bot{bot_token}/addStickerToSet"
    data = {
        "user_id": user_id,
        "name": pack_name,
        "sticker": json.dumps({"sticker": file_id, "emoji_list": [emoji]}),
    }
    for _ in range(5):
        try:
            res = await asyncio.to_thread(requests.post, url, data=data, timeout=30)
            res_json = res.json()
            if not res_json.get("ok") and res_json.get("error_code") == 429:
                wait = res_json.get("parameters", {}).get("retry_after", 3)
                await asyncio.sleep(wait + 1)
                continue
            return res_json
        except Exception:
            return {"ok": False}
    return {"ok": False}


# =====================================
# استنساخ حزمة ملصقات مباشرة
# =====================================
@bot_app.on_message(filters.sticker & filters.private & filters.user(ADMIN_ID))
async def clone_sticker_pack_handler(client: Client, message: Message):
    set_name = message.sticker.set_name
    if not set_name:
        await message.reply_text("⚠️ هذا الملصق فردي ولا ينتمي لأي حزمة (Pack).")
        return

    new_title = "حمودي | 01093596527"
    status_msg = await message.reply_text(f"🔎 جاري فحص الحزمة: `{set_name}`...\nوسيتم التسمية بـ: `{new_title}`")

    try:
        api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/getStickerSet?name={set_name}"
        res = await asyncio.to_thread(requests.get, api_url, timeout=20)
        pack_data = res.json()

        if not pack_data.get("ok"):
            await status_msg.edit_text("❌ لم أتمكن من قراءة بيانات هذه الحزمة.")
            return

        original_stickers = pack_data["result"]["stickers"]
        is_animated = pack_data["result"].get("is_animated", False)
        is_video = pack_data["result"].get("is_video", False)
        s_format = "animated" if is_animated else ("video" if is_video else "static")

        total_stickers = len(original_stickers)
        await status_msg.edit_text(f"🚀 **جاري تجهيز الحزمة...**\n\n📦 العدد الكلي: `{total_stickers}` ملصق")

        bot_info = await client.get_me()
        short_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        new_pack_name = f"cl_{short_id}_by_{bot_info.username}"

        success = 0
        failed = 0

        for idx, st in enumerate(original_stickers):
            file_id = st["file_id"]
            emoji = st.get("emoji", "✨")
            if success == 0:
                resp = await create_pack_api_id_safe(BOT_TOKEN, ADMIN_ID, new_pack_name, new_title, s_format, file_id, emoji)
            else:
                resp = await add_to_pack_api_id_safe(BOT_TOKEN, ADMIN_ID, new_pack_name, file_id, emoji)

            if resp.get("ok"):
                success += 1
            else:
                failed += 1

            await asyncio.sleep(0.2)

            if (idx + 1) % 10 == 0 or (idx + 1) == total_stickers:
                try:
                    await status_msg.edit_text(
                        f"🚀 **جاري تجهيز ({new_title})...**\n\n"
                        f"✅ اكتمل: `{success}`\n"
                        f"❌ فشل: `{failed}`\n"
                        f"⏳ المتبقي: `{total_stickers - (success + failed)}`"
                    )
                except Exception:
                    pass

        if success > 0:
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton(f"📦 إضافة ({new_title})", url=f"https://t.me/addstickers/{new_pack_name}")]]
            )
            sample_res = await asyncio.to_thread(
                requests.get,
                f"https://api.telegram.org/bot{BOT_TOKEN}/getStickerSet?name={new_pack_name}",
                timeout=20,
            )
            sample_data = sample_res.json()
            if sample_data.get("ok") and sample_data["result"]["stickers"]:
                first_sticker = sample_data["result"]["stickers"][0]["file_id"]
                await client.send_sticker(chat_id=message.chat.id, sticker=first_sticker, reply_markup=markup)
                await status_msg.delete()
        else:
            await status_msg.edit_text("⚠️ فشل الاستنساخ. تأكد من أن الحزمة الأصلية ليست محظورة.")
    except Exception as e:
        await status_msg.edit_text(f"⚠️ خطأ غير متوقع:\n`{e}`")


# =====================================
# الأوامر والقوائم
# =====================================
@bot_app.on_message(filters.command(["start"]) & filters.private & filters.user(ADMIN_ID))
async def start_cmd(client: Client, message: Message):
    keyboard = ReplyKeyboardMarkup(
        [
            [KeyboardButton("📢 عرض قنواتي")],
            [KeyboardButton("🛑 إيقاف العملية")],
        ],
        resize_keyboard=True,
        placeholder="اختر من القائمة...",
    )
    await message.reply_text(
        "👋 **أهلاً بك في بوت السحب وتحويل الملصقات المتقدم!**\n\n"
        "• يدعم الاستئناف التلقائي عند انقطاع الاتصال أو إعادة تشغيل السيرفر.\n"
        "• يدعم سحب الصور إلى ملفات مضغوطة **ZIP** بدون تكرار.",
        reply_markup=keyboard,
    )


@bot_app.on_message((filters.command(["channels"]) | filters.regex("^📢 عرض قنواتي$")) & filters.private & filters.user(ADMIN_ID))
async def list_channels(client: Client, message: Message):
    USER_STATES.pop(message.from_user.id, None)
    wait_msg = await message.reply_text("⏳ جاري جلب قائمة قنواتك...")

    buttons = []
    try:
        async for dialog in user_app.get_dialogs(limit=35):
            chat = dialog.chat
            if chat.type in [enums.ChatType.CHANNEL, enums.ChatType.SUPERGROUP]:
                if is_blocked_chat(chat):
                    continue
                title = chat.title[:25]
                buttons.append([InlineKeyboardButton(f"📢 {title}", callback_data=f"info_{chat.id}")])

        if not buttons:
            await wait_msg.edit_text("❌ لم يتم العثور على قنوات في حسابك.")
            return

        await wait_msg.edit_text(
            "📋 **اختر القناة التي تريد سحب الوسائط منها:**",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    except Exception as e:
        await wait_msg.edit_text(f"⚠️ تعذر جلب القنوات:\n`{e}`")


@bot_app.on_message(filters.regex("^🛑 إيقاف العملية$") & filters.private & filters.user(ADMIN_ID))
async def stop_extraction_cmd(client: Client, message: Message):
    user_id = message.from_user.id
    if user_id in ACTIVE_EXTRACTIONS:
        CANCEL_REQUESTS.add(user_id)
        await message.reply_text("🛑 جاري إيقاف العملية وحفظ نقطة الاستئناف...")
    else:
        await message.reply_text("⚠️ لا توجد عملية قيد التشغيل حالياً.")


@bot_app.on_callback_query(filters.regex(r"^info_") & filters.user(ADMIN_ID))
async def channel_info_callback(client: Client, callback: CallbackQuery):
    USER_STATES.pop(callback.from_user.id, None)
    chat_id = int(callback.data.split("_")[1])
    await callback.answer("جاري جلب الإحصائيات...")
    status_msg = await callback.message.edit_text("🔎 جاري الفحص واستخراج إحصائيات القناة...")

    try:
        chat = await user_app.get_chat(chat_id)
        if is_blocked_chat(chat):
            await status_msg.edit_text(BLOCK_MSG)
            return
        photos_count = await user_app.search_messages_count(chat_id, filter=enums.MessagesFilter.PHOTO)
        videos_count = await user_app.search_messages_count(chat_id, filter=enums.MessagesFilter.VIDEO)
        animations_count = await user_app.search_messages_count(chat_id, filter=enums.MessagesFilter.ANIMATION)
        audio_count = await user_app.search_messages_count(chat_id, filter=enums.MessagesFilter.AUDIO)
        document_count = await user_app.search_messages_count(chat_id, filter=enums.MessagesFilter.DOCUMENT)

        already_done_anims = len(get_channel_converted_set(chat_id))
        remaining_anims = max(0, animations_count - already_done_anims)
        already_done_stickers = len(get_channel_stickers_set(chat_id))

        zip_state = get_resume_state(f"photo_zip_{chat_id}")
        zip_note = f" (مستأنف: {zip_state['sent_count']})" if zip_state["sent_count"] > 0 else ""

        text = (
            f"📌 **القناة:** {chat.title}\n\n"
            f"🖼️ **الصور:** `{photos_count}` | 🎬 **الفيديوهات:** `{videos_count}`\n"
            f"🎞️ **متحركة:** `{animations_count}` (محوّل: `{already_done_anims}` | متبقي: `{remaining_anims}`)\n"
            f"🎭 **حزم ملصقات مسحوبة سابقاً:** `{already_done_stickers}`\n"
            f"🎵 **صوتيات:** `{audio_count}` | 📁 **الملفات:** `{document_count}`\n\n"
            "👇 **اختر نوع الوسائط:**"
        )

        buttons = [
            [
                InlineKeyboardButton("🖼️ الصور", callback_data=f"asklimit_photo_{chat_id}"),
                InlineKeyboardButton(f"📦 صور ZIP{zip_note}", callback_data=f"asklimit_photo_zip_{chat_id}"),
            ],
            [
                InlineKeyboardButton("🎬 الفيديوهات", callback_data=f"asklimit_video_{chat_id}"),
                InlineKeyboardButton("🎞️ المتحركة (GIF)", callback_data=f"asklimit_animation_{chat_id}"),
            ],
            [
                InlineKeyboardButton("🎭 الملصقات (الجديدة)", callback_data=f"asklimit_sticker_{chat_id}"),
                InlineKeyboardButton("🎵 الصوتيات", callback_data=f"asklimit_audio_{chat_id}"),
            ],
            [
                InlineKeyboardButton("📁 الملفات", callback_data=f"asklimit_document_{chat_id}"),
                InlineKeyboardButton(f"🎨 تحويل GIF ({remaining_anims})", callback_data=f"asklimit_packanim_{chat_id}"),
            ],
            [
                InlineKeyboardButton("💬 وسائط التعليقات", callback_data=f"asklimit_comments_{chat_id}"),
            ],
            [
                InlineKeyboardButton("♻️ تصفير سجل الاستئناف للقناة", callback_data=f"resetresume_{chat_id}"),
                InlineKeyboardButton("🔙 رجوع", callback_data="back_channels"),
            ],
        ]

        await status_msg.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as e:
        await status_msg.edit_text(f"⚠️ خطأ أثناء فحص القناة:\n`{e}`")


@bot_app.on_callback_query(filters.regex(r"^resetresume_") & filters.user(ADMIN_ID))
async def reset_resume_callback(client: Client, callback: CallbackQuery):
    chat_id = int(callback.data.split("_")[1])
    for mtype in ["photo", "photo_zip", "video", "animation", "sticker", "audio", "document", "comments"]:
        clear_resume_state(f"{mtype}_{chat_id}")
    await callback.answer("تم تصفير سجل الاستئناف للقناة.", show_alert=True)
    await channel_info_callback(client, callback)


@bot_app.on_callback_query(filters.regex(r"^asklimit_") & filters.user(ADMIN_ID))
async def ask_limit_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    chat_id = int(parts[-1])
    media_type = "_".join(parts[1:-1])
    if not await chat_allowed(chat_id):
        await callback.answer(BLOCK_MSG, show_alert=True)
        return

    label_map = {
        "photo": "الصور",
        "photo_zip": "سحب الصور كملف مضغوط ZIP (بدون تكرار)",
        "video": "الفيديوهات",
        "animation": "الصور المتحركة (بدون تكرار)",
        "sticker": "حزم الملصقات الجديدة",
        "audio": "الصوتيات",
        "document": "الملفات والمستندات",
        "comments": "وسائط التعليقات",
        "packanim": "تحويل الصور المتحركة الجديدة لحزم ملصقات",
    }
    label = label_map.get(media_type, "الملفات")

    USER_STATES[callback.from_user.id] = {
        "action": "wait_for_limit",
        "chat_id": chat_id,
        "media_type": media_type,
        "label": label,
    }

    resume_state = get_resume_state(f"{media_type}_{chat_id}")
    resume_note = ""
    if resume_state["last_msg_id"] > 0 and not resume_state["completed"]:
        resume_note = f"\n♻️ *يوجد استئناف محفوظ عند الرسالة `{resume_state['last_msg_id']}` (تم حفظ `{resume_state['sent_count']}`).*\n"

    buttons = [
        [InlineKeyboardButton("📥 سحب / تحويل الكل", callback_data=f"pullall_{media_type}_{chat_id}")],
        [InlineKeyboardButton("🔙 إلغاء ورجوع", callback_data=f"info_{chat_id}")],
    ]

    await callback.message.edit_text(
        f"🔢 **لقد اخترت:** {label}\n"
        f"{resume_note}\n"
        "👉 أرسل عدداً محدداً (مثال: `50` أو `1000`) أو اضغط على **سحب / تحويل الكل**.",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@bot_app.on_callback_query(filters.regex(r"^pullall_") & filters.user(ADMIN_ID))
async def pull_all_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    chat_id = int(parts[-1])
    media_type = "_".join(parts[1:-1])
    if not await chat_allowed(chat_id):
        await callback.answer(BLOCK_MSG, show_alert=True)
        return

    label_map = {
        "photo": "الصور",
        "photo_zip": "سحب الصور كملف مضغوط ZIP (بدون تكرار)",
        "video": "الفيديوهات",
        "animation": "الصور المتحركة (بدون تكرار)",
        "sticker": "حزم الملصقات الجديدة",
        "audio": "الصوتيات",
        "document": "الملفات والمستندات",
        "comments": "وسائط التعليقات",
        "packanim": "تحويل الصور المتحركة لحزم ملصقات",
    }
    label = label_map.get(media_type, "الملفات")

    USER_STATES.pop(callback.from_user.id, None)
    await callback.answer("بدء العملية...", show_alert=False)

    if media_type == "packanim":
        await create_sticker_pack(client, callback.message, callback.from_user.id, chat_id, 0)
    elif media_type == "photo_zip":
        await start_photo_zip_extraction(client, callback.message, chat_id, 0)
    else:
        await start_extraction(client, callback.message, chat_id, media_type, label, 0)


@bot_app.on_message(filters.text & filters.private & filters.user(ADMIN_ID))
async def process_user_input(client: Client, message: Message):
    if message.text in ["📢 عرض قنواتي", "🛑 إيقاف العملية"]:
        return

    user_id = message.from_user.id
    if user_id not in USER_STATES or USER_STATES[user_id].get("action") != "wait_for_limit":
        return

    text = message.text.strip()
    if text == "الكل":
        limit_val = 0
    elif text.isdigit() and int(text) > 0:
        limit_val = int(text)
    else:
        await message.reply_text("⚠️ إدخال غير صالح! أرسل رقماً صحيحاً أكبر من صفر.")
        return

    state_data = USER_STATES.pop(user_id)
    chat_id = state_data["chat_id"]
    if not await chat_allowed(chat_id):
        await message.reply_text(BLOCK_MSG)
        return
    media_type = state_data["media_type"]
    label = state_data["label"]

    if media_type == "packanim":
        status_msg = await message.reply_text("⏳ جاري بدء التحويل...")
        await create_sticker_pack(client, status_msg, user_id, chat_id, limit_val)
    elif media_type == "photo_zip":
        await start_photo_zip_extraction(client, message, chat_id, limit_val)
    else:
        await start_extraction(client, message, chat_id, media_type, label, limit_val)


# =====================================
# سحب الصور إلى ملفات مضغوطة ZIP (بدون تكرار + استئناف)
# =====================================
async def start_photo_zip_extraction(client: Client, message: Message, chat_id: int, limit_val: int):
    user_id = message.from_user.id
    if not await chat_allowed(chat_id):
        await message.reply_text(BLOCK_MSG)
        return
    if user_id in ACTIVE_EXTRACTIONS:
        await message.reply_text("⚠️ لديك عملية تعمل حالياً.")
        return

    ACTIVE_EXTRACTIONS.add(user_id)
    CANCEL_REQUESTS.discard(user_id)

    key = f"photo_zip_{chat_id}"
    state = get_resume_state(key)
    seen_ids = set(state["seen_ids"])
    seen_hashes = set(state["seen_hashes"])
    last_msg_id = state["last_msg_id"]
    saved_total = state["sent_count"]

    work_dir = Path(f"tmp_zip_{chat_id}_{user_id}")
    work_dir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(5)

    status_msg = await message.reply_text(
        f"📦 جاري سحب الصور إلى ZIP...\n"
        f"♻️ نقطة الاستئناف: `{last_msg_id or 'البداية'}` | محفوظ سابقاً: `{saved_total}`"
    )

    unique_files: list[Path] = []
    scanned = 0
    skipped_dup = 0
    is_canceled = False

    async def _download_one(msg: Message):
        nonlocal skipped_dup
        uid = msg.photo.file_unique_id
        if uid in seen_ids:
            skipped_dup += 1
            return

        async with sem:
            for _ in range(3):
                if user_id in CANCEL_REQUESTS:
                    return
                try:
                    dl_path = await user_app.download_media(msg, file_name=str(work_dir / f"{msg.id}_{uid}"))
                    if not dl_path or not os.path.exists(dl_path):
                        return
                    p = Path(dl_path)
                    file_hash = await asyncio.to_thread(sha256_file, p)
                    if file_hash in seen_hashes:
                        skipped_dup += 1
                        p.unlink(missing_ok=True)
                        return

                    seen_ids.add(uid)
                    seen_hashes.add(file_hash)
                    async with FILE_IO_LOCK:
                        unique_files.append(p)
                    return
                except FloodWait as fw:
                    await asyncio.sleep(fw.value + 2)
                except Exception:
                    await asyncio.sleep(1.5)

    try:
        while True:
            try:
                kwargs = {"chat_id": chat_id}
                if last_msg_id > 0:
                    kwargs["offset_id"] = last_msg_id

                batch_tasks = []
                reached_end = True

                async for msg in user_app.get_chat_history(**kwargs):
                    reached_end = False
                    if user_id in CANCEL_REQUESTS:
                        is_canceled = True
                        break
                    if not msg.photo:
                        continue

                    last_msg_id = msg.id
                    scanned += 1
                    batch_tasks.append(asyncio.create_task(_download_one(msg)))

                    if len(batch_tasks) >= 35:
                        await asyncio.gather(*batch_tasks)
                        batch_tasks.clear()
                        save_resume_state(
                            key,
                            {
                                "last_msg_id": last_msg_id,
                                "seen_ids": list(seen_ids),
                                "seen_hashes": list(seen_hashes),
                                "sent_count": saved_total + len(unique_files),
                                "completed": False,
                            },
                        )
                        try:
                            await status_msg.edit_text(
                                f"📦 جاري سحب الصور لـ ZIP...\n"
                                f"👁️ تم فحص: `{scanned}` | ✅ فريد: `{len(unique_files)}` | 🔁 مكرر: `{skipped_dup}`"
                            )
                        except Exception:
                            pass

                    if limit_val > 0 and len(unique_files) >= limit_val:
                        break

                if batch_tasks:
                    await asyncio.gather(*batch_tasks)

                if is_canceled or (limit_val > 0 and len(unique_files) >= limit_val) or reached_end:
                    break
            except Exception as e:
                err = str(e).lower()
                if any(k in err for k in ("connection", "timeout", "network")):
                    if user_id in CANCEL_REQUESTS:
                        is_canceled = True
                        break
                    save_resume_state(
                        key,
                        {
                            "last_msg_id": last_msg_id,
                            "seen_ids": list(seen_ids),
                            "seen_hashes": list(seen_hashes),
                            "sent_count": saved_total + len(unique_files),
                            "completed": False,
                        },
                    )
                    await asyncio.sleep(5)
                    continue
                raise

        zip_paths: list[Path] = []
        if unique_files:
            max_zip_bytes = 1800 * 1024 * 1024
            part = 1
            current_zip = Path(f"photos_{chat_id}_part{part}.zip")
            zf = zipfile.ZipFile(current_zip, "w", compression=zipfile.ZIP_DEFLATED)
            current_size = 0

            for idx, f in enumerate(unique_files, start=1):
                if not f.exists():
                    continue
                fsize = f.stat().st_size
                if current_size + fsize > max_zip_bytes and current_size > 0:
                    zf.close()
                    zip_paths.append(current_zip)
                    part += 1
                    current_zip = Path(f"photos_{chat_id}_part{part}.zip")
                    zf = zipfile.ZipFile(current_zip, "w", compression=zipfile.ZIP_DEFLATED)
                    current_size = 0
                ext = f.suffix or ".jpg"
                zf.write(f, arcname=f"{idx:05d}{ext}")
                current_size += fsize

            zf.close()
            if current_size > 0:
                zip_paths.append(current_zip)
            else:
                current_zip.unlink(missing_ok=True)

            for zp in zip_paths:
                await client.send_document(
                    chat_id=message.chat.id,
                    document=str(zp),
                    caption=f"📦 أرشيف صور القناة (`{chat_id}`) — `{zp.name}`",
                )
                zp.unlink(missing_ok=True)

        save_resume_state(
            key,
            {
                "last_msg_id": 0 if not is_canceled else last_msg_id,
                "seen_ids": list(seen_ids),
                "seen_hashes": list(seen_hashes),
                "sent_count": saved_total + len(unique_files),
                "completed": not is_canceled,
            },
        )

        status_text = "🛑 تم الإيقاف وحفظ التقدم." if is_canceled else "✅ اكتمل سحب الصور وضغطها!"
        await status_msg.edit_text(
            f"{status_text}\n"
            f"• صور فريدة مضافة: `{len(unique_files)}`\n"
            f"• مكررات مستبعدة: `{skipped_dup}`\n"
            f"• ملفات ZIP مرسلة: `{len(zip_paths)}`"
        )
    except Exception as e:
        await status_msg.edit_text(f"⚠️ تعذر إكمال سحب ZIP:\n`{e}`")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        ACTIVE_EXTRACTIONS.discard(user_id)
        CANCEL_REQUESTS.discard(user_id)


# =====================================
# تحويل GIF إلى حزم ملصقات WebM
# =====================================
async def create_sticker_pack(client: Client, status_msg: Message, user_id: int, chat_id: int, limit: int):
    if not await chat_allowed(chat_id):
        await status_msg.edit_text(BLOCK_MSG)
        return
    if user_id in ACTIVE_EXTRACTIONS:
        await status_msg.reply_text("⚠️ لديك عملية تعمل حالياً.")
        return

    ACTIVE_EXTRACTIONS.add(user_id)
    CANCEL_REQUESTS.discard(user_id)
    is_canceled = False

    try:
        total_anim = await user_app.search_messages_count(chat_id, filter=enums.MessagesFilter.ANIMATION)
        if total_anim == 0:
            await status_msg.edit_text("⚠️ القناة لا تحتوي على صور متحركة (GIF).")
            return

        previously_converted = get_channel_converted_set(chat_id)
        bot_info = await client.get_me()
        chat = await user_app.get_chat(chat_id)

        limit_per_pack = 50
        success_count = 0
        failed_count = 0
        skipped_duplicate = 0
        skipped_already_done = 0
        scanned_anims = 0
        stickers_in_pack = 0
        sent_packs_count = 0

        pack_index = (len(previously_converted) // limit_per_pack) + 1
        current_pack_name = ""
        current_pack_sent = False
        seen_in_current_run = set()
        short_id = "".join(random.choices(string.ascii_lowercase, k=4))

        async for msg in user_app.get_chat_history(chat_id):
            if user_id in CANCEL_REQUESTS:
                is_canceled = True
                break
            if not msg.animation:
                continue

            scanned_anims += 1
            anim_id = msg.animation.file_unique_id

            if anim_id in previously_converted:
                skipped_already_done += 1
                continue
            if anim_id in seen_in_current_run:
                skipped_duplicate += 1
                continue
            seen_in_current_run.add(anim_id)

            downloaded_path = None
            for _ in range(3):
                try:
                    downloaded_path = await user_app.download_media(msg)
                    break
                except FloodWait as fw:
                    await asyncio.sleep(fw.value + 3)
                except Exception:
                    break

            if not downloaded_path or not os.path.exists(downloaded_path):
                failed_count += 1
                continue

            processed_path = downloaded_path + ".webm"
            converted_ok = await convert_gif_to_valid_webm(downloaded_path, processed_path)
            if os.path.exists(downloaded_path):
                os.remove(downloaded_path)

            if not converted_ok or not os.path.exists(processed_path):
                failed_count += 1
                if os.path.exists(processed_path):
                    os.remove(processed_path)
                continue

            added_ok = False
            if stickers_in_pack == 0:
                current_pack_name = f"pk_{short_id}_{abs(chat_id)}_{pack_index}_by_{bot_info.username}"
                title = f"GIFs {pack_index} - {chat.title}"[:64]
                resp = await asyncio.to_thread(create_pack_api, BOT_TOKEN, user_id, current_pack_name, title, "video", processed_path)
            else:
                resp = await asyncio.to_thread(add_to_pack_api, BOT_TOKEN, user_id, current_pack_name, processed_path)

            if resp.get("ok"):
                stickers_in_pack += 1
                success_count += 1
                added_ok = True
                current_pack_sent = False
            else:
                failed_count += 1

            if os.path.exists(processed_path):
                os.remove(processed_path)

            if added_ok:
                previously_converted.add(anim_id)
                add_to_channel_converted(chat_id, anim_id)

            if stickers_in_pack >= limit_per_pack and current_pack_name and not current_pack_sent:
                if await send_pack_sample_immediately(client, status_msg.chat.id, current_pack_name, stickers_in_pack):
                    sent_packs_count += 1
                    current_pack_sent = True
                stickers_in_pack = 0
                pack_index += 1
                current_pack_name = ""

            if limit > 0 and success_count >= limit:
                break
            await asyncio.sleep(1.5)

        if stickers_in_pack > 0 and current_pack_name and not current_pack_sent:
            if await send_pack_sample_immediately(client, status_msg.chat.id, current_pack_name, stickers_in_pack):
                sent_packs_count += 1

        await status_msg.edit_text(
            f"{'🛑 تم الإيقاف' if is_canceled else '🎉 اكتملت العملية'}\n"
            f"📦 حزم: `{sent_packs_count}` | ✅ جديد: `{success_count}` | ⏮️ سابق: `{skipped_already_done}` | ❌ أخطاء: `{failed_count}`"
        )
    finally:
        ACTIVE_EXTRACTIONS.discard(user_id)
        CANCEL_REQUESTS.discard(user_id)


# =====================================
# السحب الشامل مع الاستئناف التلقائي
# =====================================
async def start_extraction(client: Client, message: Message, chat_id: int, media_type: str, label: str, limit_val: int):
    user_id = message.from_user.id
    if not await chat_allowed(chat_id):
        await message.reply_text(BLOCK_MSG)
        return
    if user_id in ACTIVE_EXTRACTIONS:
        await message.reply_text("⚠️ لديك عملية سحب تعمل حالياً.")
        return

    ACTIVE_EXTRACTIONS.add(user_id)
    CANCEL_REQUESTS.discard(user_id)

    resume_key = f"{media_type}_{chat_id}"
    rstate = get_resume_state(resume_key)
    last_msg_id = rstate["last_msg_id"]
    seen_unique_ids = set(rstate["seen_ids"])
    previously_sent_stickers = get_channel_stickers_set(chat_id) if media_type == "sticker" else set()

    status_msg = await message.reply_text(
        f"🚀 جاري استخراج ({'جميع' if limit_val == 0 else limit_val}) من {label}...\n"
        f"♻️ نقطة الاستئناف: `{last_msg_id or 'البداية'}`"
    )

    count = 0
    scanned_messages = 0
    is_canceled = False

    try:
        while True:
            try:
                kwargs = {"chat_id": chat_id}
                if last_msg_id > 0:
                    kwargs["offset_id"] = last_msg_id

                reached_end = True
                async for msg in user_app.get_chat_history(**kwargs):
                    reached_end = False
                    if user_id in CANCEL_REQUESTS:
                        is_canceled = True
                        break

                    last_msg_id = msg.id
                    scanned_messages += 1

                    if limit_val > 0 and count >= limit_val:
                        break

                    if media_type == "comments":
                        if not msg.replies or msg.replies.replies == 0:
                            continue
                        async for reply in user_app.get_discussion_replies(chat_id, msg.id):
                            if user_id in CANCEL_REQUESTS or (limit_val > 0 and count >= limit_val):
                                is_canceled = user_id in CANCEL_REQUESTS
                                break
                            if reply.photo:
                                dl_path = await user_app.download_media(reply)
                                if dl_path and os.path.exists(dl_path):
                                    await client.send_photo(message.chat.id, dl_path, caption=f"💬 {reply.caption or ''}"[:1000])
                                    os.remove(dl_path)
                                    count += 1
                    else:
                        uid = None
                        matched = False
                        if media_type == "photo" and msg.photo:
                            uid, matched = msg.photo.file_unique_id, True
                        elif media_type == "video" and (msg.video or (msg.document and (msg.document.mime_type or "").startswith("video/"))):
                            uid, matched = (msg.video.file_unique_id if msg.video else msg.document.file_unique_id), True
                        elif media_type == "animation" and msg.animation:
                            uid, matched = msg.animation.file_unique_id, True
                        elif media_type == "sticker" and msg.sticker:
                            uid = msg.sticker.set_name or msg.sticker.file_unique_id
                            matched = uid not in previously_sent_stickers
                        elif media_type == "audio" and (msg.audio or msg.voice):
                            uid, matched = (msg.audio.file_unique_id if msg.audio else msg.voice.file_unique_id), True
                        elif media_type == "document" and msg.document and not (msg.document.mime_type or "").startswith("video/"):
                            uid, matched = msg.document.file_unique_id, True

                        if not matched or (uid and uid in seen_unique_ids):
                            continue
                        if uid:
                            seen_unique_ids.add(uid)

                        if media_type == "sticker":
                            await client.send_sticker(message.chat.id, msg.sticker.file_id)
                            count += 1
                            if uid:
                                previously_sent_stickers.add(uid)
                                add_to_channel_stickers(chat_id, uid)
                        else:
                            dl_path = await user_app.download_media(msg)
                            if not dl_path or not os.path.exists(dl_path):
                                continue
                            cap = msg.caption or ""
                            if media_type == "photo":
                                await client.send_photo(message.chat.id, dl_path, caption=cap)
                            elif media_type == "video":
                                await client.send_video(message.chat.id, dl_path, caption=cap)
                            elif media_type == "animation":
                                await client.send_animation(message.chat.id, dl_path, caption=cap)
                            elif media_type == "audio":
                                if msg.voice:
                                    await client.send_voice(message.chat.id, dl_path, caption=cap)
                                else:
                                    await client.send_audio(message.chat.id, dl_path, caption=cap)
                            elif media_type == "document":
                                await client.send_document(message.chat.id, dl_path, caption=cap)
                            os.remove(dl_path)
                            count += 1

                    if scanned_messages % 100 == 0:
                        save_resume_state(
                            resume_key,
                            {
                                "last_msg_id": last_msg_id,
                                "seen_ids": list(seen_unique_ids),
                                "seen_hashes": [],
                                "sent_count": rstate["sent_count"] + count,
                                "completed": False,
                            },
                        )

                if is_canceled or (limit_val > 0 and count >= limit_val) or reached_end:
                    break
            except FloodWait as fw:
                await asyncio.sleep(fw.value + 2)
            except Exception as e:
                err = str(e).lower()
                if any(k in err for k in ("connection", "timeout", "network")):
                    save_resume_state(
                        resume_key,
                        {
                            "last_msg_id": last_msg_id,
                            "seen_ids": list(seen_unique_ids),
                            "seen_hashes": [],
                            "sent_count": rstate["sent_count"] + count,
                            "completed": False,
                        },
                    )
                    await asyncio.sleep(5)
                    continue
                await message.reply_text(f"⚠️ توقفت العملية:\n`{e}`")
                break

        save_resume_state(
            resume_key,
            {
                "last_msg_id": 0 if not is_canceled else last_msg_id,
                "seen_ids": list(seen_unique_ids),
                "seen_hashes": [],
                "sent_count": rstate["sent_count"] + count,
                "completed": not is_canceled,
            },
        )

        await message.reply_text(
            f"{'🛑 تم الإيقاف' if is_canceled else '✅ اكتملت العملية'} — تم إرسال `{count}` عنصر."
        )
    finally:
        ACTIVE_EXTRACTIONS.discard(user_id)
        CANCEL_REQUESTS.discard(user_id)


@bot_app.on_callback_query(filters.regex("^back_channels$") & filters.user(ADMIN_ID))
async def back_to_channels_callback(client: Client, callback: CallbackQuery):
    await callback.answer()
    await list_channels(client, callback.message)


def _serve_health():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    port = int(os.getenv("PORT", "7860"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    print(f"[web] health server on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def _keepalive():
    url = (os.getenv("KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()
    if not url:
        return
    time.sleep(90)
    while True:
        try:
            requests.get(url, timeout=25)
        except Exception as e:
            print(f"[keepalive] {e}", flush=True)
        time.sleep(480)


def main():
    threading.Thread(target=_serve_health, daemon=True).start()
    threading.Thread(target=_keepalive, daemon=True).start()
    print(f"Bot is Running! (FFmpeg: {FFMPEG_BIN})", flush=True)
    compose([user_app, bot_app])


if __name__ == "__main__":
    main()
