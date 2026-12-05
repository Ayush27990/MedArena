"""
Knockout Tournament (played in the group chat)

  /tournament [topic]     admin starts a lobby; players tap Join
                          (topic is matched against subject, topic and question text)
  Start button            admin starts the knockout bracket
  /endtournament          admin stops a running tournament
  🚩 Report button        on every question; the report goes to the admin (handlers/report.py)
  When it ends, questions and other tournament messages are deleted; only the result stays.

Rules
  - 1v1 matches, one match at a time, everyone watches in the group
  - every match has QUESTIONS_PER_MATCH questions; BOTH players answer each one
  - the player with MORE CORRECT answers wins the match
  - tie on correct answers: the player with the faster total time on their
    correct answers wins (still equal: coin toss)
  - odd number of players: some players get a "bye" (free pass) in round 1
  - in a PRIVATE chat with the bot it runs in test mode, with practice bot players
"""

import asyncio
import logging
import os
import random
import time
import uuid
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter
from telegram.ext import ContextTypes
from config import ADMIN_IDS
from services.database import get_pool, upsert_user, add_xp

logger = logging.getLogger(__name__)

# ─── Settings you can change ─────────────────────────────────────────
MAX_PLAYERS = 32
MIN_PLAYERS = 2
QUESTIONS_PER_MATCH = 5   # both players answer every question
TIME_SHORT_Q = 30         # seconds for a short question
TIME_LONG_Q = 60          # seconds for a long question
LONG_Q_WORDS = 60         # question + options with this many words (or more) = long
MIN_QUESTIONS_NEEDED = 10
XP_MATCH_WIN = 20
XP_CHAMPION = 100
CLEANUP_DELAY = 60        # seconds after the result before questions disappear (time to report)

# Channels a player must join before entering. Set in your host's environment variables:
#   REQUIRED_CHANNELS=@channel_one,@channel_two
# Private channel:  -1001234567890|https://t.me/+inviteCode
# The bot MUST be an admin in every listed channel. Empty = no check.
REQUIRED_CHANNELS = []    # list of (chat_id or @username, join link)
for _item in os.getenv("REQUIRED_CHANNELS", "").split(","):
    _chat, _, _link = _item.strip().partition("|")
    if not _chat:
        continue
    if _chat.lstrip("-").isdigit():
        REQUIRED_CHANNELS.append((int(_chat), _link))
    else:
        _chat = "@" + _chat.lstrip("@")
        REQUIRED_CHANNELS.append((_chat, _link or "https://t.me/" + _chat[1:]))

# chat_id -> tournament state (kept in memory; lost if the bot restarts)
_tournaments: dict = {}
_cleanup_tasks: set = set()   # keeps delayed clean-up tasks alive


async def _say(bot, t: dict, text: str, **kwargs):
    """Send a temporary tournament message (deleted when the tournament ends)."""
    msg = await bot.send_message(t["chat_id"], text, **kwargs)
    t["msgs"].append(msg.message_id)
    return msg


async def _cleanup(bot, chat_id: int, message_ids: list, delay: float):
    await asyncio.sleep(delay)
    for mid in message_ids:
        for attempt in (1, 2):
            try:
                await bot.delete_message(chat_id=chat_id, message_id=mid)
                break
            except RetryAfter as e:          # Telegram flood limit: wait, then try once more
                wait = e.retry_after
                await asyncio.sleep(getattr(wait, "total_seconds", lambda: wait)() + 1)
            except Exception as e:
                logger.warning("Could not delete tournament message: " + str(e))
                break


# ─── Small helpers ───────────────────────────────────────────────────

def _is_admin(user_id: int, t: dict | None = None) -> bool:
    return user_id in ADMIN_IDS or bool(t and t["creator"] == user_id)


def _name(user) -> str:
    return (user.full_name or user.username or "Player")[:25]


async def _count_questions(subject):
    pool = await get_pool()
    sql = "SELECT COUNT(*) FROM mcqs WHERE approved = TRUE"
    params = []
    if subject:
        sql += (" AND (subject ILIKE $1 OR topic ILIKE $1 OR question ILIKE $1"
                ' OR EXISTS (SELECT 1 FROM unnest(related_subjects) rs WHERE rs ILIKE $1))')
        params.append("%" + subject + "%")
    async with pool.acquire() as conn:
        return await conn.fetchval(sql, *params)


