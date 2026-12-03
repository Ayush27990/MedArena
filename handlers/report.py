"""
Question reports

  Player taps "🚩 Report question"  -> the question is sent to the admin's private chat
  Admin taps "✅ Keep" or "🗑 Delete" (delete asks for confirmation)

The report goes to AUTO_ADMIN_ID if set, otherwise the first id in ADMIN_IDS.
"""

import asyncio
import logging
import os
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from config import ADMIN_IDS
from services.database import (
    get_mcq_by_id, delete_mcq, add_report, remove_report, resolve_reports
)

logger = logging.getLogger(__name__)
_lock = asyncio.Lock()   # two players reporting at once must not send two messages


def _admin_id():
    raw = os.getenv("AUTO_ADMIN_ID", "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return ADMIN_IDS[0] if ADMIN_IDS else None


def _review_kb(mcq_id: int):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Keep", callback_data=f"rep_keep:{mcq_id}"),
        InlineKeyboardButton("🗑 Delete", callback_data=f"rep_del:{mcq_id}"),
    ]])


def _review_text(mcq, reporter: str) -> str:
    lines = [f"🚩 Reported question #{mcq['id']}", f"Reported by: {reporter}", "",
             str(mcq["question"]), ""]
    for letter in "abcde":
        option = mcq.get("option_" + letter)
        if option:
            lines.append(f"{letter.upper()}. {option}")
    lines += ["", f"Marked correct: {mcq['correct']}"]
    if mcq.get("explanation"):
        lines += ["", "📖 " + mcq["explanation"]]
    return "\n".join(lines)[:4000]


async def _report(query, context, mcq_id: int):
    user = query.from_user
    admin_id = _admin_id()
    async with _lock:
        mcq = await get_mcq_by_id(mcq_id)
        if not mcq:
            await query.answer("This question was already removed.")
            return
        status = await add_report(mcq_id, user.id)
        if status == "duplicate":
            await query.answer("You already reported this question.")
            return
        if status == "first":
            try:
                if mcq.get("image_file_id"):
                    await context.bot.send_photo(admin_id, mcq["image_file_id"])
                await context.bot.send_message(
                    admin_id, _review_text(mcq, user.full_name or str(user.id)),
                    reply_markup=_review_kb(mcq_id))
            except Exception:
                logger.exception("Could not send the report to the admin")
                await remove_report(mcq_id, user.id)
                await query.answer("Could not send the report. Please try again.", show_alert=True)
                return
    await query.answer("🚩 Reported. The admin will review it.", show_alert=True)


async def report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    action, _, raw = query.data.partition(":")
    if not raw.isdigit():
        await query.answer()
        return
    mcq_id = int(raw)

    if action == "rep_q":
        await _report(query, context, mcq_id)
        return

    if query.from_user.id not in ADMIN_IDS and query.from_user.id != _admin_id():
        await query.answer("Admins only", show_alert=True)
        return

    if not await get_mcq_by_id(mcq_id):
        await query.answer("This question is already deleted.")
        await query.edit_message_reply_markup(None)
        return

    if action == "rep_del":
        await query.answer()
        await query.edit_message_reply_markup(InlineKeyboardMarkup([[
            InlineKeyboardButton("⚠️ Yes, delete", callback_data=f"rep_yes:{mcq_id}"),
            InlineKeyboardButton("↩ Back", callback_data=f"rep_back:{mcq_id}"),
        ]]))
    elif action == "rep_back":
        await query.answer()
        await query.edit_message_reply_markup(_review_kb(mcq_id))
    elif action == "rep_yes":
        await delete_mcq(mcq_id)
        await query.answer("Deleted")
        await query.edit_message_text(f"🗑 Question #{mcq_id} deleted from the question bank.")
    elif action == "rep_keep":
        count = await resolve_reports(mcq_id)
        await query.answer("Kept")
        await query.edit_message_text(f"✅ Question #{mcq_id} kept ({count} report(s) closed).")
    else:
        await query.answer()
