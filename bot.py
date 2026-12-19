"""
MedArena Bot — Main Entry Point
"""

import logging

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes
)

from config import BOT_TOKEN

from handlers.start import start_handler, help_handler

from handlers.import_mcq import (
    handle_explanation_text
)

# Polls / text / images / PDFs sent by an admin in a private chat become AI drafts
# (with "send to group" approval). Everything else still uses the old importer.
from handlers.source_draft import (
    source_poll_handler,
    source_text_mcq_handler,
    source_photo_handler,
    source_pdf_handler,
    handle_source_text
)

from handlers.quiz import (
    quiz_menu_handler,
    start_group_quiz,
    join_quiz_handler,
    quiz_callback_handler
)

from handlers.battle import (
    battle_handler,
    group_battle_handler,
    battle_setup_callback,
    battle_topic_text_handler,
    accept_battle_handler,
    battle_callback_handler
)

from handlers.stats import (
    stats_handler,
    leaderboard_handler
)

from handlers.revision import (
    revision_handler,
    bookmarks_handler,
    wrong_bank_handler,
    revision_callback_handler
)

from handlers.admin import (
    admin_handler,
    admin_callback_handler,
    handle_admin_search,
    pending_approval_handler
)

from handlers.search import (
    search_handler,
    search_callback_handler,
    handle_search_text
)

from handlers.generate import (
    generate_handler,
    generate_callback_handler
)

from handlers.auto_generate import (
    auto_handler,
    schedule_auto
)

# NEW: admin image browser / delete
from handlers.admin_images import (
    cmd_images,
    images_callback,
    images_text_handler
)

# NEW: sort questions by subject + integrated questions
from handlers.recategorize import cmd_recategorize, recat_callback
from handlers.duplicates import cmd_duplicates, dup_callback

# NEW: knockout tournament (played in the group chat)
from handlers.tournament import (
    tournament_handler,
    endtournament_handler,
    tournament_callback
)

# NEW: live Kahoot-style group quiz (/livequiz /stopquiz /quizstatus)
from handlers.live_quiz import register_live_quiz, recover_live_quizzes

# NEW: admin backup / restore (/backup /restore)
from handlers.backup import backup_command, restore_command

from services.database import init_db


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

logger = logging.getLogger(__name__)


async def post_init(application: Application):
    await init_db()
    logger.info("Database initialized successfully")
    # Deletes leftover messages of a live quiz that a restart cut off
    await recover_live_quizzes(application.bot)


async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    handled = await handle_explanation_text(update, context)

    if handled:
        return

    handled = await handle_search_text(update, context)

    if handled:
        return

    # Admin is in the middle of an admin edit/search: that wins.
    if context.user_data.get("awaiting_edit_text") or context.user_data.get("admin_search_mode"):
        await handle_admin_search(update, context)
        return

    # Any other text from an admin in a private chat -> AI draft with approval
    handled = await handle_source_text(update, context)

    if handled:
        return

    await handle_admin_search(update, context)


