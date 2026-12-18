"""
Live Group Quiz (Kahoot-style), played in the group chat

  /livequiz [number] [topic]   admin starts a live quiz, e.g.  /livequiz 15 pharmacology
                               (topic is matched against subject, topic, related subjects
                               and question text; no topic = all subjects)
  /stopquiz                    admin (or whoever started it) stops the quiz
  /quizstatus                  anyone: question number, time left, answers, players
  /leaderboard                 during a live quiz in this chat: the live standings
                               (anywhere else it still shows the normal XP leaderboard)

How it plays
  - everyone in the group sees the SAME question at the same time and answers with the
    A/B/C/D buttons; nobody has to join first
  - one answer per person per question; it cannot be changed
  - every question is open for exactly QUESTION_TIME (40) seconds; the countdown on the
    question message is the same for everybody; at 0 the answers are locked
  - then the correct answer, the answer split and the leaderboard are shown, and the
    next question follows automatically
  - points: POINTS_CORRECT for a right answer + a speed bonus (faster = more)

Clean-up
  - all quiz messages (questions, pictures, countdown, results, status replies and the
    quiz commands) are deleted when the quiz ends; only the final leaderboard stays
    (set KEEP_FINAL_LEADERBOARD = False to delete that too)
  - scores and answers live only in memory and are thrown away at the end
  - the question bank is ONLY read (SELECT). Nothing in `mcqs` is changed.
  - the ids of the quiz messages are also saved in a small table of their own
    (live_quiz_sessions) so that, if the bot restarts in the middle of a quiz, the
    leftover messages are deleted when it comes back

The bot needs the "Delete messages" admin right in the group to delete the
commands people type; its own messages it can always delete.
"""

import asyncio
import logging
import math
import os
import random
import re
import time
import uuid
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, BadRequest
from telegram.ext import (
    Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes
)

from config import ADMIN_IDS, XP_CORRECT
from services.database import get_pool, upsert_user, add_xp

logger = logging.getLogger(__name__)

# ─── Settings you can change ─────────────────────────────────────────
QUESTION_TIME = 40            # seconds to answer each question (fixed for every question)
COUNTDOWN_STEP = 5            # the timer on the message updates every N seconds
                              # (Telegram allows ~20 edits a minute in a group; 1 would be blocked)
ANSWER_GRACE = 1.0            # a tap that reaches the bot up to 1s late (network lag) still counts
START_DELAY = 10              # seconds between the "quiz starting" message and question 1
REVEAL_SECONDS = 7            # pause on the answer + leaderboard before the next question
DEFAULT_QUESTIONS = 10
MAX_QUESTIONS = 50
POINTS_CORRECT = 10           # points for a correct answer
SPEED_BONUS = True            # False = no speed bonus
SPEED_BONUS_MAX = 10          # bonus for an instant answer; falls to 0 at the end of the timer
LEADERBOARD_EVERY = 1         # show the leaderboard after every N questions (0 = only at the end)
LEADERBOARD_SIZE = 5          # players shown in the leaderboard after a question
FINAL_BOARD_SIZE = 15         # players shown in the final ranking
KEEP_FINAL_LEADERBOARD = True # False = the final ranking is deleted too, after FINAL_BOARD_SECONDS
FINAL_BOARD_SECONDS = 300
CLEANUP_DELAY = 20            # seconds after the final ranking before quiz messages are deleted
STOP_IF_IDLE = 3              # end the quiz if nobody answers this many questions in a row
SHOW_IMAGES = True            # False = skip questions that have a picture
AWARD_XP = True               # give normal bot XP (XP_CORRECT per correct answer) at the end
ALLOW_GROUP_ADMINS = False    # True = the group's own Telegram admins can also run quizzes
                              # (False = only the ids in ADMIN_IDS, like the rest of the bot)

LETTERS = ["A", "B", "C", "D", "E"]

# chat_id -> live quiz state (in memory). One quiz per chat.
_quizzes: dict = {}
_bg_tasks: set = set()        # keeps background tasks alive


def _keep(task):
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


# ─── Restart safety: a tiny table of its own (the question bank is not touched) ──

