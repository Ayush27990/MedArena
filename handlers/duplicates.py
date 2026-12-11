"""
Admin: /duplicates

Finds questions that are (almost) the same, shows two at a time, and lets you delete
one of them or keep both. Questions that only differ by their image are NOT treated as
duplicates. Pairs you choose "Keep both" for are remembered and never shown again.
"""

import re
import asyncio
import logging
from difflib import SequenceMatcher
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from config import ADMIN_IDS
from services.database import get_pool, delete_mcq

logger = logging.getLogger(__name__)

THRESHOLD = 0.85          # how alike two questions must be (1.0 = identical)
_state = {}               # admin user id -> list of [id_a, id_b, score]


# ─── Finding the pairs (pure functions, no database) ─────────────────

def _norm(text):
    text = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower())
    return " ".join(text.split())


def find_pairs(rows, ignored):
    """rows: list of dicts with id, question, image_file_id. Returns [[a, b, score], ...]."""
    items = []
    for r in rows:
        n = _norm(r["question"])
        if len(n) < 15:
            continue
        items.append((r["id"], n, set(n.split()), r.get("image_file_id")))

    pairs = []
    for i in range(len(items)):
        id_a, na, ta, img_a = items[i]
        for j in range(i + 1, len(items)):
            id_b, nb, tb, img_b = items[j]
            if img_a and img_b and img_a != img_b:
                continue                       # different pictures = different questions
            la, lb = len(na), len(nb)
            if abs(la - lb) > 0.4 * max(la, lb):
                continue
            inter = len(ta & tb)
            if inter / float(len(ta | tb)) < 0.5:
                continue
            if (id_a, id_b) in ignored:
                continue
            sm = SequenceMatcher(None, na, nb)
            if sm.quick_ratio() < THRESHOLD:
                continue
            score = sm.ratio()
            if score >= THRESHOLD:
                pairs.append([id_a, id_b, score])
    pairs.sort(key=lambda p: -p[2])
    return pairs


# ─── Database helpers ────────────────────────────────────────────────

async def _ensure_table(conn):
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS dup_ignored ("
        "a INT NOT NULL, b INT NOT NULL, PRIMARY KEY (a, b))")


async def _load_rows():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await _ensure_table(conn)
        rows = await conn.fetch("SELECT id, question, image_file_id FROM mcqs ORDER BY id")
        ign = await conn.fetch("SELECT a, b FROM dup_ignored")
    return [dict(r) for r in rows], set((r["a"], r["b"]) for r in ign)


async def _fetch_pair(a, b):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM mcqs WHERE id = ANY($1::int[]) ORDER BY id", [a, b])
    by_id = dict((r["id"], r) for r in rows)
    return by_id.get(a), by_id.get(b)


async def _ignore_pair(a, b):
    lo, hi = min(a, b), max(a, b)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await _ensure_table(conn)
        await conn.execute(
            "INSERT INTO dup_ignored (a, b) VALUES ($1, $2) ON CONFLICT DO NOTHING", lo, hi)


# ─── Screen ──────────────────────────────────────────────────────────

def _block(tag, row):
    head = tag + " · ID " + str(row["id"]) + " · " + str(row["subject"] or "-")
    head += " · " + ("approved" if row["approved"] else "pending")
    head += " · " + ("💡 has explanation" if row["explanation"] else "no explanation")
    if row["image_file_id"]:
        head += " · 🖼 image"
    text = head + "\n" + str(row["question"])[:350] + "\n"
    correct = str(row["correct"] or "").upper()
    for letter, key in (("A", "option_a"), ("B", "option_b"), ("C", "option_c"), ("D", "option_d")):
        val = row[key]
        if not val:
            continue
        mark = "✅ " if correct == letter else "▫️ "
        text += mark + letter + ". " + str(val)[:100] + "\n"
    return text


def _keep_score(row):
    return (2 if row["explanation"] else 0) + (1 if row["approved"] else 0)