async def _fetch_questions(subject, limit):
    pool = await get_pool()
    sql = "SELECT * FROM mcqs WHERE approved = TRUE"
    params = []
    if subject:
        sql += (" AND (subject ILIKE $1 OR topic ILIKE $1 OR question ILIKE $1"
                ' OR EXISTS (SELECT 1 FROM unnest(related_subjects) rs WHERE rs ILIKE $1))')
        params.append("%" + subject + "%")
    sql += " ORDER BY RANDOM() LIMIT " + str(int(limit))
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *params)


async def _pick_questions(t: dict):
    """Questions for one match. Avoids repeating questions already used in this tournament."""
    rows = await _fetch_questions(t["subject"], 40)
    fresh = [r for r in rows if r["id"] not in t["used"]]
    pool = fresh if len(fresh) >= QUESTIONS_PER_MATCH else list(rows)
    chosen = pool[:QUESTIONS_PER_MATCH]
    for r in chosen:
        t["used"].add(r["id"])
    return chosen


def _round_name(size: int) -> str:
    if size == 2:
        return "🏆 Final"
    if size == 4:
        return "Semi-finals"
    if size == 8:
        return "Quarter-finals"
    return "Round of " + str(size)


def _make_pairs(players: list):
    """Pairs for one round. Odd/uneven numbers give byes (a player paired with None)."""
    n = len(players)
    size = 1
    while size < n:
        size *= 2
    byes = size - n
    pairs, i = [], 0
    for _ in range(byes):
        pairs.append((players[i], None))
        i += 1
    while i < n:
        pairs.append((players[i], players[i + 1]))
        i += 2
    return pairs, size


# ─── Channel subscription check ──────────────────────────────────────

async def _missing_channels(bot, user_id: int) -> list:
    """Required channels this user has not joined. If a check fails, it counts as not joined."""
    missing = []
    for chat, link in REQUIRED_CHANNELS:
        try:
            m = await bot.get_chat_member(chat, user_id)
            joined = (m.status in ("creator", "administrator", "member")
                      or (m.status == "restricted" and m.is_member))
        except Exception as e:
            logger.warning("Cannot check channel " + str(chat) + " (is the bot an admin there?): " + str(e))
            joined = False
        if not joined:
            missing.append((chat, link))
    return missing


_channel_info: dict = {}   # channel -> (title, join link), looked up once


async def _channel_button(bot, chat, link: str):
    """(title, link) for a channel. Without a link in REQUIRED_CHANNELS the bot finds or makes one."""
    if chat in _channel_info:
        return _channel_info[chat]
    title = str(chat).lstrip("@")
    try:
        info = await bot.get_chat(chat)
        title = info.title or title
        if not link:
            link = ("https://t.me/" + info.username) if info.username else info.invite_link
        if not link:      # needs the admin right "Invite users via link"
            link = (await bot.create_chat_invite_link(chat)).invite_link
    except Exception as e:
        logger.warning("No join link for channel " + str(chat) + ": " + str(e))
    if link:
        _channel_info[chat] = (title, link)
    return title, link


async def _show_channels(bot, t: dict):
    """Posts the join buttons (again at most every 30 seconds, so they stay visible)."""
    if time.monotonic() - t.get("channels_shown", -1000) < 30:
        return
    t["channels_shown"] = time.monotonic()
    rows = []
    for chat, link in REQUIRED_CHANNELS:
        title, link = await _channel_button(bot, chat, link)
        if link:
            rows.append([InlineKeyboardButton("📢 " + title, url=link)])
    text = "📢 To play, join all these channels, then tap ✋ Join again."
    if len(rows) < len(REQUIRED_CHANNELS):
        text += "\n⚠️ Some links are missing. Admin: let the bot invite users in every channel."
    try:
        await _say(bot, t, text, reply_markup=InlineKeyboardMarkup(rows))
    except Exception:
        t.pop("channels_shown", None)
        logger.exception("Could not show the channel buttons")


# ─── Lobby ───────────────────────────────────────────────────────────

