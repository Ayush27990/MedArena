"""
Question reports

  Player taps "🚩 Report question"  -> the question is sent to the admin's private chat
  Admin taps "✅ Keep" or "🗑 Delete" (delete asks for confirmation)
  Or "🔍 Reassess" with Gemini / Groq. A suggested fix is saved only after "💾 Save fix".

The report goes to AUTO_ADMIN_ID if set, otherwise the first id in ADMIN_IDS.
"""

import asyncio
import logging
import os
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from config import ADMIN_IDS
from services.database import (
    get_mcq_by_id, delete_mcq, update_mcq, add_report, remove_report, resolve_reports
)
from services.gemini_service import reassess_mcq, GeminiError, PROVIDER_LABELS
from handlers.generate import download_file

logger = logging.getLogger(__name__)
_lock = asyncio.Lock()   # two players reporting at once must not send two messages


def _admin_id():
    raw = os.getenv("AUTO_ADMIN_ID", "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return ADMIN_IDS[0] if ADMIN_IDS else None


def _review_kb(mcq_id: int, has_fix: bool = False):
    rows = [[InlineKeyboardButton("💾 Save fix", callback_data=f"rep_save:{mcq_id}")]] if has_fix else []
    rows.append([
        InlineKeyboardButton("🔍 Reassess · Gemini", callback_data=f"rep_vg:{mcq_id}"),
        InlineKeyboardButton("🔍 Reassess · Groq", callback_data=f"rep_vo:{mcq_id}"),
    ])
    rows.append([
        InlineKeyboardButton("✅ Keep as is", callback_data=f"rep_keep:{mcq_id}"),
        InlineKeyboardButton("🗑 Delete", callback_data=f"rep_del:{mcq_id}"),
    ])
    return InlineKeyboardMarkup(rows)


def _review_text(mcq, head: str, note: str = "") -> str:
    lines = [f"🚩 Reported question #{mcq['id']}"]
    if head:
        lines.append(head)
    lines += ["", str(mcq["question"]), ""]
    for letter in "abcde":
        option = mcq.get("option_" + letter)
        if option:
            lines.append(f"{letter.upper()}. {option}")
    lines += ["", f"Marked correct: {mcq['correct']}"]
    if mcq.get("explanation"):
        lines += ["", "📖 " + mcq["explanation"]]
    tail = ("\n\n" + note) if note else ""
    return "\n".join(lines)[:4000 - len(tail)] + tail    # never cut off the AI's note


def _fixes(context) -> dict:
    """Suggested fixes waiting for "Save fix" (forgotten if the bot restarts)."""
    return context.bot_data.setdefault("report_fixes", {})


def _busy(context) -> set:
    return context.bot_data.setdefault("report_busy", set())


async def _reassess(query, context, mcq, provider: str):
    mcq_id, label = mcq["id"], PROVIDER_LABELS[provider]
    if mcq.get("option_e"):
        await query.answer("Reassess works only on 4-option questions.", show_alert=True)
        return
    _busy(context).add(mcq_id)          # set before any await: blocks double taps
    try:
        await query.answer(f"Reassessing with {label}…")
        await query.edit_message_text(_review_text(mcq, "", f"⏳ Reassessing with {label}…"))
        _fixes(context).pop(mcq_id, None)
        old = {"question": mcq["question"], "options": [mcq["option_" + c] for c in "abcd"],
               "correct": mcq["correct"], "explanation": mcq.get("explanation") or ""}
        shown, has_fix = mcq, False
        try:
            image = None
            if mcq.get("image_file_id"):
                image = await download_file(context.bot, mcq["image_file_id"])
            fixed, ai_note = await reassess_mcq(old, provider=provider, image=image, bank=True)
            changed = any(fixed[k] != old[k] for k in ("question", "options", "correct"))
            if changed:
                new = {"question": fixed["question"], "correct": fixed["correct"],
                       "explanation": fixed["explanation"] or old["explanation"]}
                new.update({"option_" + c: o for c, o in zip("abcd", fixed["options"])})
                _fixes(context)[mcq_id] = {"base": dict(mcq), "new": new}
                shown, has_fix = {**dict(mcq), **new}, True
                what = (f"answer {old['correct']} → {fixed['correct']}" if fixed["correct"] != old["correct"]
                        else "question/options corrected")
                note = f"🔍 {label} suggests a fix ({what}). Shown above, NOT saved yet."
            else:
                note = f"🔍 {label} re-checked: ✅ answer looks correct"
            if ai_note:
                note += "\n" + ai_note
        except GeminiError as e:
            note = f"⚠️ {label} could not do that: {e}"
        except Exception:
            logger.exception("report reassess crashed")
            note = f"⚠️ {label} failed. Please try again."
        await query.edit_message_text(_review_text(shown, "", note),
                                      reply_markup=_review_kb(mcq_id, has_fix))
    finally:
        _busy(context).discard(mcq_id)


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
                    admin_id, _review_text(mcq, f"Reported by: {user.full_name or user.id}"),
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

    if mcq_id in _busy(context):
        await query.answer("Still reassessing, please wait.")
        return

    mcq = await get_mcq_by_id(mcq_id)
    if not mcq:
        await query.answer("This question is already deleted.")
        await query.edit_message_reply_markup(None)
        return

    if action in ("rep_vg", "rep_vo"):
        await _reassess(query, context, mcq, "gemini" if action == "rep_vg" else "other")
    elif action == "rep_save":
        fix = _fixes(context).pop(mcq_id, None)
        if not fix or fix["base"] != dict(mcq):
            await query.answer("This suggestion has expired. Reassess again.", show_alert=True)
            return
        for field, value in fix["new"].items():
            if value != mcq[field]:
                await update_mcq(mcq_id, field, value)
        await resolve_reports(mcq_id)
        await query.answer("Saved")
        await query.edit_message_text(_review_text({**dict(mcq), **fix["new"]}, "", "💾 Fix saved to the question bank."))
    elif action == "rep_del":
        await query.answer()
        await query.edit_message_reply_markup(InlineKeyboardMarkup([[
            InlineKeyboardButton("⚠️ Yes, delete", callback_data=f"rep_yes:{mcq_id}"),
            InlineKeyboardButton("↩ Back", callback_data=f"rep_back:{mcq_id}"),
        ]]))
    elif action == "rep_back":
        await query.answer()
        await query.edit_message_reply_markup(_review_kb(mcq_id, mcq_id in _fixes(context)))
    elif action == "rep_yes":
        await delete_mcq(mcq_id)
        await query.answer("Deleted")
        await query.edit_message_text(f"🗑 Question #{mcq_id} deleted from the question bank.")
    elif action == "rep_keep":
        _fixes(context).pop(mcq_id, None)
        count = await resolve_reports(mcq_id)
        await query.answer("Kept")
        await query.edit_message_text(f"✅ Question #{mcq_id} kept ({count} report(s) closed).")
    else:
        await query.answer()
