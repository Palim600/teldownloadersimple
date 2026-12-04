import asyncio
import inspect
import json
import logging
import os
import re
import shutil
import sys
import time
from types import SimpleNamespace
import urllib.parse
import uuid
import aiohttp
from pyrogram import StopPropagation
from pyrogram.filters import command, regex
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pyrogram.enums import ButtonStyle
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from bot.helper.telegram_helper.filters import CustomFilters
from bot.core.telegram_manager import TgClient
from bot.core.config_manager import Config
from bot.modules.mirror_leech import leech
from bot.modules.ytdlp import ytdl_leech

URL_REGEX = re.compile(r"(https?://\S+|magnet:\?xt=urn:btih:\S+)")
VIDEO_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "soundcloud.com",
    "on.soundcloud.com",
    "reddit.com",
    "twitch.tv",
    "vimeo.com",
    "facebook.com",
    "fb.watch",
    "dailymotion.com",
    "pinterest.com",
    "bilibili.com",
)
DIRECT_ROOT = "/opt/direct_dl"
BOXD_CFG = "/opt/bot_ssh/boxd_api.json"
PROXY_URL = "http://127.0.0.1:10809"
CHUNK_SIZE = 25 * 1024 * 1024  # 25MB per chunk

MODE_TTL = 600  # 10 minutes
PENDING_MODE: dict[int, tuple[str, float]] = {}

BTN_YOUTUBE = "▶️ YouTube"
BTN_INSTA = "📸 Instagram"
BTN_TWITTER = "𝕏 Twitter / X"
BTN_SOUNDCLOUD = "☁️ SoundCloud"
BTN_TIKTOK = "🎵 TikTok / Reddit"
BTN_TORRENT = "🧲 تورنت / لینک"
BTN_BOXD = "🌐 بالای ۲ گیگ (Boxd)"
BTN_STATUS = "📊 وضعیت"
BTN_SETTINGS = "⚙️ تنظیمات"
BTN_CANCEL = "❌ لغو"

PLATFORM_VIDEO_PROMPTS = {
    "youtube": "▶️ حالت YouTube انتخاب شد.\nحالا لینک رو بفرست تا مقصدش (تلگرام یا لینک مستقیم Boxd) رو انتخاب کنی:",
    "instagram": "📸 حالت Instagram انتخاب شد.\nحالا لینک پست یا ریلز رو بفرست تا مقصدش رو انتخاب کنی:",
    "twitter": "𝕏 حالت Twitter / X انتخاب شد.\nحالا لینک توییت رو بفرست تا مقصدش رو انتخاب کنی:",
    "soundcloud": "☁️ حالت SoundCloud انتخاب شد.\nحالا لینک آهنگ یا پادکست رو بفرست تا مقصدش رو انتخاب کنی:",
    "tiktok": "🎵 حالت TikTok / Reddit انتخاب شد.\nحالا لینک ویدیو رو بفرست تا مقصدش رو انتخاب کنی:",
}

MAIN_MENU_TEXT = (
    "🎛 پنل دانلودر\n\n"
    "• یکی از پلتفرم‌های زیر را انتخاب کن یا مستقیم لینک بفرست.\n"
    "• برای فایل‌های بالای ۲ گیگابایت، دکمه «🌐 بالای ۲ گیگ (Boxd)» را بزن."
)

MAIN_INLINE_KB = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton(BTN_YOUTUBE, callback_data="qm:set:video:youtube", style=ButtonStyle.DANGER),
            InlineKeyboardButton(BTN_INSTA, callback_data="qm:set:video:instagram", style=ButtonStyle.PRIMARY),
        ],
        [
            InlineKeyboardButton(BTN_TWITTER, callback_data="qm:set:video:twitter", style=ButtonStyle.PRIMARY),
            InlineKeyboardButton(BTN_SOUNDCLOUD, callback_data="qm:set:video:soundcloud", style=ButtonStyle.DANGER),
        ],
        [
            InlineKeyboardButton(BTN_TIKTOK, callback_data="qm:set:video:tiktok", style=ButtonStyle.PRIMARY),
            InlineKeyboardButton(BTN_TORRENT, callback_data="qm:set:file:torrent", style=ButtonStyle.PRIMARY),
        ],
        [
            InlineKeyboardButton(BTN_BOXD, callback_data="qm:set:boxd", style=ButtonStyle.SUCCESS),
        ],
        [
            InlineKeyboardButton(BTN_STATUS, callback_data="qm:status", style=ButtonStyle.PRIMARY),
            InlineKeyboardButton(BTN_SETTINGS, callback_data="qm:settings", style=ButtonStyle.SUCCESS),
        ],
    ]
)

