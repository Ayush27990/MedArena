"""
Admin: /recategorize

1. Moves questions tagged "Other" (or with no subject) into a real subject.
2. Finds "integrated" questions (a question that really touches a second subject,
   e.g. a Pharmacology question about a Pathology disease) and remembers those
   extra subjects in the related_subjects column.

After this, practising a subject in /quiz, battles and tournaments also pulls the
integrated questions that are relevant to it.

Safe to run again any time: it only touches questions that still need work
(subject Other/empty, or related subjects not worked out yet).
"""

import json
import asyncio
import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from config import ADMIN_IDS, SUBJECTS, GROQ_MODEL_SMART
from services.database import get_pool
from services.ai_service import _call_groq

logger = logging.getLogger(__name__)

REAL_SUBJECTS = [s for s in SUBJECTS if s != "Other"]
BATCH = 8
_running = False
_task = None   # keeps the background job alive


async def _todo_rows():
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT id, question, option_a, option_b, option_c, option_d, subject "
            "FROM mcqs "
            "WHERE subject IS NULL OR subject = '' OR subject = 'Other' "
            "   OR related_subjects IS NULL "
            "ORDER BY id")


def _clean(text, n):
    return " ".join(str(text or "").split())[:n]


def _prompt(batch):
    lines = []
    for r in batch:
        lines.append(
            "[" + str(r["id"]) + "] " + _clean(r["question"], 400)
            + " | A. " + _clean(r["option_a"], 80)
            + " B. " + _clean(r["option_b"], 80)
            + " C. " + _clean(r["option_c"], 80)
            + " D. " + _clean(r["option_d"], 80))
    return (
        "You are a medical education expert (NEET PG). For every MCQ below decide:\n"
        "- \"subject\": the ONE main subject, exactly one of: " + ", ".join(REAL_SUBJECTS) + "\n"
        "- \"related\": 0 to 2 OTHER subjects from the same list that the question genuinely "
        "integrates (for example a pharmacology question about the treatment of a pathology "
        "condition). Use [] for a normal single-subject question. Never repeat the main subject.\n"
        "Reply ONLY with a JSON array, no markdown, like:\n"
        "[{\"id\": 12, \"subject\": \"Pathology\", \"related\": [\"Pharmacology\"]}]\n\n"
        "MCQs:\n" + "\n".join(lines))


def _parse(raw):
    raw = raw.replace("```json", "").replace("```", "").strip()
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1:
        return []
    return json.loads(raw[start:end + 1])


async def _classify(batch):
    """Returns {id: (subject, [related])} for the questions the AI answered properly."""
    for attempt in range(2):
        try:
            raw = await _call_groq(_prompt(batch), model=GROQ_MODEL_SMART, max_tokens=900)
            data = _parse(raw)
            out = {}
            for item in data:
                qid = int(item.get("id"))
                subj = str(item.get("subject", "")).strip()
                rel = item.get("related") or []
                out[qid] = (subj, [str(x).strip() for x in rel])
            if out:
                return out
        except Exception as e:
            logger.warning("recategorize batch failed (try " + str(attempt + 1) + "): " + str(e))
            await asyncio.sleep(3)
    return {}


async def _run(bot, chat_id, message_id, rows):
    global _running
    total = len(rows)
    done = 0
    moved = {}          # subject -> how many came out of Other
    still_other = 0
    tagged = 0
    failed = 0

    async def progress(text):
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
        except Exception:
            pass

    try:
        pool = await get_pool()
        for i in range(0, total, BATCH):
            batch = rows[i:i + BATCH]
            result = await _classify(batch)
            async with pool.acquire() as conn:
                for r in batch:
                    got = result.get(r["id"])
                    if not got:
                        failed += 1
                        continue
                    subj, rel = got
                    old = (r["subject"] or "").strip()
                    needs_subject = old in ("", "Other")
                    if needs_subject:
                        final = subj if subj in REAL_SUBJECTS else "Other"
                        if final == "Other":
                            still_other += 1
                        else:
                            moved[final] = moved.get(final, 0) + 1
                    else:
                        final = old
                    related = []
                    for x in rel:
                        if x in REAL_SUBJECTS and x != final and x not in related:
                            related.append(x)
                    related = related[:2]
                    await conn.execute(
                        "UPDATE mcqs SET subject=$1, related_subjects=$2, updated_at=NOW() "
                        "WHERE id=$3", final, related, r["id"])
                    if related:
                        tagged += 1
            done += len(batch)
            await progress("🔄 Sorting questions… " + str(done) + " / " + str(total))
            await asyncio.sleep(1)
    except Exception as e:
        logger.exception("recategorize crashed")
        await progress("❌ Stopped by an error: " + str(e)[:200] + "\nNothing is lost. Run /recategorize again to continue.")
        _running = False
        return

    lines = ["✅ Done. Checked " + str(total) + " questions."]
    if moved:
        lines.append("")
        lines.append("Moved out of Other:")
        for name, n in sorted(moved.items(), key=lambda kv: -kv[1]):
            lines.append("• " + name + ": " + str(n))
    lines.append("")
    lines.append("Integrated (cross-subject) questions found: " + str(tagged))
    if still_other:
        lines.append("Still Other (AI was unsure): " + str(still_other))
    if failed:
        lines.append("Skipped because the AI did not answer: " + str(failed)
                     + " — run /recategorize again for these.")
    await progress("\n".join(lines))
    _running = False


async def cmd_recategorize(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        return
    rows = await _todo_rows()
    if not rows:
        await update.effective_message.reply_text(
            "✅ Nothing to sort. Every question already has a subject and its related subjects.")
        return
    other = sum(1 for r in rows if (r["subject"] or "").strip() in ("", "Other"))
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("▶ Start (" + str(len(rows)) + ")", callback_data="recat_go"),
        InlineKeyboardButton("❌ Cancel", callback_data="recat_no"),
    ]])
    await update.effective_message.reply_text(
        "🗂 Sort questions by subject\n\n"
        "• " + str(other) + " in Other / no subject will be moved to a real subject\n"
        "• All " + str(len(rows)) + " will be checked for integrated (cross-subject) questions\n\n"
        "This uses the AI and takes a few minutes. Questions that already have a real "
        "subject keep it.",
        reply_markup=kb)


async def recat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _running, _task
    query = update.callback_query
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Admins only", show_alert=True)
        return
    await query.answer()
    if query.data == "recat_no":
        await query.edit_message_text("Cancelled.")
        return
    if _running:
        await query.edit_message_text("⏳ Already running. Please wait for it to finish.")
        return
    rows = await _todo_rows()
    if not rows:
        await query.edit_message_text("✅ Nothing to sort.")
        return
    _running = True
    await query.edit_message_text("🔄 Sorting questions… 0 / " + str(len(rows)))
    _task = asyncio.create_task(
        _run(context.bot, query.message.chat_id, query.message.message_id, rows))
