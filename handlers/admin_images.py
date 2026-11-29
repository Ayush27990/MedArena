"""Admin: browse, edit and delete images in image_bank (self-contained)"""

import logging
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
)
from telegram.ext import ContextTypes, ApplicationHandlerStop
from config import ADMIN_IDS
from services.database import get_pool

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


def _keyboard(row, offset, total):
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
    await query.edit_message_media(
        media=InputMediaPhoto(
            media=row["file_id"],
            caption=_caption(row, offset, total)),
        reply_markup=_keyboard(row, offset, total),
    )


# ─── Handlers ────────────────────────────────────────────────────────

async def cmd_images(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        return
    context.user_data.pop("img_edit", None)
    msg = update.effective_message
    total = await _count_images()
    if total == 0:
        await msg.reply_text("No images saved in the image bank.")
        return
    row = await _image_at(0)
    await msg.reply_photo(
        photo=row["file_id"],
        caption=_caption(row, 0, total),
        reply_markup=_keyboard(row, 0, total),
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
                await context.bot.edit_message_media(
                    chat_id=state["chat_id"],
                    message_id=state["message_id"],
                    media=InputMediaPhoto(
                        media=row["file_id"],
                        caption=_caption(row, state["offset"], total)),
                    reply_markup=_keyboard(row, state["offset"], total),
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