def _lobby_text(t: dict) -> str:
    names = list(t["players"].values())
    text = "🏆 Knockout Tournament\n"
    if t["subject"]:
        text += "📚 Topic: " + t["subject"] + "\n"
    text += ("⚔️ 1v1 matches · " + str(QUESTIONS_PER_MATCH) +
             " questions each · most correct answers wins\n")
    text += "\n👥 Players (" + str(len(names)) + "/" + str(MAX_PLAYERS) + "):\n"
    if names:
        text += "\n".join(str(i + 1) + ". " + n for i, n in enumerate(names))
    else:
        text += "— nobody yet —"
    text += "\n\nTap Join to enter. An admin taps Start when everyone is in."
    text += "\n(Odd number of players? Some get a free pass — a bye — in round 1.)"
    if t.get("test"):
        text += ("\n\n🧪 TEST MODE (private chat): tap “🤖 Add test player” to add practice "
                 "opponents that answer on their own. Join yourself to play.")
    return text


def _lobby_markup(t: dict = None) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("✋ Join", callback_data="tn_join"),
         InlineKeyboardButton("🚪 Leave", callback_data="tn_leave")],
        [InlineKeyboardButton("▶ Start tournament", callback_data="tn_start"),
         InlineKeyboardButton("❌ Cancel", callback_data="tn_cancel")],
    ]
    if t:
        rows.insert(0, [InlineKeyboardButton("🤖 Add bot player", callback_data="tn_bot")])
    return InlineKeyboardMarkup(rows)


async def _edit_lobby(bot, t: dict, text: str = None, markup="keep"):
    try:
        await bot.edit_message_text(
            chat_id=t["chat_id"], message_id=t["lobby_msg_id"],
            text=text if text is not None else _lobby_text(t),
            reply_markup=_lobby_markup(t) if markup == "keep" else markup)
    except Exception as e:
        if "not modified" not in str(e).lower():
            logger.warning("Could not update the lobby: " + str(e))


async def _close_lobby(bot, t: dict):
    await _edit_lobby(bot, t, text="❌ Tournament cancelled.", markup=None)
    await _cleanup(bot, t["chat_id"], t["msgs"], 0)


async def tournament_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if not msg or not user or not chat:
        return
    if user.id not in ADMIN_IDS:
        await msg.reply_text("⛔ Only admins can start a tournament.")
        return
    if chat.id in _tournaments:
        await msg.reply_text("A tournament is already open here. Use /endtournament to stop it.")
        return

    subject = " ".join(context.args or []).strip() or None
    found = await _count_questions(subject)
    if found < MIN_QUESTIONS_NEEDED:
        await msg.reply_text(
            "❌ Not enough approved questions" + (" for “" + subject + "”" if subject else "") +
            " (found " + str(found) + ", need at least " + str(MIN_QUESTIONS_NEEDED) + ").")
        return

    t = {
        "chat_id": chat.id, "creator": user.id, "subject": subject,
        "players": {}, "status": "lobby", "lobby_msg_id": None,
        "cancel": False, "q": None, "used": set(), "task": None,
        "test": chat.type == "private",   # private chat = test mode with practice bot players
        "bots": set(), "bot_n": 0, "bg": set(),
        "msgs": [], "results": [],
    }
    _tournaments[chat.id] = t
    sent = await msg.reply_text(_lobby_text(t), reply_markup=_lobby_markup(t))
    t["lobby_msg_id"] = sent.message_id


async def endtournament_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if not msg or not user or not chat:
        return
    t = _tournaments.get(chat.id)
    if not t:
        await msg.reply_text("No tournament is running here.")
        return
    if not _is_admin(user.id, t):
        await msg.reply_text("⛔ Only admins can stop a tournament.")
        return
    t["cancel"] = True
    _tournaments.pop(chat.id, None)      # free the group at once, even if the game is stuck
    if t.get("task"):
        t["task"].cancel()               # its clean-up removes the questions
    else:
        await _close_lobby(context.bot, t)
    await msg.reply_text("🛑 Tournament stopped.")


# ─── Buttons ─────────────────────────────────────────────────────────