BACK_TO_HOME_KB = InlineKeyboardMarkup(
    [[InlineKeyboardButton("🔙 بازگشت به منوی اصلی", callback_data="qm:home", style=ButtonStyle.DANGER)]]
)

SETTINGS_INLINE_KB = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton("⚙️ تنظیمات من", callback_data="qm:uset", style=ButtonStyle.SUCCESS),
            InlineKeyboardButton("🛠 تنظیمات ربات", callback_data="qm:bset", style=ButtonStyle.DANGER),
        ],
        [
            InlineKeyboardButton("📖 راهنما", callback_data="qm:help", style=ButtonStyle.PRIMARY),
        ],
        [
            InlineKeyboardButton("🔙 بازگشت به منوی اصلی", callback_data="qm:home", style=ButtonStyle.DANGER),
        ],
    ]
)

MENU_MESSAGE_IDS: dict[tuple[int, int], int] = {}


def _fmt_size(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.2f} {unit}"
        num /= 1024


def _dir_size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _load_boxd_cfg() -> tuple[str, str]:
    with open(BOXD_CFG, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data["url"].rstrip("/"), data["token"]


def _pop_mode(user_id: int) -> str | None:
    item = PENDING_MODE.pop(user_id, None)
    if not item:
        return None
    mode, ts = item
    if time.monotonic() - ts > MODE_TTL:
        return None
    return mode


async def send_colored_buttons(
    client,
    chat_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
    reply_to: int | None = None,
):
    return await client.send_message(
        chat_id=chat_id,
        text=text,
        disable_web_page_preview=True,
        reply_markup=keyboard,
        reply_to_message_id=reply_to,
    )


async def edit_colored_buttons(
    client,
    chat_id: int,
    message_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
):
    return await client.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        disable_web_page_preview=True,
        reply_markup=keyboard,
    )


async def _run_handler(fn, client, message):
    res = fn(client, message)
    if inspect.iscoroutine(res):
        await res


async def _show_main_menu(
    client,
    chat_id: int,
    user_id: int,
    reply_to: int | None = None,
    message_id: int | None = None,
):
    key = (chat_id, user_id)
    target_id = message_id if message_id is not None else MENU_MESSAGE_IDS.get(key)
    if target_id is not None:
        try:
            await edit_colored_buttons(
                client, chat_id, target_id, MAIN_MENU_TEXT, MAIN_INLINE_KB
            )
        except MessageNotModified:
            pass
        except Exception:
            MENU_MESSAGE_IDS.pop(key, None)
            target_id = None
        if target_id is not None:
            MENU_MESSAGE_IDS[key] = target_id
            return target_id

    menu_msg = await send_colored_buttons(
        client, chat_id, MAIN_MENU_TEXT, MAIN_INLINE_KB, reply_to=reply_to
    )
    MENU_MESSAGE_IDS[key] = menu_msg.id
    return menu_msg.id


async def quick_start_menu(client, message):
    if not message.from_user or not (await CustomFilters.authorized(client, message)):
        return
    PENDING_MODE.pop(message.from_user.id, None)
    api_base = "https:" + f"//api.telegram.org/bot{Config.BOT_TOKEN}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{api_base}/deleteMyCommands", json={}):
                pass
            async with session.post(
                f"{api_base}/setChatMenuButton",
                json={"chat_id": message.chat.id, "menu_button": {"type": "default"}},
            ):
                pass
            async with session.post(
                f"{api_base}/sendMessage",
                json={
                    "chat_id": message.chat.id,
                    "text": "⏳",
                    "reply_markup": {"remove_keyboard": True},
                },
            ) as resp:
                rm_res = await resp.json()
                msg_id = rm_res.get("result", {}).get("message_id")
                if rm_res.get("ok") and msg_id:
                    async with session.post(
                        f"{api_base}/deleteMessage",
                        json={"chat_id": message.chat.id, "message_id": msg_id},
                    ):
                        pass
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Failed to clean Telegram Menu/keyboard before showing quick menu: %s", e
        )
    await send_colored_buttons(
        client,
        message.chat.id,
        MAIN_MENU_TEXT,
        MAIN_INLINE_KB,
        reply_to=message.id,
    )
    raise StopPropagation


