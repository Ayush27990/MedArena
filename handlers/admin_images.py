"""Admin: browse and delete images in image_bank (self-contained)"""

import logging
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
)
from telegram.ext import ContextTypes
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


async def _delete_image(image_id):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM image_bank WHERE id=$1", image_id)


# ─── UI helpers ──────────────────────────────────────────────────────

def _caption(row, offset, total):
    text = "🖼 " + str(offset + 1) + " / " + str(total) + "\n"
    text += "ID: " + str(row["id"]) + "\n"
    text += "Subject: " + str(row["subject"] or "-") + "\n"
    text += "Used: " + str(row["uses"]) + " times\n"
    if row["note"]:
        text += "Note: " + str(row["note"])[:150]
    return text


def _keyboard(row, offset, total):
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(
            "◀ Prev", callback_data="imgnav:" + str(offset - 1)))
    if offset < total - 1:
        nav.append(InlineKeyboardButton(
            "Next ▶", callback_data="imgnav:" + str(offset + 1)))
    delete = [InlineKeyboardButton(
        "🗑 Delete",
        callback_data="imgdel:" + str(row["id"]) + ":" + str(offset))]
    rows = []
    if nav:
        rows.append(nav)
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
        if action == "imgnav":
            await _show(query, int(parts[1]))

        elif action == "imgdel":
            image_id, offset = parts[1], parts[2]
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ Yes, delete",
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