async def tournament_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data or not q.message:
        return
    t = _tournaments.get(q.message.chat_id)
    if not t:
        await q.answer("This tournament is over.")
        return

    user = q.from_user
    data = q.data

    if data.startswith("tn_a:"):
        parts = data.split(":")
        if len(parts) == 3:
            await _handle_answer(q, t, parts[1], parts[2])
        else:
            await q.answer()
        return

    if t["status"] != "lobby":
        await q.answer("The tournament has already started.")
        return

    if data == "tn_join":
        if user.id in t["players"]:
            await q.answer("You already joined!")
            return
        if len(t["players"]) >= MAX_PLAYERS:
            await q.answer("The tournament is full.", show_alert=True)
            return
        if user.id not in ADMIN_IDS:
            missing = await _missing_channels(context.bot, user.id)
            if missing:
                await q.answer("❌ Join all our channels first (buttons in the group), "
                               "then tap Join again.", show_alert=True)
                await _show_channels(context.bot, t)
                return
            # things may have changed while we were checking
            if (_tournaments.get(t["chat_id"]) is not t or t["status"] != "lobby"
                    or len(t["players"]) >= MAX_PLAYERS):
                await q.answer("Joining is closed.")
                return
        t["players"][user.id] = _name(user)
        try:
            await upsert_user(user.id, user.username or "", user.full_name or "")
        except Exception:
            logger.exception("upsert_user failed")
        await q.answer("✅ You're in!")
        await _edit_lobby(context.bot, t)
        return

    if data == "tn_leave":
        if user.id in t["players"]:
            t["players"].pop(user.id)
            await q.answer("You left.")
            await _edit_lobby(context.bot, t)
        else:
            await q.answer("You haven't joined.")
        return

    if data == "tn_bot":
        if not _is_admin(user.id, t):
            await q.answer("Only admins can add bot players.", show_alert=True)
            return
        if len(t["players"]) >= MAX_PLAYERS:
            await q.answer("The tournament is full.", show_alert=True)
            return
        t["bot_n"] += 1
        bot_id = -t["bot_n"]
        t["players"][bot_id] = "🤖 Bot " + str(t["bot_n"])
        t["bots"].add(bot_id)
        await q.answer("Added " + t["players"][bot_id])
        await _edit_lobby(context.bot, t)
        return

    if data == "tn_cancel":
        if not _is_admin(user.id, t):
            await q.answer("Only admins can cancel.", show_alert=True)
            return
        _tournaments.pop(t["chat_id"], None)
        await q.answer("Cancelled")
        await _close_lobby(context.bot, t)
        return

    if data == "tn_start":
        if not _is_admin(user.id, t):
            await q.answer("Only admins can start.", show_alert=True)
            return
        if len(t["players"]) < MIN_PLAYERS:
            await q.answer("Need at least " + str(MIN_PLAYERS) + " players.", show_alert=True)
            return
        t["status"] = "running"
        await q.answer("Starting!")
        await _edit_lobby(
            context.bot, t,
            text="🏆 Tournament started with " + str(len(t["players"])) + " players! Good luck 🍀",
            markup=None)
        t["task"] = asyncio.create_task(_run_tournament(context.bot, t))
        return

    await q.answer()


# ─── Answers ─────────────────────────────────────────────────────────

def _apply_answer(q: dict, uid: int, letter: str) -> str:
    """Records one player's answer. Returns: not_player | already | ok.
    No awaits in here, so two quick taps can't race."""
    if uid not in q["players"]:
        return "not_player"
    if uid in q["answers"]:
        return "already"
    q["answers"][uid] = {
        "letter": letter,
        "correct": letter == q["correct"],
        "time": time.monotonic() - q["start"],
    }
    if len(q["answers"]) >= len(q["players"]):
        q["event"].set()          # both answered: close the question early
    return "ok"


async def _handle_answer(query, t: dict, token: str, letter: str):
    """A player tapped A/B/C/D."""
    q = t.get("q")
    if not q or q["token"] != token:
        await query.answer("This question is closed.")
        return
    result = _apply_answer(q, query.from_user.id, letter)
    if result == "not_player":
        await query.answer("Only the two players in this match can answer 🙂", show_alert=True)
    elif result == "already":
        await query.answer("You already answered this one.")
    else:
        await query.answer("🔒 Answer locked in!")


async def _bot_answer(t: dict, state: dict, pid: int, letters: list):
    """A practice (test) player: answers after a few seconds, right about 60% of the time."""
    await asyncio.sleep(random.uniform(3, 15))
    if t.get("q") is not state:
        return
    if random.random() < 0.6:
        letter = state["correct"]
    else:
        wrong = [l for l in letters if l != state["correct"]] or [state["correct"]]
        letter = random.choice(wrong)
    _apply_answer(state, pid, letter)


# ─── Playing the tournament ──────────────────────────────────────────

def _time_for(mcq) -> int:
    """30s for a short question, 60s for a long one (counted by words in question + options)."""
    parts = [mcq["question"]] + [mcq.get("option_" + c) for c in "abcde"]
    words = sum(len(str(x).split()) for x in parts if x)
    return TIME_LONG_Q if words >= LONG_Q_WORDS else TIME_SHORT_Q