async def _ensure_table():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS live_quiz_sessions (
                session_id  TEXT PRIMARY KEY,
                chat_id     BIGINT NOT NULL,
                started_by  BIGINT,
                message_ids BIGINT[] DEFAULT '{}',
                started_at  TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS live_quiz_used (
                mcq_id   INT PRIMARY KEY,
                used_at  TIMESTAMPTZ DEFAULT NOW()
            )
        """)


async def _db_start(t: dict):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO live_quiz_sessions (session_id, chat_id, started_by, message_ids) "
                "VALUES ($1, $2, $3, $4)",
                t["id"], t["chat_id"], t["creator"], list(t["msgs"]))
    except Exception:
        logger.exception("live quiz: could not save the session (restart clean-up won't work)")


async def _db_track(t: dict, mid: int):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE live_quiz_sessions SET message_ids = array_append(message_ids, $2) "
                "WHERE session_id = $1", t["id"], mid)
    except Exception:
        logger.warning("live quiz: could not save message id " + str(mid))


async def _db_end(session_id: str):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM live_quiz_sessions WHERE session_id = $1", session_id)
    except Exception:
        logger.warning("live quiz: could not remove session " + session_id)


async def recover_live_quizzes(bot):
    """Call once at start-up (post_init). Deletes messages of quizzes cut off by a restart."""
    try:
        await _ensure_table()
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT session_id, chat_id, message_ids FROM live_quiz_sessions")
    except Exception:
        logger.exception("live quiz: start-up recovery failed")
        return
    for r in rows:
        await _delete_messages(bot, r["chat_id"], list(r["message_ids"] or []))
        try:
            note = await bot.send_message(
                r["chat_id"],
                "⚠️ The live quiz was interrupted because the bot restarted. "
                "An admin can start a new one with /livequiz.")
            _keep(asyncio.create_task(_delete_later(bot, r["chat_id"], [note.message_id], 60)))
        except Exception:
            pass
        await _db_end(r["session_id"])
    if rows:
        logger.info("live quiz: cleaned up " + str(len(rows)) + " interrupted quiz(zes)")


# ─── Telegram helpers ────────────────────────────────────────────────

def _retry_seconds(e: RetryAfter) -> float:
    wait = e.retry_after
    return float(getattr(wait, "total_seconds", lambda: wait)())


async def _send(bot, t: dict, text: str, track: bool = True, **kwargs):
    """Send a message (waits once if Telegram says 'too fast'). Tracked = deleted at the end."""
    try:
        msg = await bot.send_message(t["chat_id"], text, **kwargs)
    except RetryAfter as e:
        await asyncio.sleep(_retry_seconds(e) + 0.5)
        msg = await bot.send_message(t["chat_id"], text, **kwargs)
    if track:
        await _track(t, msg.message_id)
    return msg


async def _track(t: dict, mid: int):
    t["msgs"].append(mid)
    await _db_track(t, mid)


async def _edit(bot, chat_id: int, mid: int, text: str, markup=None) -> bool:
    """Edit a message. Never waits on flood limits (a skipped timer tick is fine)."""
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=mid, text=text, reply_markup=markup)
        return True
    except RetryAfter:
        return False
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return True
        logger.warning("live quiz: edit failed: " + str(e))
        return False
    except Exception as e:
        logger.warning("live quiz: edit failed: " + str(e))
        return False


async def _delete_messages(bot, chat_id: int, ids: list):
    """Delete many messages (100 per API call). If that fails, one by one; if a message
    cannot be deleted, at least remove its buttons."""
    ids = [int(i) for i in dict.fromkeys(ids) if i]
    for start in range(0, len(ids), 100):
        chunk = ids[start:start + 100]
        try:
            await bot.delete_messages(chat_id=chat_id, message_ids=chunk)
            continue
        except RetryAfter as e:
            await asyncio.sleep(_retry_seconds(e) + 1)
            try:
                await bot.delete_messages(chat_id=chat_id, message_ids=chunk)
                continue
            except Exception:
                pass
        except Exception:
            pass
        for mid in chunk:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=mid)
            except RetryAfter as e:
                await asyncio.sleep(_retry_seconds(e) + 1)
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=mid)
                except Exception:
                    pass
            except Exception:
                try:
                    await bot.edit_message_reply_markup(chat_id=chat_id, message_id=mid, reply_markup=None)
                except Exception:
                    pass


async def _delete_later(bot, chat_id: int, ids: list, delay: float):
    await asyncio.sleep(delay)
    await _delete_messages(bot, chat_id, ids)


def _name(user) -> str:
    return (user.full_name or user.username or "Player")[:25]


async def _can_control(bot, chat, user_id: int, t: dict | None = None) -> bool:
    if user_id in ADMIN_IDS:
        return True
    if t and t["creator"] == user_id:
        return True
    if ALLOW_GROUP_ADMINS and chat.type in ("group", "supergroup"):
        try:
            m = await bot.get_chat_member(chat.id, user_id)
            return m.status in ("administrator", "creator")
        except Exception:
            return False
    return False


# ─── Questions (READ ONLY) ───────────────────────────────────────────

_BAD_OPTION = re.compile(
    r"\b(all|none|both|neither)\b.{0,12}\b(above|these|of the)\b|\bboth\b|\bneither\b"
    r"|\boption\s+[a-e]\b|^\s*[a-e]\s*(and|&|,)\s*[a-e]\s*$", re.IGNORECASE)


def _shuffled(row) -> dict:
    """A copy of the question with its options in random order (the saved bank has the
    right answer at A far too often). Nothing is written back to the database."""
    mcq = dict(row)
    opts = _options(mcq)
    letter = _correct_letter(mcq)
    if len(opts) < 3 or letter not in dict(opts):
        return mcq
    texts = [v for _, v in opts]
    right = dict(opts)[letter]
    random.shuffle(texts)
    for i, (l, _) in enumerate(opts):
        mcq["option_" + l.lower()] = texts[i]
    mcq["correct"] = opts[texts.index(right)][0]
    return mcq


async def _fetch_questions(topic, limit: int, fresh: bool = False):
    """Random approved questions from the existing bank. SELECT only.
    fresh=True skips questions that an earlier scheduled quiz already used."""
    sql = "SELECT * FROM mcqs WHERE approved = TRUE"
    params = []
    if not SHOW_IMAGES:
        sql += " AND image_file_id IS NULL"
    if fresh:
        sql += " AND id NOT IN (SELECT mcq_id FROM live_quiz_used)"
    if topic:
        sql += (" AND (subject ILIKE $1 OR topic ILIKE $1 OR question ILIKE $1"
                " OR EXISTS (SELECT 1 FROM unnest(related_subjects) rs WHERE rs ILIKE $1))")
        params.append("%" + topic + "%")
    sql += " ORDER BY RANDOM() LIMIT " + str(int(limit) * 3)   # extra, some get skipped below
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)
    good = []
    for r in rows:
        opts = _options(r)
        if len(opts) < 2 or _correct_letter(r) not in dict(opts):
            continue
        if any(_BAD_OPTION.search(v) for _, v in opts):
            continue            # \"All of the above\" style: not used in live quizzes
        good.append(_shuffled(r))
    return good[:int(limit)]


def _options(mcq) -> list:
    out = []
    for letter in LETTERS:
        val = mcq.get("option_" + letter.lower())
        if val is not None and str(val).strip():
            out.append((letter, str(val).strip()))
    return out


def _correct_letter(mcq) -> str:
    return str(mcq.get("correct") or "").strip().upper()[:1]


# ─── Scoring / leaderboard ───────────────────────────────────────────

def _points_for(elapsed: float) -> int:
    pts = POINTS_CORRECT
    if SPEED_BONUS:
        left = max(0.0, 1.0 - elapsed / QUESTION_TIME)
        pts += int(round(SPEED_BONUS_MAX * left))
    return pts


def _ranking(t: dict) -> list:
    """[(user_id, player_dict)] best first: points, then correct answers, then speed."""
    return sorted(t["players"].items(),
                  key=lambda kv: (-kv[1]["points"], -kv[1]["correct"], kv[1]["time"]))


def _board_lines(t: dict, size: int) -> list:
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (_, p) in enumerate(_ranking(t)[:size]):
        mark = medals[i] if i < 3 else str(i + 1) + "."
        lines.append(mark + " " + p["name"] + " — " + str(p["points"]) + " pts (" +
                     str(p["correct"]) + "/" + str(p["answered"]) + " ✓)")
    return lines


def _board_text(t: dict, title: str, size: int) -> str:
    lines = _board_lines(t, size)
    if not lines:
        return title + "\n\nNo answers yet."
    more = len(t["players"]) - size
    text = title + "\n\n" + "\n".join(lines)
    if more > 0:
        text += "\n…and " + str(more) + " more"
    return text


# ─── Question message ────────────────────────────────────────────────

def _bar(remaining: int) -> str:
    filled = int(round(10 * remaining / QUESTION_TIME))
    return "▰" * filled + "▱" * (10 - filled)


def _question_text(t: dict, q: dict, remaining: int) -> str:
    mcq = q["mcq"]
    head = "🎯 LIVE QUIZ · Question " + str(q["no"]) + "/" + str(len(t["questions"]))
    if mcq.get("subject"):
        head += " · " + str(mcq["subject"])
    body = str(mcq["question"]).strip()
    if q["has_photo"]:
        body = "🖼 Look at the picture above.\n\n" + body
    opts = "\n".join(l + ". " + o for l, o in q["opts"])
    if remaining > 0:
        timer = "⏱ " + str(remaining) + "s  " + _bar(remaining)
    else:
        timer = "⏰ Time's up! Answers locked."
    footer = timer + "\n👥 " + str(len(q["answers"])) + " answered · one answer each, it can't be changed"
    text = head + "\n\n" + body + "\n\n" + opts + "\n\n" + footer
    if len(text) > 4000:   # Telegram limit is 4096
        cut = 4000 - len(head) - len(opts) - len(footer) - 10
        text = head + "\n\n" + body[:max(cut, 200)] + "…\n\n" + opts + "\n\n" + footer
    return text[:4096]


def _keyboard(q: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(l, callback_data="lq:" + q["token"] + ":" + l) for l, _ in q["opts"]
    ]])


# ─── Answers (no awaits inside → two taps can never race) ────────────

def _apply_answer(t: dict, token: str, user, letter: str, now: float) -> str:
    q = t.get("q")
    if not q or q["token"] != token:
        return "closed"
    if not q["open"] or now > q["deadline"] + ANSWER_GRACE:
        return "late"
    if letter not in q["letter_set"]:
        return "closed"
    if user.id in q["answers"]:
        return "already:" + q["answers"][user.id][0]
    q["answers"][user.id] = (letter, max(0.0, now - q["start"]))
    t["names"][user.id] = (_name(user), user.username or "", user.full_name or "")
    return "ok"


async def live_answer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    now = time.monotonic()               # taken before anything else: fair timing
    parts = query.data.split(":")
    t = _quizzes.get(query.message.chat_id)
    if len(parts) != 3 or not t:
        await _safe_answer(query, "This quiz is over.")
        return
    result = _apply_answer(t, parts[1], query.from_user, parts[2], now)
    if result == "ok":
        await _safe_answer(query, "🔒 Your answer " + parts[2] + " is locked in!")
    elif result.startswith("already:"):
        await _safe_answer(query, "You already answered " + result[8:] + ". Answers can't be changed.")
    elif result == "late":
        await _safe_answer(query, "⏰ Time's up — answers are locked.")
    else:
        await _safe_answer(query, "This question is closed.")


async def _safe_answer(query, text: str):
    try:
        await query.answer(text)
    except Exception:
        pass


# ─── Playing ─────────────────────────────────────────────────────────

async def _sleep_or_stop(t: dict, seconds: float):
    """Sleep, but wake up at once if the quiz is stopped."""
    if seconds <= 0:
        return
    try:
        await asyncio.wait_for(t["stop"].wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def _ask(bot, t: dict, mcq, no: int):
    chat_id = t["chat_id"]
    q = {
        "mcq": mcq, "no": no, "token": uuid.uuid4().hex[:6],
        "opts": _options(mcq), "correct": _correct_letter(mcq),
        "answers": {}, "open": False, "has_photo": False,
        "start": 0.0, "deadline": 0.0,
    }
    q["letter_set"] = {l for l, _ in q["opts"]}

    if mcq.get("image_file_id"):
        try:
            pm = await bot.send_photo(chat_id, mcq["image_file_id"])
            await _track(t, pm.message_id)
            q["has_photo"] = True
        except Exception:
            logger.exception("live quiz: could not send the picture")

    msg = await _send(bot, t, _question_text(t, q, QUESTION_TIME), reply_markup=_keyboard(q))

    # The clock starts when the question is visible. One deadline for everybody.
    q["start"] = time.monotonic()
    q["deadline"] = q["start"] + QUESTION_TIME
    q["open"] = True
    t["q"] = q

    shown = QUESTION_TIME
    while not t["stop"].is_set():
        left = q["deadline"] - time.monotonic()
        if left <= 0:
            break
        # next tick on a multiple of COUNTDOWN_STEP (40, 35, 30 … 5)
        next_mark = math.ceil(left / COUNTDOWN_STEP) * COUNTDOWN_STEP - COUNTDOWN_STEP
        await _sleep_or_stop(t, left - next_mark)
        if t["stop"].is_set():
            break
        remaining = max(0, int(math.ceil(q["deadline"] - time.monotonic() - 0.05)))
        if 0 < remaining < shown:
            shown = remaining
            await _edit(bot, chat_id, msg.message_id, _question_text(t, q, remaining), _keyboard(q))

    # Lock. Taps already on their way get ANSWER_GRACE seconds (checked in _apply_answer).
    if not t["stop"].is_set():
        await asyncio.sleep(ANSWER_GRACE)
    q["open"] = False
    t["q"] = None
    if t["stop"].is_set():
        await _edit(bot, chat_id, msg.message_id, _question_text(t, q, 0) + "\n\n🛑 Quiz stopped.")
        return None

    # Score it
    correct = q["correct"]
    counts = {l: 0 for l, _ in q["opts"]}
    right = []
    for uid, (letter, elapsed) in q["answers"].items():
        counts[letter] = counts.get(letter, 0) + 1
        name, username, full = t["names"][uid]
        p = t["players"].setdefault(uid, {"name": name, "username": username, "full": full,
                                          "points": 0, "correct": 0, "answered": 0, "time": 0.0})
        p["answered"] += 1
        if letter == correct:
            gained = _points_for(elapsed)
            p["points"] += gained
            p["correct"] += 1
            p["time"] += elapsed
            right.append((elapsed, name, gained))
    right.sort()

    # Reveal (the question message is edited; its buttons are removed)
    opts = dict(q["opts"])
    lines = ["✅ Question " + str(no) + "/" + str(len(t["questions"])) + " — time's up!", "",
             str(mcq["question"]).strip()[:700], "",
             "Correct answer: " + correct + ". " + opts.get(correct, "")]
    split = " · ".join(("✅" if l == correct else "") + l + ": " + str(counts[l]) for l, _ in q["opts"])
    lines.append("📊 " + split)
    total = len(q["answers"])
    if total:
        lines.append("🎯 " + str(len(right)) + "/" + str(total) + " got it right")
        if right:
            lines.append("⚡ Fastest: " + right[0][1] + " (" + format(right[0][0], ".1f") +
                         "s, +" + str(right[0][2]) + " pts)")
    else:
        lines.append("😴 Nobody answered this one.")
    explanation = (mcq.get("explanation") or "").strip()
    if explanation:
        lines += ["", "📖 " + explanation[:600] + ("…" if len(explanation) > 600 else "")]
    if LEADERBOARD_EVERY and no % LEADERBOARD_EVERY == 0 and t["players"]:
        lines += ["", "🏆 Leaderboard"] + _board_lines(t, LEADERBOARD_SIZE)
    await _edit(bot, chat_id, msg.message_id, "\n".join(lines)[:4096], None)
    return total


async def _run(bot, t: dict):
    reason = "finished"
    try:
        await _sleep_or_stop(t, START_DELAY)
        idle = 0
        for i, mcq in enumerate(t["questions"]):
            if t["stop"].is_set():
                break
            t["index"] = i
            answered = await _ask(bot, t, mcq, i + 1)
            if answered is None or t["stop"].is_set():
                break
            t["done"] = i + 1
            idle = idle + 1 if answered == 0 else 0
            if STOP_IF_IDLE and idle >= STOP_IF_IDLE:
                reason = "idle"
                break
            if i + 1 < len(t["questions"]):
                await _sleep_or_stop(t, REVEAL_SECONDS)
        if t["stop"].is_set():
            reason = "stopped"
    except asyncio.CancelledError:
        reason = "stopped"
    except Exception:
        logger.exception("live quiz crashed")
        reason = "error"
    finally:
        await _finish(bot, t, reason)


async def _finish(bot, t: dict, reason: str):
    chat_id = t["chat_id"]
    t["q"] = None
    if _quizzes.get(chat_id) is t:
        _quizzes.pop(chat_id, None)        # the group is free for a new quiz right away

    title = {
        "finished": "🏁 LIVE QUIZ OVER — Final ranking",
        "stopped": "🛑 Live quiz stopped — Ranking so far",
        "idle": "😴 Live quiz ended (nobody was answering) — Final ranking",
        "error": "⚠️ Live quiz ended because of an error — Ranking so far",
    }[reason]
    ranking = _ranking(t)
    text = _board_text(t, title, FINAL_BOARD_SIZE)
    if ranking:
        winner = ranking[0][1]
        text += "\n\n👑 Winner: " + winner["name"] + " with " + str(winner["points"]) + " pts!"
        text += "\n👥 " + str(len(ranking)) + " player(s) · " + str(t["done"]) + " question(s)"
        if AWARD_XP and reason in ("finished", "idle"):
            text += "\n⭐ +" + str(XP_CORRECT) + " XP per correct answer added to everyone's profile."

    final_id = None
    try:
        final = await bot.send_message(chat_id, text)
        final_id = final.message_id
        if not KEEP_FINAL_LEADERBOARD:
            await _db_track(t, final_id)
    except Exception:
        logger.exception("live quiz: could not post the final ranking")

    if AWARD_XP and reason in ("finished", "idle"):
        for uid, p in ranking:
            if p["correct"] <= 0:
                continue
            try:
                await upsert_user(uid, p["username"], p["full"])
                await add_xp(uid, p["correct"] * XP_CORRECT)
            except Exception:
                logger.exception("live quiz: add_xp failed")

    async def cleanup():
        try:
            await asyncio.sleep(0 if reason == "stopped" else CLEANUP_DELAY)
            await _delete_messages(bot, chat_id, t["msgs"])
            if final_id and not KEEP_FINAL_LEADERBOARD:
                await asyncio.sleep(max(0, FINAL_BOARD_SECONDS - CLEANUP_DELAY))
                await _delete_messages(bot, chat_id, [final_id])
        finally:
            # all temporary data is gone
            t["players"].clear(); t["names"].clear(); t["msgs"].clear(); t["questions"] = []
            await _db_end(t["id"])

    _keep(asyncio.create_task(cleanup()))


# ─── Commands ────────────────────────────────────────────────────────

async def livequiz_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if not msg or not user or not chat:
        return
    if chat.id in _quizzes:
        await msg.reply_text("A live quiz is already running here. Use /stopquiz to stop it.")
        return
    if not await _can_control(context.bot, chat, user.id):
        await msg.reply_text("⛔ Only admins can start a live quiz.")
        return
    if chat.id in _quizzes:          # someone else started one while we were checking
        return

    args = list(context.args or [])
    count = DEFAULT_QUESTIONS
    if args and args[0].isdigit():
        count = max(1, min(MAX_QUESTIONS, int(args.pop(0))))
    topic = " ".join(args).strip() or None

    t = {
        "id": "lq_" + uuid.uuid4().hex[:10], "chat_id": chat.id, "creator": user.id,
        "topic": topic, "questions": [], "index": 0, "done": 0, "q": None,
        "players": {}, "names": {}, "msgs": [msg.message_id],
        "stop": asyncio.Event(), "task": None,
    }
    _quizzes[chat.id] = t            # claimed before any await below → only one per group

    try:
        questions = await _fetch_questions(topic, count)
    except Exception:
        logger.exception("live quiz: could not load questions")
        _quizzes.pop(chat.id, None)
        await msg.reply_text("❌ Could not load questions from the database. Try again.")
        return
    if not questions:
        _quizzes.pop(chat.id, None)
        await msg.reply_text("❌ No approved questions found" +
                             (" for “" + topic + "”" if topic else "") + ".")
        return
    t["questions"] = questions

    await _db_start(t)
    note = ""
    if len(questions) < count:
        note = "\n(Only " + str(len(questions)) + " matching questions in the bank, so that's the quiz.)"
    bonus = (" + up to " + str(SPEED_BONUS_MAX) + " speed bonus") if SPEED_BONUS else ""
    try:
        await _send(
            context.bot, t,
            "🎯 LIVE QUIZ starting in " + str(START_DELAY) + " seconds!\n\n" +
            ("📚 Topic: " + topic + "\n" if topic else "📚 All subjects\n") +
            "❓ " + str(len(questions)) + " questions · ⏱ " + str(QUESTION_TIME) + "s each\n" +
            "🏅 " + str(POINTS_CORRECT) + " pts for a correct answer" + bonus + "\n\n" +
            "Everyone can play — just tap A, B, C or D. One answer per question, "
            "no changing it. Fastest correct answers win the most points! 🍀" + note)
    except Exception:
        logger.exception("live quiz: could not post the start message")
        _quizzes.pop(chat.id, None)
        await _db_end(t["id"])
        return
    t["task"] = asyncio.create_task(_run(context.bot, t))
    _keep(t["task"])


async def stopquiz_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if not msg or not user or not chat:
        return
    t = _quizzes.get(chat.id)
    if not t:
        await msg.reply_text("No live quiz is running here.")
        return
    if not await _can_control(context.bot, chat, user.id, t):
        await msg.reply_text("⛔ Only admins can stop the live quiz.")
        return
    await _track(t, msg.message_id)
    t["stop"].set()                  # the quiz loop wakes up, posts the ranking and cleans up


async def quizstatus_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if not msg or not chat:
        return
    t = _quizzes.get(chat.id)
    if not t:
        await msg.reply_text("No live quiz is running here.")
        return
    await _track(t, msg.message_id)
    q = t.get("q")
    total = len(t["questions"])
    if q:
        left = max(0, int(math.ceil(q["deadline"] - time.monotonic())))
        text = ("🎯 Live quiz running\n\n❓ Question " + str(q["no"]) + "/" + str(total) +
                "\n⏱ " + str(left) + "s left · 👥 " + str(len(q["answers"])) + " answered")
    elif t["done"] == 0:
        text = "🎯 Live quiz is about to start · " + str(total) + " questions"
    else:
        text = ("🎯 Live quiz running\n\n✅ Question " + str(t["done"]) + "/" +
                str(total) + " done · next one coming up")
    text += "\n🏅 Players so far: " + str(len(t["players"]))
    if t["topic"]:
        text += "\n📚 Topic: " + t["topic"]
    await _send(context.bot, t, text, reply_to_message_id=msg.message_id)


async def live_leaderboard_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before the normal /leaderboard. Only answers when a live quiz runs in this chat;
    otherwise it does nothing and the normal XP leaderboard answers as before."""
    msg, chat = update.message, update.effective_chat
    if not msg or not chat or chat.id not in _quizzes:
        return
    t = _quizzes[chat.id]
    await _track(t, msg.message_id)
    await _send(context.bot, t, _board_text(t, "🏆 Live quiz leaderboard", FINAL_BOARD_SIZE),
                reply_to_message_id=msg.message_id)
    raise ApplicationHandlerStop


# ─── Scheduled daily quizzes (automatic) ─────────────────────────────
#
# Every day at each slot time the bot starts a live quiz in the groups from
# TARGET_CHAT_IDS (the same groups your MCQ drafts go to), and posts a reminder
# LIVE_QUIZ_NOTICE_MIN minutes before. Questions come from the approved bank, i.e.
# only MCQs you already approved. A question is not repeated until the whole bank
# has been used once.
#
# Environment variables (all optional):
#   LIVE_QUIZ_AUTO         1 (default) or 0 - switch the daily quizzes on/off
#   LIVE_QUIZ_SCHEDULE     quiz times, 24-hour, comma-separated (default 11:00,21:00)
#   LIVE_QUIZ_NOTICE_MIN   reminder this many minutes before (default 60)
#   LIVE_QUIZ_COUNT        questions per quiz (default 10)
#   LIVE_QUIZ_TZ           time zone (default Asia/Kolkata)
#   LIVE_QUIZ_CHAT_IDS     the group id(s) where the quiz runs, comma-separated. Set this if your
#                          group is not in TARGET_CHAT_IDS (use /chatid in the group to get it)
#   LIVE_QUIZ_GROUP_LINK   your group's invite link: added to the reminder, and channels
#                          get the 1-hour reminder with it
#   LIVE_QUIZ_CHANNELS     0 (default) = groups only, 1 = channels get the quiz too

def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "off", "false", "no")


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.getenv(name, "").strip() or default)))
    except ValueError:
        return default


