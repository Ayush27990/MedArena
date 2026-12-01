"""Admin: browse, edit and delete images in image_bank, and the questions linked to each image"""

import logging
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
)
from telegram.ext import ContextTypes, ApplicationHandlerStop
from config import ADMIN_IDS
from services.database import get_pool, update_mcq, delete_mcq

logger = logging.getLogger(__name__)


# ─── DB helpers (kept here so database.py needs no changes) ──────────

async def _count_images():
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT COUNT(*) FROM image_bank")


async def _image_at(offset):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM image_bank ORDER BY id DESC LIMIT 1 OFFSET $1",
            offset
        )


async def _related_count(image_id):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM mcqs WHERE image_file_id = "
            "(SELECT file_id FROM image_bank WHERE id=$1)", image_id)


async def _questions_for_image(image_id):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT * FROM mcqs WHERE image_file_id = "
            "(SELECT file_id FROM image_bank WHERE id=$1) ORDER BY id", image_id)


async def _delete_image(image_id):
    """Deletes the image AND every question that uses it."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM mcqs WHERE image_file_id = "
                "(SELECT file_id FROM image_bank WHERE id=$1)", image_id)
            await conn.execute("DELETE FROM image_bank WHERE id=$1", image_id)


async def _update_image(image_id, field, value):
    pool = await get_pool()
    async with pool.acquire() as conn:
        if field == "subject":
            await conn.execute(
                "UPDATE image_bank SET subject=$1 WHERE id=$2", value, image_id)
        elif field == "note":
            await conn.execute(
                "UPDATE image_bank SET note=$1 WHERE id=$2", value, image_id)


# ─── UI helpers ──────────────────────────────────────────────────────

def _caption(row, offset, total):
    text = "🖼 " + str(offset + 1) + " / " + str(total) + "\n"
    text += "ID: " + str(row["id"]) + "\n"
    text += "Subject: " + str(row["subject"] or "-") + "\n"
    text += "Used: " + str(row["uses"]) + " times\n"
    text += "Note: " + str(row["note"] or "-")[:300]
    return text


def _keyboard(row, offset, total, qcount=0):
    rid = str(row["id"])
    off = str(offset)
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(
            "◀ Prev", callback_data="imgnav:" + str(offset - 1)))
    if offset < total - 1:
        nav.append(InlineKeyboardButton(
            "Next ▶", callback_data="imgnav:" + str(offset + 1)))
    edit = [
        InlineKeyboardButton(
            "✏️ Subject", callback_data="imgedit:subject:" + rid + ":" + off),
        InlineKeyboardButton(
            "📝 Note", callback_data="imgedit:note:" + rid + ":" + off),
    ]
    delete = [InlineKeyboardButton(
        "🗑 Delete", callback_data="imgdel:" + rid + ":" + off)]
    rows = []
    if nav:
        rows.append(nav)
    if qcount > 0:
        rows.append([InlineKeyboardButton(
            "❓ Questions (" + str(qcount) + ")", callback_data="imgq:o:" + rid)])
    rows.append(edit)
    rows.append(delete)
    return InlineKeyboardMarkup(rows)


async def _show(query, offset):
    total = await _count_images()
    if total == 0:
        await query.edit_message_caption(
            caption="No images left in the image bank.")
        return
    offset = max(0, min(offset, total - 1))
    row = await _image_at(offset)
    qcount = await _related_count(row["id"])
    await query.edit_message_media(
        media=InputMediaPhoto(
            media=row["file_id"],
            caption=_caption(row, offset, total)),
        reply_markup=_keyboard(row, offset, total, qcount),
    )



# ─── Question UI (the questions linked to one image) ─────────────────

# code -> (database field, label, max length)
Q_FIELDS = {
    "q": ("question", "question", 1000),
    "a": ("option_a", "option A (max 100 characters)", 100),
    "b": ("option_b", "option B (max 100 characters)", 100),
    "c": ("option_c", "option C (max 100 characters)", 100),
    "d": ("option_d", "option D (max 100 characters)", 100),
    "k": ("correct", "correct answer: send A, B, C or D", 1),
    "x": ("explanation", "explanation (max 200 characters, send - to clear it)", 200),
}


def _q_text(row, idx, total):
    text = "❓ Question " + str(idx + 1) + " / " + str(total)
    text += "  (ID " + str(row["id"]) + ")\n\n"
    text += str(row["question"])[:1500] + "\n\n"
    correct = str(row["correct"] or "").upper()
    for letter, key in (("A", "option_a"), ("B", "option_b"), ("C", "option_c"),
                        ("D", "option_d"), ("E", "option_e")):
        val = row[key]
        if not val:
            continue
        mark = "✅ " if correct == letter else "▫️ "
        text += mark + letter + ". " + str(val)[:200] + "\n"
    if row["explanation"]:
        text += "\n💡 " + str(row["explanation"])[:600] + "\n"
    text += "\nStatus: " + ("approved" if row["approved"] else "pending")
    return text


def _q_keyboard(row, idx, total, image_id):
    mid = str(row["id"])
    iid = str(image_id)
    ix = str(idx)
    nav = []
    if idx > 0:
        nav.append(InlineKeyboardButton(
            "◀ Prev", callback_data="imgq:v:" + iid + ":" + str(idx - 1)))
    if idx < total - 1:
        nav.append(InlineKeyboardButton(
            "Next ▶", callback_data="imgq:v:" + iid + ":" + str(idx + 1)))

    def ebtn(label, code):
        return InlineKeyboardButton(
            label, callback_data="imgq:e:" + mid + ":" + code + ":" + iid + ":" + ix)

    rows = []
    if nav:
        rows.append(nav)
    rows.append([ebtn("✏️ Question", "q"), ebtn("💡 Explanation", "x")])
    rows.append([ebtn("✏️ A", "a"), ebtn("✏️ B", "b"),
                 ebtn("✏️ C", "c"), ebtn("✏️ D", "d")])
    rows.append([ebtn("✅ Correct answer", "k")])
    rows.append([
        InlineKeyboardButton(
            "🗑 Delete", callback_data="imgq:d:" + mid + ":" + iid + ":" + ix),
        InlineKeyboardButton("✖ Close", callback_data="imgq:c"),
    ])
    return InlineKeyboardMarkup(rows)


async def _show_question(query, image_id, idx):
    rows = await _questions_for_image(image_id)
    if not rows:
        await query.edit_message_text("No questions left for this image.")
        return
    idx = max(0, min(idx, len(rows) - 1))
    row = rows[idx]
    await query.edit_message_text(
        text=_q_text(row, idx, len(rows)),
        reply_markup=_q_keyboard(row, idx, len(rows), image_id),
    )


async def _questions_callback(query, context, parts):
    """Handles every imgq:... button."""
    sub = parts[1]

    if sub == "e":
        # imgq:e:<mcq_id>:<field code>:<image_id>:<idx>
        code = parts[3]
        if code not in Q_FIELDS:
            return
        field, label, _limit = Q_FIELDS[code]
        context.user_data.pop("img_edit", None)
        prompt = await query.message.reply_text(
            "✏️ Send the new " + label + " for question " + parts[2] + ".\n"
            "Send cancel to stop."
        )
        context.user_data["mcq_edit"] = {
            "field": field,
            "limit": Q_FIELDS[code][2],
            "mcq_id": int(parts[2]),
            "image_id": int(parts[4]),
            "idx": int(parts[5]),
            "chat_id": query.message.chat_id,
            "message_id": query.message.message_id,
            "prompt_id": prompt.message_id,
        }
        return

    # any other button cancels a pending edit
    context.user_data.pop("mcq_edit", None)
    context.user_data.pop("img_edit", None)

    if sub == "o":
        # imgq:o:<image_id>  -> open the questions of this image in a new message
        image_id = int(parts[2])
        rows = await _questions_for_image(image_id)
        if not rows:
            await query.message.reply_text("No questions linked to this image.")
            return
        await query.message.reply_text(
            text=_q_text(rows[0], 0, len(rows)),
            reply_markup=_q_keyboard(rows[0], 0, len(rows), image_id),
        )

    elif sub == "v":
        # imgq:v:<image_id>:<idx>
        await _show_question(query, int(parts[2]), int(parts[3]))

    elif sub == "d":
        # imgq:d:<mcq_id>:<image_id>:<idx>  -> ask to confirm
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "✅ Yes, delete this question",
                callback_data="imgq:y:" + parts[2] + ":" + parts[3] + ":" + parts[4]),
            InlineKeyboardButton(
                "❌ Cancel",
                callback_data="imgq:v:" + parts[3] + ":" + parts[4]),
        ]])
        await query.edit_message_reply_markup(reply_markup=kb)

    elif sub == "y":
        # imgq:y:<mcq_id>:<image_id>:<idx>  -> delete, then show the next one
        await delete_mcq(int(parts[2]))
        await _show_question(query, int(parts[3]), int(parts[4]))

    elif sub == "c":
        try:
            await query.message.delete()
        except Exception:
            await query.edit_message_text("Closed.")


# ─── Handlers ────────────────────────────────────────────────────────

async def cmd_images(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        return
    context.user_data.pop("img_edit", None)
    context.user_data.pop("mcq_edit", None)
    msg = update.effective_message
    total = await _count_images()
    if total == 0:
        await msg.reply_text("No images saved in the image bank.")
        return
    row = await _image_at(0)
    qcount = await _related_count(row["id"])
    await msg.reply_photo(
        photo=row["file_id"],
        caption=_caption(row, 0, total),
        reply_markup=_keyboard(row, 0, total, qcount),
    )


async def images_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Admins only", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    action = parts[0]

    try:
        if action == "imgq":
            await _questions_callback(query, context, parts)
            return

        if action == "imgedit":
            field = parts[1]
            image_id = parts[2]
            offset = parts[3]
            label = "subject" if field == "subject" else "note"
            prompt = await query.message.reply_text(
                "✏️ Send the new " + label + " for image " + image_id + ".\n"
                "Send - to clear it, or cancel to stop."
            )
            context.user_data["img_edit"] = {
                "field": field,
                "id": int(image_id),
                "offset": int(offset),
                "chat_id": query.message.chat_id,
                "message_id": query.message.message_id,
                "prompt_id": prompt.message_id,
            }
            return

        # any other button cancels a pending edit
        context.user_data.pop("img_edit", None)
        context.user_data.pop("mcq_edit", None)

        if action == "imgnav":
            await _show(query, int(parts[1]))

        elif action == "imgdel":
            image_id, offset = parts[1], parts[2]
            n = await _related_count(int(image_id))
            if n > 0:
                label = "✅ Delete image + " + str(n) + " questions"
            else:
                label = "✅ Delete image"
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    label,
                    callback_data="imgyes:" + image_id + ":" + offset),
                InlineKeyboardButton(
                    "❌ Cancel", callback_data="imgno:" + offset),
            ]])
            await query.edit_message_reply_markup(reply_markup=kb)

        elif action == "imgyes":
            await _delete_image(int(parts[1]))
            await _show(query, int(parts[2]))

        elif action == "imgno":
            await _show(query, int(parts[1]))

    except Exception as e:
        logger.error("images_callback error: " + str(e))


async def images_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Catches the admin's reply while an image edit is pending."""
    user = update.effective_user
    msg = update.effective_message
    if not user or user.id not in ADMIN_IDS or not msg or not msg.text:
        return
    if context.user_data.get("mcq_edit"):
        await _question_text_edit(update, context)
        return
    state = context.user_data.get("img_edit")
    if not state:
        return

    context.user_data.pop("img_edit", None)
    text = msg.text.strip()

    try:
        if text.lower() != "cancel":
            if text == "-":
                value = None
            elif state["field"] == "subject":
                value = text[:100]
            else:
                value = text[:500]
            await _update_image(state["id"], state["field"], value)

            total = await _count_images()
            row = await _image_at(state["offset"])
            if row:
                qcount = await _related_count(row["id"])
                await context.bot.edit_message_media(
                    chat_id=state["chat_id"],
                    message_id=state["message_id"],
                    media=InputMediaPhoto(
                        media=row["file_id"],
                        caption=_caption(row, state["offset"], total)),
                    reply_markup=_keyboard(row, state["offset"], total, qcount),
                )
    except Exception as e:
        logger.error("images_text_handler error: " + str(e))

    # tidy up the prompt and the admin's reply
    for mid in (state.get("prompt_id"), msg.message_id):
        try:
            await context.bot.delete_message(chat_id=state["chat_id"], message_id=mid)
        except Exception:
            pass

    raise ApplicationHandlerStop