async def _ask_question(bot, t: dict, mcq, q_no: int, p1: dict, p2: dict, scores: dict):
    """Post one question; both players answer. Returns {player_id: {"correct", "time", "letter"}}."""
    chat_id = t["chat_id"]

    opts = [("A", mcq["option_a"]), ("B", mcq["option_b"]),
            ("C", mcq["option_c"]), ("D", mcq["option_d"])]
    if mcq.get("option_e"):
        opts.append(("E", mcq["option_e"]))
    opts = [(l, o) for l, o in opts if o and str(o).strip()]

    time_limit = _time_for(mcq)
    token = uuid.uuid4().hex[:6]
    state = {
        "token": token, "players": {p1["id"], p2["id"]}, "answers": {},
        "correct": mcq["correct"], "event": asyncio.Event(), "start": time.monotonic(),
    }
    t["q"] = state

    def header(s1, s2):
        return ("❓ Question " + str(q_no) + "/" + str(QUESTIONS_PER_MATCH) + " · " +
                p1["name"] + " " + str(s1) + " : " + str(s2) + " " + p2["name"])

    text = (header(scores[p1["id"]], scores[p2["id"]]) + "\n\n" + str(mcq["question"]) + "\n\n" +
            "\n".join(l + ". " + str(o) for l, o in opts) +
            "\n\n⏱ " + str(time_limit) + "s · both players answer · the answer stays hidden until the end")
    report_row = [InlineKeyboardButton("🚩 Report question", callback_data="rep_q:" + str(mcq["id"]))]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(l, callback_data="tn_a:" + token + ":" + l) for l, _ in opts],
        report_row,
    ])

    photo_id = None
    if mcq.get("image_file_id"):
        try:
            pm = await bot.send_photo(chat_id, mcq["image_file_id"])
            photo_id = pm.message_id
            t["msgs"].append(photo_id)
        except Exception:
            logger.exception("Could not send the tournament image")

    msg = await _say(bot, t, text, reply_markup=kb)
    state["start"] = time.monotonic()

    for pid in (p1["id"], p2["id"]):
        if pid in t["bots"]:
            task = asyncio.create_task(_bot_answer(t, state, pid, [l for l, _ in opts]))
            t["bg"].add(task)
            task.add_done_callback(t["bg"].discard)

    try:
        await asyncio.wait_for(state["event"].wait(), timeout=time_limit)
    except asyncio.TimeoutError:
        pass
    t["q"] = None   # closes the question: later taps are ignored

    answers = state["answers"]
    new_scores = dict(scores)
    lines = []
    for p in (p1, p2):
        a = answers.get(p["id"])
        if a is None:
            lines.append("⏱ " + p["name"] + " — no answer")
        elif a["correct"]:
            new_scores[p["id"]] += 1
            lines.append("✅ " + p["name"] + " — correct (" + format(a["time"], ".1f") + "s)")
        else:
            lines.append("❌ " + p["name"] + " — wrong (chose " + a["letter"] + ")")

    correct_text = dict(opts).get(mcq["correct"], "")
    result = (header(new_scores[p1["id"]], new_scores[p2["id"]]) + "\n\n" + str(mcq["question"]) +
              "\n\n" + "\n".join(lines) +
              "\n\nCorrect answer: " + str(mcq["correct"]) + ". " + str(correct_text))
    explanation = (mcq.get("explanation") or "").strip()
    if explanation:
        result += "\n\n📖 " + explanation[:500]
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=msg.message_id, text=result,
                                    reply_markup=InlineKeyboardMarkup([report_row]))
    except Exception:
        logger.exception("Could not show the question result")

    await asyncio.sleep(5)
    if photo_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=photo_id)
            t["msgs"].remove(photo_id)
        except Exception:
            pass
    return answers


