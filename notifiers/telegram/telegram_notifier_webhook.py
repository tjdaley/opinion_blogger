"""
telegram_notifier_webhook.py - FastAPI webhook for inbound Telegram updates.

Plug-compatible with the twilio/clicksend webhooks: exposes `app`, /healthz,
and an inbound endpoint. Authentication uses Telegram's own scheme: when you
register the webhook via setWebhook, you supply a `secret_token` and Telegram
includes it in the X-Telegram-Bot-Api-Secret-Token header on every update.

Telegram has no TwiML-style inline reply, so responses go out as a fresh
sendMessage call via telegram_notifier.send().
"""
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

import notifiers.telegram.telegram_notifier as telegram_notifier
from db.connection import opinion_tracking_repo, court_opinion_repo
from post_migrator import index_opinions_with_google
from util.loggerfactory import LoggerFactory
from util.settings import settings

logger = LoggerFactory.create_logger(__name__)

app = FastAPI(title="Opinion Blogger Webhook (Telegram)")

HELP_TEXT = (
    "Commands:\n"
    "  id\n"
    "  status\n"
    "  retry <case_number>\n"
    "  upload\n"
    "  instagram [dry]\n"
    "  threads [dry]\n"
    "  facebook [dry]\n"
    "  weekly_synopsis [dry]\n"
    "  scotx_synopsis [dry]\n"
    "  promote\n"
    "  approve\n"
    "  all\n"
    "  help"
)


async def _run_retry(case_number: str):
    """Background task: reset a case to pending-analysis and re-run the classifier."""
    try:
        row = opinion_tracking_repo.select_one(condition={"case_number": case_number})
        if not row:
            _reply(f"retry {case_number}: case not found")
            return

        row.status = "pending-analysis"
        opinion_tracking_repo.update(row.id, row.model_dump(mode="json"))

        from classify_opinions import classify_pending
        await classify_pending()

        updated = opinion_tracking_repo.select_one(condition={"case_number": case_number})
        new_status = updated.status if updated else "missing"
        _reply(f"retry {case_number} -> {new_status}")
    except Exception as e:
        logger.exception("retry failed for %s", case_number)
        _reply(f"retry {case_number} error: {e}")

async def _run_upload():
    """Background task: re-run only the WordPress uploader.

    The uploader is idempotent by construction: it reads rows still sitting at
    status=pending-blog and only advances a row to blog-drafted after WordPress
    returns 201. So a run that died mid-flight (network/DNS) can simply be
    repeated without touching the DB and without re-spending LLM calls.
    """
    from scraper_job import cmd_upload
    try:
        before, _ = opinion_tracking_repo.select_many(condition={"status": "pending-blog"})  # type: ignore
        pending = len(before)
        if not pending:
            _reply("upload: nothing at pending-blog.")
            return
        cmd_upload()
        after, _ = opinion_tracking_repo.select_many(condition={"status": "pending-blog"})  # type: ignore
        remaining = len(after)
        _reply(f"upload: {pending - remaining} of {pending} posted, {remaining} still pending-blog.")
    except Exception as e:
        logger.exception("upload failed")
        _reply(f"upload error: {e}")

async def _run_instagram(dry_run: bool):
    """Background task: publish (or list) WordPress posts tagged for Instagram."""
    from instagram.publisher import publish_pending
    try:
        report = await publish_pending(dry_run=dry_run)
        _reply(("[dry run] " if dry_run else "") + report.summary())
    except Exception as e:
        logger.exception("instagram failed")
        _reply(f"instagram error: {e}")

async def _run_synopsis(kind: str, dry_run: bool):
    """Background task: draft the weekly or SCOTX synopsis from tagged posts."""
    from synopsis import run as run_synopsis
    try:
        report = await run_synopsis(kind, dry_run=dry_run)
        _reply(("[dry run] " if dry_run else "") + report.summary())
    except Exception as e:
        logger.exception("%s synopsis failed", kind)
        _reply(f"{kind} synopsis error: {e}")

async def _run_social(channel: str, dry_run: bool):
    """Background task: publish (or list) WordPress posts tagged for a channel."""
    from social.publisher import publish_pending as publish_social
    try:
        report = await publish_social(channel, dry_run=dry_run)
        _reply(("[dry run] " if dry_run else "") + report.summary())
    except Exception as e:
        logger.exception("%s failed", channel)
        _reply(f"{channel} error: {e}")

async def _run_promote_to_branding():
    """Background task: run the promote to branding migration."""
    from post_migrator import process_workflow
    logger.info("Running promote to branding migration")
    try:
        await process_workflow()
        _reply("Promote to branding migration completed.")
    except Exception as e:
        logger.exception("promote failed")
        _reply(f"promote error: {e}")