async def _question_text_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin's reply while a question edit is pending."""
    msg = update.effective_message
    state = context.user_data.get("mcq_edit")
    text = msg.text.strip()
    field = state["field"]

    if text.lower() != "cancel":
        if field == "correct":
            value = text.upper()
            if value not in ("A", "B", "C", "D"):
                await msg.reply_text("Please send only A, B, C or D (or cancel).")
                raise ApplicationHandlerStop
        elif field == "explanation":
            value = "" if text == "-" else text[:state["limit"]]
        else:
            value = text[:state["limit"]]

        context.user_data.pop("mcq_edit", None)
        try:
            await update_mcq(state["mcq_id"], field, value)
            rows = await _questions_for_image(state["image_id"])
            if rows:
                idx = max(0, min(state["idx"], len(rows) - 1))
                await context.bot.edit_message_text(
                    chat_id=state["chat_id"],
                    message_id=state["message_id"],
                    text=_q_text(rows[idx], idx, len(rows)),
                    reply_markup=_q_keyboard(rows[idx], idx, len(rows), state["image_id"]),
                )
        except Exception as e:
            logger.error("question edit error: " + str(e))
    else:
        context.user_data.pop("mcq_edit", None)

    # tidy up the prompt and the admin's reply
    for mid in (state.get("prompt_id"), msg.message_id):
        try:
            await context.bot.delete_message(chat_id=state["chat_id"], message_id=mid)
        except Exception:
            pass

    raise ApplicationHandlerStop