async def _play_match(bot, t: dict, p1: dict, p2: dict, round_label: str):
    """Plays one match. Returns the winner (a player dict) or None if cancelled."""
    chat_id = t["chat_id"]
    await _say(
        bot, t,
        "⚔️ " + round_label + "\n" + p1["name"] + "  vs  " + p2["name"] +
        "\n\n" + str(QUESTIONS_PER_MATCH) + " questions — the player with the most correct "
        "answers wins. If it's a tie, faster answers win. Get ready…")
    await asyncio.sleep(4)

    questions = await _pick_questions(t)
    if not questions:
        await bot.send_message(chat_id, "❌ No questions available. Tournament stopped.")
        t["cancel"] = True
        return None

    scores = {p1["id"]: 0, p2["id"]: 0}
    times = {p1["id"]: 0.0, p2["id"]: 0.0}     # total time of CORRECT answers (tie-break)
    idle = 0

    for q_no in range(1, QUESTIONS_PER_MATCH + 1):
        if t["cancel"]:
            return None
        mcq = questions[(q_no - 1) % len(questions)]
        answers = await _ask_question(bot, t, mcq, q_no, p1, p2, scores)
        if t["cancel"]:
            return None
        for uid, a in answers.items():
            if a["correct"]:
                scores[uid] += 1
                times[uid] += a["time"]
        idle = idle + 1 if not answers else 0
        if idle >= 2:           # both players away for 2 questions in a row
            break

    s1, s2 = scores[p1["id"]], scores[p2["id"]]
    t1, t2 = times[p1["id"]], times[p2["id"]]
    if s1 > s2:
        winner, note = p1, ""
    elif s2 > s1:
        winner, note = p2, ""
    elif s1 > 0 and t1 != t2:
        winner = p1 if t1 < t2 else p2
        note = " (tied on score — faster correct answers win ⚡)"
    else:
        winner = random.choice([p1, p2])
        note = " (tied — decided by a coin toss 🪙)"

    loser = p2 if winner is p1 else p1
    t["results"].append(round_label + ": " + winner["name"] + " beat " + loser["name"] + " " +
                        str(max(s1, s2)) + "–" + str(min(s1, s2)))
    await _say(
        bot, t,
        "🏁 " + winner["name"] + " wins the match " + str(max(s1, s2)) + "–" + str(min(s1, s2)) +
        "!" + note)
    try:
        await add_xp(winner["id"], XP_MATCH_WIN)
    except Exception:
        logger.exception("add_xp failed")
    return winner


async def _run_tournament(bot, t: dict):
    chat_id = t["chat_id"]
    try:
        players = [{"id": uid, "name": name} for uid, name in t["players"].items()]
        random.shuffle(players)
        current = players
        runner_up = None

        while len(current) > 1:
            if t["cancel"]:
                return
            pairs, size = _make_pairs(current)
            label = _round_name(size)

            lines = ["🏆 " + label, ""]
            for a, b in pairs:
                if b is None:
                    lines.append("🎟 " + a["name"] + " — bye (goes straight through)")
                else:
                    lines.append("⚔️ " + a["name"] + " vs " + b["name"])
            await _say(bot, t, "\n".join(lines))
            await asyncio.sleep(5)

            winners = []
            for a, b in pairs:
                if t["cancel"]:
                    return
                if b is None:
                    winners.append(a)
                    continue
                w = await _play_match(bot, t, a, b, label)
                if w is None:
                    return
                winners.append(w)
                if size == 2:
                    runner_up = b if w["id"] == a["id"] else a
                await asyncio.sleep(3)
            current = winners

        champion = current[0]
        text = "🏆🏆🏆 CHAMPION: " + champion["name"] + " 🏆🏆🏆"
        if runner_up:
            text += "\n🥈 Runner-up: " + runner_up["name"]
        text += "\n\n🎉 Congratulations! +" + str(XP_CHAMPION) + " XP for the champion."
        if t["results"]:
            text += "\n\n📋 Match results\n" + "\n".join(t["results"])
        await bot.send_message(chat_id, text)
        t["finished"] = True
        try:
            await add_xp(champion["id"], XP_CHAMPION)
        except Exception:
            logger.exception("add_xp failed")

    except Exception:
        logger.exception("Tournament crashed")
        try:
            await bot.send_message(chat_id, "❌ The tournament stopped because of an error.")
        except Exception:
            pass
    finally:
        # Remove the questions: after a short pause if it finished, at once if stopped.
        ids = [t["lobby_msg_id"]] + t["msgs"]
        delay = CLEANUP_DELAY if t.get("finished") else 0
        task = asyncio.create_task(_cleanup(bot, chat_id, ids, delay))
        _cleanup_tasks.add(task)
        task.add_done_callback(_cleanup_tasks.discard)
        if _tournaments.get(chat_id) is t:
            _tournaments.pop(chat_id, None)