async def _upload_file_chunked(
    session: aiohttp.ClientSession,
    base_url: str,
    token: str,
    job_id: str,
    rel_path: str,
    local_path: str,
    on_progress,
):
    file_size = os.path.getsize(local_path)
    enc_rel = urllib.parse.quote(rel_path, safe="/")
    offset = 0

    with open(local_path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk and file_size > 0:
                break
            for attempt in range(5):
                try:
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "X-Job-Id": job_id,
                        "X-Rel-Path": enc_rel,
                        "X-Offset": str(offset),
                    }
                    async with session.post(
                        f"{base_url}/api/upload",
                        data=chunk,
                        headers=headers,
                    ) as resp:
                        if resp.status == 200:
                            break
                        err_txt = await resp.text()
                        raise RuntimeError(f"HTTP {resp.status}: {err_txt[:150]}")
                except Exception:
                    if attempt == 4:
                        raise
                    await asyncio.sleep(2 * (attempt + 1))

            offset += len(chunk)
            await on_progress(len(chunk))
            if file_size == 0:
                break


async def _run_boxd_job(client, chat_id: int, status_msg, reply_to_id: int, link: str):
    job_id = uuid.uuid4().hex[:8]
    job_dir = os.path.join(DIRECT_ROOT, job_id)
    os.makedirs(job_dir, exist_ok=True)
    is_video = any(d in link.lower() for d in VIDEO_DOMAINS)

    try:
        if is_video:
            cmd = [
                sys.executable,
                "-m",
                "yt_dlp",
                "--proxy",
                PROXY_URL,
                "--no-playlist",
                "-P",
                job_dir,
                "-o",
                "%(title).80s.%(ext)s",
                link,
            ]
        else:
            cmd = [
                "/usr/bin/aria2c",
                "-d",
                job_dir,
                "--seed-time=0",
                "--file-allocation=none",
                "--max-connection-per-server=8",
                "--split=8",
                "--enable-dht=true",
                "--bt-enable-lpd=true",
                "--enable-peer-exchange=true",
                "--bt-stop-timeout=300",
                "--summary-interval=0",
                link,
            ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        last_update = 0.0
        while proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                now = time.monotonic()
                if now - last_update >= 8.0:
                    sz = _fmt_size(_dir_size(job_dir))
                    try:
                        await status_msg.edit_text(
                            f"⏳ در حال دانلود روی سرور...\n📦 حجم دریافت‌شده: {sz}"
                        )
                    except Exception:
                        pass
                    last_update = now

        if proc.returncode != 0:
            err = (await proc.stdout.read()).decode(errors="ignore")[-400:]
            await status_msg.edit_text(f"❌ خطا در دانلود:\n{err}")
            return

        files_info = []
        for root, _, files in os.walk(job_dir):
            for fname in files:
                if fname.endswith(".aria2") or fname.startswith("."):
                    continue
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, job_dir).replace(os.sep, "/")
                files_info.append((rel, full, os.path.getsize(full)))

        if not files_info:
            await status_msg.edit_text("❌ هیچ فایلی دانلود نشد.")
            return

        files_info.sort(key=lambda x: x[2], reverse=True)
        total_bytes = sum(x[2] for x in files_info)
        total_sz = _fmt_size(total_bytes)

        base_url, token = _load_boxd_cfg()
        sent_bytes = 0
        last_up_edit = 0.0

        async def on_progress(delta: int):
            nonlocal sent_bytes, last_up_edit
            sent_bytes += delta
            now = time.monotonic()
            if now - last_up_edit >= 6.0 or sent_bytes >= total_bytes:
                pct = int((sent_bytes / max(total_bytes, 1)) * 100)
                try:
                    await status_msg.edit_text(
                        f"📤 در حال انتقال به سرور Boxd... ({pct}%)\n"
                        f"📦 {_fmt_size(sent_bytes)} / {total_sz}"
                    )
                except Exception:
                    pass
                last_up_edit = now

        await status_msg.edit_text(
            f"📤 دانلود کامل شد ({total_sz}). شروع انتقال به Boxd..."
        )

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for rel, full, _ in files_info:
                await _upload_file_chunked(
                    session, base_url, token, job_id, rel, full, on_progress
                )

        lines = [
            f"✅ فایل با موفقیت به Boxd منتقل شد و از سرور پاک شد.\n📦 حجم کل: {total_sz}\n"
        ]
        for rel, _, sz in files_info[:15]:
            enc = urllib.parse.quote(rel, safe="/")
            lines.append(
                f"📄 {os.path.basename(rel)} ({_fmt_size(sz)})\n🔗 {base_url}/{job_id}/{enc}\n"
            )
        if len(files_info) > 15:
            lines.append(f"... و {len(files_info) - 15} فایل دیگر.")

        final_text = "\n".join(lines)[:3900]
        try:
            await status_msg.delete()
        except Exception:
            pass

        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🗑 حذف فایل از Boxd", callback_data=f"qm:delboxd:{job_id}", style=ButtonStyle.DANGER)]]
        )
        await send_colored_buttons(client, chat_id, final_text, kb, reply_to=reply_to_id)

    except Exception as e:
        try:
            await status_msg.edit_text(f"❌ خطا در انتقال به Boxd:\n{str(e)[:400]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


async def quick_link_menu(client, message):
    if not message.from_user or not (await CustomFilters.authorized(client, message)):
        return
    match = URL_REGEX.search(message.text or "")
    if not match:
        return
    link = match.group(1)
    mode = _pop_mode(message.from_user.id)

    if mode == "direct_boxd":
        status_msg = await message.reply_text(
            "⏳ شروع دانلود روی سرور برای انتقال مستقیم به Boxd..."
        )
        asyncio.create_task(
            _run_boxd_job(client, message.chat.id, status_msg, message.id, link)
        )
        raise StopPropagation

    is_video = (mode == "platform_video") or (
        mode is None and any(d in link.lower() for d in VIDEO_DOMAINS)
    )
    if is_video:
        text = "🎬 لینک رسانه‌ای دریافت شد؛ چطور تحویل بدم؟"
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📥 ارسال در تلگرام", callback_data="qm:yl", style=ButtonStyle.PRIMARY),
                    InlineKeyboardButton("🌐 لینک مستقیم (Boxd)", callback_data="qm:boxd", style=ButtonStyle.SUCCESS),
                ],
                [InlineKeyboardButton(BTN_CANCEL, callback_data="qm:cancel", style=ButtonStyle.DANGER)],
            ]
        )
    else:
        text = (
            "🧲 لینک مگنت دریافت شد؛ چطور تحویل بدم؟"
            if link.startswith("magnet:")
            else "🔗 لینک فایل دریافت شد؛ چطور تحویل بدم؟"
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📥 ارسال در تلگرام", callback_data="qm:l", style=ButtonStyle.PRIMARY),
                    InlineKeyboardButton("📂 انتخاب فایل تورنت", callback_data="qm:ls", style=ButtonStyle.PRIMARY),
                ],
                [
                    InlineKeyboardButton("🌐 لینک مستقیم (Boxd)", callback_data="qm:boxd", style=ButtonStyle.SUCCESS),
                    InlineKeyboardButton(BTN_CANCEL, callback_data="qm:cancel", style=ButtonStyle.DANGER),
                ],
            ]
        )
    await send_colored_buttons(
        client, message.chat.id, text, keyboard, reply_to=message.id
    )
    raise StopPropagation