def main():

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    # START AND HELP
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("help", help_handler))

    # QUIZ
    app.add_handler(CommandHandler("quiz", quiz_menu_handler))
    app.add_handler(CommandHandler("startquiz", start_group_quiz))
    app.add_handler(CommandHandler("joingame", join_quiz_handler))

    # BATTLE
    app.add_handler(CommandHandler("battle", battle_handler))
    app.add_handler(CommandHandler("groupbattle", group_battle_handler))

    # STATS
    app.add_handler(CommandHandler("stats", stats_handler))
    app.add_handler(CommandHandler("leaderboard", leaderboard_handler))

    # REVISION
    app.add_handler(CommandHandler("revision", revision_handler))
    app.add_handler(CommandHandler("bookmarks", bookmarks_handler))
    app.add_handler(CommandHandler("wrongbank", wrong_bank_handler))

    # SEARCH
    app.add_handler(CommandHandler("search", search_handler))

    # AI GENERATOR
    app.add_handler(CommandHandler("generate", generate_handler))

    # AUTO GENERATION
    app.add_handler(CommandHandler("auto", auto_handler))
    schedule_auto(app)

    # ADMIN
    app.add_handler(CommandHandler("admin", admin_handler))
    app.add_handler(CommandHandler("pending", pending_approval_handler))

    # ADMIN IMAGE BANK (browse + delete)
    app.add_handler(CommandHandler("images", cmd_images))
    app.add_handler(CommandHandler("recategorize", cmd_recategorize))
    app.add_handler(CommandHandler("duplicates", cmd_duplicates))

    # KNOCKOUT TOURNAMENT
    app.add_handler(CommandHandler("tournament", tournament_handler))
    app.add_handler(CommandHandler("endtournament", endtournament_handler))

    # BACKUP / RESTORE (admin only)
    # /restore works as a reply to the zip, or as the caption of the zip itself
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(CommandHandler("restore", restore_command))
    app.add_handler(
        MessageHandler(
            filters.Document.ALL & filters.CaptionRegex(r'^/restore'),
            restore_command
        )
    )

    # LIVE GROUP QUIZ (own handler group -3; /leaderboard shows live standings
    # only while a live quiz runs in that chat, otherwise the normal one answers)
    register_live_quiz(app)

    # ADMIN IMAGE EDIT (reply to the "send new subject/note" prompt)
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            images_text_handler
        ),
        group=-2
    )

    # BATTLE TOPIC INPUT
    # FIX: group=-1 so it runs BEFORE every other text handler.
    # In python-telegram-bot only the first matching handler in a group
    # runs, so putting this in the default group made it swallow all text
    # and block search / explanation / admin text handling.
    # It raises ApplicationHandlerStop itself when it handles a topic.
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            battle_topic_text_handler
        ),
        group=-1
    )

    # MCQ IMPORT
    app.add_handler(
        MessageHandler(filters.POLL, source_poll_handler)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(
                r'(?i)(^\d+[\.\)]|^Q[\.\)]|^Question)'
            ),
            source_text_mcq_handler
        )
    )

    app.add_handler(
        MessageHandler(filters.Document.PDF, source_pdf_handler)
    )

    app.add_handler(
        MessageHandler(filters.PHOTO, source_photo_handler)
    )

    # GENERAL TEXT
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text
        )
    )

    # QUIZ CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            quiz_callback_handler,
            pattern=r'^quiz_'
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            quiz_callback_handler,
            pattern=r'^(my_stats|leaderboard)$'
        )
    )

    # BATTLE SETUP CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            battle_setup_callback,
            pattern=r'^bsetup_'
        )
    )

    # BATTLE ACCEPTANCE
    app.add_handler(
        CallbackQueryHandler(
            accept_battle_handler,
            pattern=r'^accept_battle_'
        )
    )

    # BATTLE MENU
    app.add_handler(
        CallbackQueryHandler(
            battle_callback_handler,
            pattern=r'^battle_'
        )
    )

    # BATTLE ANSWERS
    app.add_handler(
        CallbackQueryHandler(
            battle_callback_handler,
            pattern=r'^ba\|'
        )
    )

    # REVISION CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            revision_callback_handler,
            pattern=r'^rev_'
        )
    )

    # ADMIN CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            admin_callback_handler,
            pattern=r'^adm_'
        )
    )

    # TOURNAMENT CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            tournament_callback,
            pattern=r'^tn_'
        )
    )

    # DUPLICATES CALLBACKS
    app.add_handler(CallbackQueryHandler(dup_callback, pattern=r'^dup:'))

    # RECATEGORIZE CALLBACKS
    app.add_handler(CallbackQueryHandler(recat_callback, pattern=r'^recat_'))

    # ADMIN IMAGE BANK CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            images_callback,
            pattern=r'^img(nav|del|yes|no|edit|q):'
        )
    )

    # SEARCH CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            search_callback_handler,
            pattern=r'^srch_'
        )
    )

    # GENERATE CALLBACKS
    app.add_handler(
        CallbackQueryHandler(
            generate_callback_handler,
            pattern=r'^gen_'
        )
    )

    logger.info("MedArena bot starting...")

    # False: messages you send while the bot is restarting are handled when it is back.
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