async def _render(user_id):
    pairs = _state.get(user_id) or []
    while pairs:
        a, b, score = pairs[0]
        ra, rb = await _fetch_pair(a, b)
        if ra is None or rb is None:        # one of them was deleted meanwhile
            pairs.pop(0)
            continue
        text = ("🔁 Possible duplicate — " + str(len(pairs)) + " pair(s) left  (match "
                + str(int(round(score * 100))) + "%)\n\n")
        text += _block("1️⃣", ra) + "\n" + _block("2️⃣", rb)
        sa, sb = _keep_score(ra), _keep_score(rb)
        if sa != sb:
            text += "\n💡 Suggested keep: " + ("1️⃣" if sa > sb else "2️⃣")
        sa_, sb_ = str(a), str(b)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 Delete 1️⃣ (" + sa_ + ")", callback_data="dup:da:" + sa_ + ":" + sb_),
             InlineKeyboardButton("🗑 Delete 2️⃣ (" + sb_ + ")", callback_data="dup:db:" + sa_ + ":" + sb_)],
            [InlineKeyboardButton("✅ Keep both", callback_data="dup:keep:" + sa_ + ":" + sb_),
             InlineKeyboardButton("⏭ Skip", callback_data="dup:skip")],
            [InlineKeyboardButton("✖ Close", callback_data="dup:c")],
        ])
        return text, kb
    return "✅ No more possible duplicates.", None


async def _show(query, user_id):
    text, kb = await _render(user_id)
    await query.edit_message_text(text, reply_markup=kb)


# ─── Handlers ────────────────────────────────────────────────────────

async def cmd_duplicates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        return
    msg = update.effective_message
    status = await msg.reply_text("🔍 Looking for similar questions…")
    try:
        rows, ignored = await _load_rows()
        pairs = await asyncio.to_thread(find_pairs, rows, ignored)
    except Exception as e:
        logger.exception("duplicates scan failed")
        await status.edit_text("❌ Could not scan: " + str(e)[:200])
        return
    _state[user.id] = pairs
    if not pairs:
        await status.edit_text("✅ Checked " + str(len(rows)) + " questions. No duplicates found.")
        return
    text, kb = await _render(user.id)
    await status.edit_text(text, reply_markup=kb)


def _drop_id(user_id, qid):
    _state[user_id] = [p for p in (_state.get(user_id) or []) if qid not in (p[0], p[1])]


async def dup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    uid = query.from_user.id
    if uid not in ADMIN_IDS:
        await query.answer("Admins only", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    action = parts[1]

    try:
        if action == "c":
            try:
                await query.message.delete()
            except Exception:
                await query.edit_message_text("Closed.")
            return

        if _state.get(uid) is None:
            await query.edit_message_text("Session expired. Send /duplicates again.")
            return

        if action == "skip":
            pairs = _state[uid]
            if pairs:
                pairs.append(pairs.pop(0))
            await _show(query, uid)

        elif action == "keep":
            a, b = int(parts[2]), int(parts[3])
            await _ignore_pair(a, b)
            _state[uid] = [p for p in _state[uid] if not (p[0] == a and p[1] == b)]
            await _show(query, uid)

        elif action in ("da", "db"):
            a, b = parts[2], parts[3]
            target = a if action == "da" else b
            yes = "ya" if action == "da" else "yb"
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ Yes, delete ID " + target,
                    callback_data="dup:" + yes + ":" + a + ":" + b),
                InlineKeyboardButton("❌ Cancel", callback_data="dup:v"),
            ]])
            await query.edit_message_reply_markup(reply_markup=kb)

        elif action in ("ya", "yb"):
            a, b = int(parts[2]), int(parts[3])
            target = a if action == "ya" else b
            await delete_mcq(target)
            _drop_id(uid, target)
            await _show(query, uid)

        elif action == "v":
            await _show(query, uid)

    except Exception as e:
        logger.error("dup_callback error: " + str(e))
