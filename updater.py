"""Fast-forward CloudDock and finish the progress message after restart."""

import asyncio
import os
from pathlib import Path
import subprocess

from telegram.error import BadRequest, Forbidden, TelegramError

ROOT = Path(__file__).resolve().parent


async def git(*args):
    result = await asyncio.to_thread(
        subprocess.run, ["git", *args], cwd=ROOT, timeout=60, check=True, capture_output=True,
        text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout.strip()


def progress(percent, stage):
    width = 20
    filled = percent * width // 100
    return f"🔄 آپدیت CloudDock\n{'█' * filled}{'░' * (width - filled)} {percent}٪\n{stage}"


async def update(message, context, db):
    if os.getenv("CLOUDDOCK_ENABLE_UPDATE", "1") != "1":
        await message.reply_text("آپدیت در تنظیمات سرویس فعال نشده.")
        return
    msg = await message.reply_text(progress(0, "در حال بررسی مخزن"))
    percent = 0

    async def show(value, title):
        nonlocal percent
        percent = value
        try:
            await msg.edit_text(progress(value, title))
        except TelegramError:
            pass

    try:
        if await git("status", "--porcelain"):
            raise ValueError("dirty worktree")
        old = await git("rev-parse", "HEAD")
        upstream = await git("rev-parse", "--symbolic-full-name", "@{upstream}")
        if not upstream.startswith("refs/remotes/origin/"):
            raise ValueError("unexpected upstream")
        await show(25, "در حال دریافت نسخه")
        await git("fetch", "--", "origin")
        revision = await git("rev-parse", upstream)
        await show(50, "در حال بررسی فایل‌های نسخه")
        for path in ("bot.py", "store.py", "providers.py", "updater.py", "pricing.py", "tariff_catalog.py"):
            compile(await git("show", f"{revision}:{path}"), path, "exec")
        await show(75, "در حال اعمال نسخه")
        await git("merge", "--ff-only", revision)
        current = await git("rev-parse", "HEAD")
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError):
        await show(percent, "❌ آپدیت ناموفق بود. وضعیت مخزن و دسترسی Git را بررسی کن.")
        return
    if current == old:
        await show(100, "✅ ربات به‌روز است.")
        return
    with db:
        db.execute("INSERT OR REPLACE INTO update_message VALUES (1, ?, ?, ?)",
                   (msg.chat_id, msg.message_id, current))
    try:
        await show(90, "در انتظار راه‌اندازی دوباره")
    finally:
        context.application.stop_running()


async def finish(context):
    db = context.bot_data["shop"]["db"]
    row = db.execute("SELECT chat_id, message_id, revision FROM update_message WHERE id=1").fetchone()
    if not row:
        context.job.schedule_removal()
        return
    chat, message, expected = row
    try:
        if await git("rev-parse", "HEAD") != expected:
            text = "⚠️ راه‌اندازی نسخهٔ مورد انتظار تأیید نشد."
        else:
            text = progress(100, "✅ نسخهٔ جدید اجرا شد.")
        try:
            await context.bot.edit_message_text(chat_id=chat, message_id=message, text=text)
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                await context.bot.send_message(chat, text)
    except Forbidden:
        pass
    except (TelegramError, OSError, subprocess.SubprocessError):
        return
    with db:
        db.execute("DELETE FROM update_message WHERE id=1 AND chat_id=? AND message_id=? AND revision=?", tuple(row))
    context.job.schedule_removal()