async def _run_all_tasks():
    """Background task: run all tasks in sequence."""
    from scraper_job import cmd_all
    try:
        await cmd_all()
    except Exception as e:
        logger.exception("All tasks failed")
        _reply(f"All tasks error: {e}")

async def _run_google_indexing():
    """Background task: run the Google indexing."""
    index_opinions_with_google()
    _reply("Google indexing completed.")

async def _approve_and_index():
    """Background task: approve all "needs_review" cases and re-index."""
    phase = "starting"
    try:
        phase = "retrieving cases needing review"
        records, _ = court_opinion_repo.select_many(
            condition={"needs_review": True, "has_substance": True}
        )
        phase = f"approving {len(records)} cases"
        for row in records:
            row.needs_review = False
            court_opinion_repo.update(row.id, row.model_dump(mode="json"))
        phase = "indexing"
        _reply(f"Approved {len(records)} cases. Indexing started.")
        await _run_google_indexing()
    except Exception as e:
        logger.exception("approve_and_index failed at phase: %s", phase)
        _reply(f"approve_and_index error at phase {phase}: {e}")

def _reply(text: str):
    """Telegram has no inline reply on the webhook — send as an outbound message."""
    telegram_notifier.reply(text)


async def _dispatch(body: str, background_tasks: BackgroundTasks):
    parts = body.split(maxsplit=1)
    if not parts:
        _reply(HELP_TEXT)
        return

    cmd = parts[0].lstrip("/").lower()  # allow either "status" or "/status"
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "id":
        _reply(f"ID: {settings.id}, Version: {settings.version}")
        return

    if cmd == "status":
        _reply(telegram_notifier.status_summary())
        return

    if cmd == "retry":
        if not arg:
            _reply("Usage: retry <case_number>")
            return
        _reply(f"Queued retry for {arg}. Will message when done.")
        background_tasks.add_task(_run_retry, arg)
        return
    
    if cmd == "upload":
        _reply("Queued WordPress upload. Will message when done.")
        background_tasks.add_task(_run_upload)
        return

    if cmd == "instagram":
        dry_run = arg.lower() in ("dry", "dry-run", "list")
        _reply(f"Queued Instagram {'dry run' if dry_run else 'publish'}. Will message when done.")
        background_tasks.add_task(_run_instagram, dry_run)
        return

    if cmd in ("weekly_synopsis", "weekly-synopsis", "scotx_synopsis", "scotx-synopsis"):
        kind = "weekly" if cmd.startswith("weekly") else "scotx"
        dry_run = arg.lower() in ("dry", "dry-run", "list")
        _reply(f"Queued {kind} synopsis {'dry run' if dry_run else 'draft'}. Will message when done.")
        background_tasks.add_task(_run_synopsis, kind, dry_run)
        return

    if cmd in ("threads", "facebook"):
        dry_run = arg.lower() in ("dry", "dry-run", "list")
        _reply(f"Queued {cmd.title()} {'dry run' if dry_run else 'publish'}. Will message when done.")
        background_tasks.add_task(_run_social, cmd, dry_run)
        return

    if cmd == "promote":
        _reply("Queued promote to branding migration. Will message when done.")
        background_tasks.add_task(_run_promote_to_branding)
        return

    if cmd == "approve":
        _reply("Queued approve and index task. Will message when done.")
        background_tasks.add_task(_approve_and_index)
        return
    
    if cmd == "all":
        _reply("Queued all tasks. Will message when done.")
        background_tasks.add_task(_run_all_tasks)
        return

    if cmd in ("help", "start"):
        _reply(HELP_TEXT)
        return

    _reply(f"Unknown command '{cmd}'.\n{HELP_TEXT}")


@app.post("/webhooks/telegram/updates")
async def inbound_update(request: Request, background_tasks: BackgroundTasks):
    # 1. Secret-token check (Telegram puts it in this header on every call).
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not settings.telegram_webhook_secret or received != settings.telegram_webhook_secret:
        logger.warning("Telegram webhook secret invalid or missing")
        raise HTTPException(status_code=403, detail="Invalid secret")

    update = await request.json()
    logger.info("Inbound Telegram update: %s", update)

    message = update.get("message") or update.get("edited_message")
    if not message:
        # Not a text update (e.g., callback_query, channel_post) — ignore for v1.
        return {"status": "ignored"}

    chat_id = str((message.get("chat", {}) or {}).get("id", ""))  # type: ignore
    text = (message.get("text") or "").strip()

    # 2. Authorization: only the operator's chat can issue commands.
    if chat_id != str(settings.telegram_chat_id):
        logger.warning("Rejecting Telegram message from unauthorized chat %s", chat_id)
        return {"status": "ignored"}

    logger.info("Inbound Telegram from chat %s: %s", chat_id, text)

    # 3. Dispatch; reply is a separate outbound sendMessage call.
    background_tasks.add_task(_dispatch, text, background_tasks)
    return {"status": "accepted"}


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