def _slots() -> list:
    out = []
    for part in (os.getenv("LIVE_QUIZ_SCHEDULE", "").strip() or "11:00,21:00").split(","):
        part = part.strip()
        try:
            h, m = part.split(":")
            out.append((int(h), int(m)))
        except ValueError:
            logger.warning("live quiz: ignoring bad time in LIVE_QUIZ_SCHEDULE: " + part)
    return [(h, m) for h, m in out if 0 <= h < 24 and 0 <= m < 60]


def _label(h: int, m: int) -> str:
    return datetime(2000, 1, 1, h, m).strftime("%I:%M %p").lstrip("0")


async def _mark_used(ids: list):
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO live_quiz_used (mcq_id) VALUES ($1) ON CONFLICT DO NOTHING",
                [(i,) for i in ids])
    except Exception:
        logger.exception("live quiz: could not remember which questions were used")


async def _fresh_questions(count: int) -> list:
    qs = await _fetch_questions(None, count, fresh=True)
    if len(qs) < count:                      # bank used up once -> start a new round
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM live_quiz_used")
        except Exception:
            logger.exception("live quiz: could not reset the used list")
        qs = await _fetch_questions(None, count, fresh=True)
    return qs


async def _start_scheduled(bot, chat_id: int, questions: list) -> bool:
    if chat_id in _quizzes:
        return False                         # a quiz is already running there
    t = {
        "id": "lq_" + uuid.uuid4().hex[:10], "chat_id": chat_id, "creator": 0,
        "topic": None, "questions": questions, "index": 0, "done": 0, "q": None,
        "players": {}, "names": {}, "msgs": [],
        "stop": asyncio.Event(), "task": None,
    }
    _quizzes[chat_id] = t
    await _db_start(t)
    bonus = (" + up to " + str(SPEED_BONUS_MAX) + " speed bonus") if SPEED_BONUS else ""
    try:
        await _send(
            bot, t,
            "🎯 LIVE QUIZ starting in " + str(START_DELAY) + " seconds!\n\n"
            "📚 All subjects\n"
            "❓ " + str(len(questions)) + " questions · ⏱ " + str(QUESTION_TIME) + "s each\n"
            "🏅 " + str(POINTS_CORRECT) + " pts for a correct answer" + bonus + "\n\n"
            "Everyone can play — just tap A, B, C or D. One answer per question, "
            "no changing it. Fastest correct answers win the most points! 🍀")
    except Exception:
        logger.exception("live quiz: could not post the start message in " + str(chat_id))
        _quizzes.pop(chat_id, None)
        await _db_end(t["id"])
        return False
    t["task"] = asyncio.create_task(_run(bot, t))
    _keep(t["task"])
    return True