async def quick_menu_callback(client, query):
    try:
        await query.answer()
    except Exception as e:
        logging.getLogger(__name__).warning("Failed to acknowledge quick-menu callback: %s", e)

    message = query.message
    if not query.from_user or message is None:
        raise StopPropagation

    auth_update = SimpleNamespace(
        from_user=query.from_user,
        sender_chat=None,
        chat=message.chat,
        message_thread_id=getattr(message, "message_thread_id", None),
        topic_message=getattr(message, "topic_message", False),
    )
    if not await CustomFilters.authorized(client, auth_update):
        try:
            await message.reply_text("⛔️ دسترسی ندارید.")
        except Exception as e:
            logging.getLogger(__name__).warning("Failed to report unauthorized quick-menu callback: %s", e)
        raise StopPropagation

    uid = query.from_user.id
    chat_id = query.message.chat.id
    menu_key = (chat_id, uid)
    action = query.data.split(":", 1)[1]

    if action == "home":
        PENDING_MODE.pop(uid, None)
        MENU_MESSAGE_IDS[menu_key] = query.message.id
        await edit_colored_buttons(
            client, chat_id, query.message.id, MAIN_MENU_TEXT, MAIN_INLINE_KB
        )
        raise StopPropagation

    if action.startswith("set:"):
        parts = action.split(":")
        if len(parts) == 3 and parts[1] == "video":
            key = parts[2]
            mode = "platform_video"
            msg_txt = PLATFORM_VIDEO_PROMPTS.get(key)
            if msg_txt is None:
                await query.message.edit_text("❌ پلتفرم نامعتبر است.", reply_markup=BACK_TO_HOME_KB)
                raise StopPropagation
        elif len(parts) == 3 and parts[1] == "file" and parts[2] == "torrent":
            mode = "platform_file"
            msg_txt = (
                "🧲 حالت تورنت / لینک مستقیم انتخاب شد.\n"
                "حالا لینک مگنت یا فایل رو بفرست تا مقصدش رو انتخاب کنی:"
            )
        elif len(parts) == 2 and parts[1] == "boxd":
            mode = "direct_boxd"
            msg_txt = (
                "🌐 حالت بالای ۲ گیگ (Boxd) انتخاب شد.\n"
                "هر لینکی بفرستی، بلافاصله دانلود میشه و لینک مستقیم Boxd تحویل میده:"
            )
        else:
            await query.message.edit_text("❌ گزینه نامعتبر است.", reply_markup=BACK_TO_HOME_KB)
            raise StopPropagation

        PENDING_MODE[uid] = (mode, time.monotonic())
        MENU_MESSAGE_IDS[menu_key] = query.message.id
        await edit_colored_buttons(
            client, chat_id, query.message.id, msg_txt, BACK_TO_HOME_KB
        )
        raise StopPropagation

    if action == "settings":
        await edit_colored_buttons(
            client,
            chat_id,
            query.message.id,
            "⚙️ بخش تنظیمات و راهنما:",
            SETTINGS_INLINE_KB,
        )
        raise StopPropagation

    if action == "cancel":
        PENDING_MODE.pop(uid, None)
        MENU_MESSAGE_IDS[menu_key] = query.message.id
        await edit_colored_buttons(
            client, chat_id, query.message.id, MAIN_MENU_TEXT, MAIN_INLINE_KB
        )
        raise StopPropagation

    if action.startswith("delboxd:"):
        job_id = action.split(":", 1)[1]
        if not re.fullmatch(r"[a-f0-9]{8}", job_id):
            raise StopPropagation
        try:
            base_url, token = _load_boxd_cfg()
            async with aiohttp.ClientSession() as session:
                await session.post(
                    f"{base_url}/api/delete",
                    headers={"Authorization": f"Bearer {token}", "X-Job-Id": job_id},
                )
            await query.message.edit_text("🗑 فایل از روی سرور Boxd پاک شد.")
        except Exception as e:
            await query.message.edit_text(f"❌ خطا در حذف فایل از Boxd:\n{str(e)[:200]}")
        raise StopPropagation

    orig = query.message.reply_to_message
    if orig is None and query.message.reply_to_message_id:
        orig = await client.get_messages(query.message.chat.id, query.message.reply_to_message_id)

    if action in ("status", "uset", "bset", "help"):
        from bot.modules.status import task_status
        from bot.modules.users_settings import send_user_settings
        from bot.modules.bot_settings import send_bot_settings
        from bot.modules.help import bot_help

        mapping = {
            "status": task_status,
            "uset": send_user_settings,
            "bset": send_bot_settings,
            "help": bot_help,
        }
        target_msg = orig or query.message
        await _run_handler(mapping[action], client, target_msg)
        raise StopPropagation

    if action not in ("boxd", "yl", "l", "ls"):
        await query.message.edit_text(
            "❌ گزینه نامعتبر است.", reply_markup=BACK_TO_HOME_KB
        )
        raise StopPropagation

    if not orig:
        await query.message.edit_text(
            "❌ پیام اصلی لینک پیدا نشد؛ دوباره لینک رو بفرست.",
            reply_markup=BACK_TO_HOME_KB,
        )
        raise StopPropagation

    match = URL_REGEX.search(orig.text or orig.caption or "")
    if not match:
        await query.message.edit_text(
            "❌ لینک معتبری در پیام پیدا نشد.", reply_markup=BACK_TO_HOME_KB
        )
        raise StopPropagation
    link = match.group(1)

    if action == "boxd":
        await query.message.edit_text(
            "⏳ شروع دانلود روی سرور برای انتقال به Boxd..."
        )
        asyncio.create_task(
            _run_boxd_job(client, chat_id, query.message, orig.id, link)
        )
        raise StopPropagation

    await query.message.delete()
    if action == "yl":
        orig.text = f"/yl {link}"
        orig.command = ["yl", link]
        await _run_handler(ytdl_leech, client, orig)
    elif action == "l":
        orig.text = f"/l {link}"
        orig.command = ["l", link]
        await _run_handler(leech, client, orig)
    elif action == "ls":
        orig.text = f"/l {link} -s"
        orig.command = ["l", link, "-s"]
        await _run_handler(leech, client, orig)

    raise StopPropagation


def register_quick_menu():
    TgClient.bot.add_handler(
        MessageHandler(
            quick_start_menu,
            filters=command(["start"]),
        ),
        group=-1,
    )
    TgClient.bot.add_handler(
        MessageHandler(
            quick_link_menu,
            filters=regex(r"(?s)^(?!\/).*(https?://\S+|magnet:\?xt=urn:btih:\S+)"),
        ),
        group=1,
    )
    TgClient.bot.add_handler(
        CallbackQueryHandler(
            quick_menu_callback,
            filters=regex(r"^qm:"),
        ),
        group=-1,
    )