async def _sorted_chats(bot) -> tuple:
    """(groups, channels) from TARGET_CHAT_IDS. The type is asked from Telegram,
    because a group and a channel both have -100 ids."""
    from handlers.generate import _target_chats
    groups, channels = [], []
    for chat_id in _target_chats():
        try:
            chat = await bot.get_chat(chat_id)
        except Exception:
            logger.warning("live quiz: cannot reach chat " + str(chat_id) + " (is the bot added?)")
            continue
        (channels if chat.type == "channel" else groups).append(chat_id)
    return groups, channels


def _quiz_group_ids() -> list:
    raw = os.getenv("LIVE_QUIZ_CHAT_IDS", "")
    return [int(x.strip()) for x in raw.split(",") if x.strip().lstrip("-").isdigit()]


async def chatid_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/chatid - shows the id and type of the chat it is sent in (to fill the variables)."""
    chat = update.effective_chat
    await update.effective_message.reply_text(
        "Chat ID: " + str(chat.id) + "\nType: " + str(chat.type))


async def _live_chats(bot) -> list:
    """Chats that get the quiz itself. If LIVE_QUIZ_CHAT_IDS is set, exactly those groups.
    Otherwise the groups found in TARGET_CHAT_IDS (LIVE_QUIZ_CHANNELS=1 adds channels)."""
    fixed = _quiz_group_ids()
    if fixed:
        return fixed
    groups, channels = await _sorted_chats(bot)
    return groups + (channels if _env_flag("LIVE_QUIZ_CHANNELS", False) else [])


def _group_link() -> str:
    return os.getenv("LIVE_QUIZ_GROUP_LINK", "").strip()


async def _tell_channels(bot, text: str):
    """Channels only get a short message pointing to the group (they can't play the quiz)."""
    if not _group_link() or _env_flag("LIVE_QUIZ_CHANNELS", False):
        return
    _, channels = await _sorted_chats(bot)
    for chat_id in channels:
        try:
            await bot.send_message(chat_id, text)
        except Exception:
            logger.exception("live quiz: could not post in channel " + str(chat_id))


async def _notice_job(context: ContextTypes.DEFAULT_TYPE):
    label = context.job.data["label"]
    minutes = context.job.data["minutes"]
    when = "in 1 hour" if minutes == 60 else "in " + str(minutes) + " minutes"
    link = _group_link()
    text = ("⏰ LIVE QUIZ " + when + " — at " + label + " IST!\n"
            "📚 " + str(context.job.data["count"]) + " questions, all subjects. "
            "Be ready, the first correct answers win the most points. 🏆")
    if link:
        text += "\n\n👉 Join the quiz here: " + link
    for chat_id in await _live_chats(context.bot):
        try:
            await context.bot.send_message(chat_id, text)
        except Exception:
            logger.exception("live quiz: could not post the reminder in " + str(chat_id))
    await _tell_channels(context.bot, text)


async def _quiz_job(context: ContextTypes.DEFAULT_TYPE):
    count = context.job.data["count"]
    try:
        questions = await _fresh_questions(count)
    except Exception:
        logger.exception("live quiz: could not load questions for the scheduled quiz")
        return
    if not questions:
        logger.warning("live quiz: no approved questions, scheduled quiz skipped")
        for admin in ADMIN_IDS[:1]:
            try:
                await context.bot.send_message(
                    admin, "⚠️ The scheduled live quiz was skipped: no approved questions in the bank.")
            except Exception:
                pass
        return
    started = 0
    for chat_id in await _live_chats(context.bot):
        if await _start_scheduled(context.bot, chat_id, questions):
            started += 1
    if started:
        await _mark_used([q["id"] for q in questions])


def schedule_live_quizzes(app: Application):
    if not _env_flag("LIVE_QUIZ_AUTO", True):
        logger.info("live quiz: daily scheduled quizzes are switched off (LIVE_QUIZ_AUTO=0)")
        return
    if app.job_queue is None:
        logger.warning("live quiz: JobQueue missing, daily quizzes disabled")
        return
    tz = ZoneInfo(os.getenv("LIVE_QUIZ_TZ", "").strip() or "Asia/Kolkata")
    count = _env_int("LIVE_QUIZ_COUNT", DEFAULT_QUESTIONS, 1, MAX_QUESTIONS)
    notice = _env_int("LIVE_QUIZ_NOTICE_MIN", 60, 0, 600)
    grace = {"misfire_grace_time": 300, "coalesce": True}
    for h, m in _slots():
        label = _label(h, m)
        app.job_queue.run_daily(
            _quiz_job, dtime(h, m, tzinfo=tz), data={"count": count},
            name="live_quiz_" + label, job_kwargs=grace)
        if notice:
            when = datetime(2000, 1, 1, h, m) - timedelta(minutes=notice)
            app.job_queue.run_daily(
                _notice_job, dtime(when.hour, when.minute, tzinfo=tz),
                data={"label": label, "count": count, "minutes": notice},
                name="live_notice_" + label, job_kwargs=grace)
        logger.info("live quiz: scheduled daily at " + label + " (" + str(tz) + ")")


# ─── Registration (called from bot.py) ───────────────────────────────

def register_live_quiz(app: Application, group: int = -3):
    """Adds the live quiz handlers in their own handler group, so they never
    interfere with the existing handlers."""
    app.add_handler(CommandHandler("livequiz", livequiz_handler), group=group)
    app.add_handler(CommandHandler("stopquiz", stopquiz_handler), group=group)
    app.add_handler(CommandHandler("quizstatus", quizstatus_handler), group=group)
    app.add_handler(CommandHandler("chatid", chatid_handler), group=group)
    app.add_handler(CommandHandler("leaderboard", live_leaderboard_handler), group=group)
    # block=False: many people can tap at the same moment without queueing behind each other
    app.add_handler(CallbackQueryHandler(live_answer_callback, pattern=r"^lq:", block=False),
                    group=group)
    schedule_live_quizzes(app)
