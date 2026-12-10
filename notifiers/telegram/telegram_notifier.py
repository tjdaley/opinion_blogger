"""
telegram_notifier.py - Outbound messaging via the Telegram Bot API.

Plug-compatible with twilio_notifier and clicksend_notifier: exposes
`send(message) -> bool` and `status_summary() -> str`. Uses the raw HTTP
Bot API (no extra dependency beyond requests).

Failures never raise — they log and return False.
"""
import html

import requests

import post_migrator
from util.loggerfactory import LoggerFactory
from util.settings import settings

logger = LoggerFactory.create_logger(__name__)

API_BASE = "https://api.telegram.org"

# Telegram messages max out at 4096 chars — cap under that to be safe.
MAX_LEN = 4000

SIREN = "\U0001F6A8" * 3


def _post(payload: dict) -> bool:
    """POST a sendMessage payload to the operator's chat. Never raises."""
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        logger.warning("Telegram bot token / chat id not configured; skipping: %s",
                       payload.get("text"))
        return False
    url = f"{API_BASE}/bot{settings.telegram_bot_token}/sendMessage"
    try:
        resp = requests.post(url, json={"chat_id": settings.telegram_chat_id, **payload}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            logger.error("Telegram send returned not-ok: %s", data)
            return False
        logger.info("Sent Telegram message (message_id=%s)", data.get("result", {}).get("message_id"))
        return True
    except Exception as e:
        logger.error("Failed to send Telegram message: %s", e)
        return False


def send(message: str) -> bool:
    """Send a plain Telegram message to the operator's chat. Never raises."""
    return _post({
        "text": message[:MAX_LEN],
        "disable_web_page_preview": True,
    })


def alert(headline: str, detail: str = "") -> bool:
    """Send a high-visibility operator alert as its own message.

    Telegram has no colored text. The Bot API's styling is limited to bold,
    italic, underline, strikethrough, spoiler, code, pre, blockquote and links,
    so a red message simply is not available. Attention comes instead from the
    siren emoji, which renders red in every client, and a bold headline.

    The detail rides in a `diff` code block: clients that syntax-highlight code
    render its leading "-" lines in red, and clients that do not still show a
    legible monospace block. Lines are prefixed by the caller.
    """
    head = f"{SIREN} <b>{html.escape(headline)}</b> {SIREN}"
    if not detail:
        return _post({"text": head[:MAX_LEN], "parse_mode": "HTML",
                      "disable_web_page_preview": True})
    block = f'<pre><code class="language-diff">{html.escape(detail.strip())}</code></pre>'
    text = f"""{head}

{block}"""
    return _post({
        "text": text[:MAX_LEN],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })


def reply(text: str) -> bool:
    """Send an operator-facing message tagged with this instance's id.

    Lives here rather than in the webhook module so batch entry points
    (scraper_job) can reach it without importing the FastAPI app.
    """
    return send(f"{settings.id}: {text}")


def status_summary() -> str:
    """Return a short string with current opinion_tracking counts by status."""
    from db.connection import opinion_tracking_repo
    statuses = [
        "pending-analysis",
        "pending-family-review",
        "pending-blog",
        "rejected",
    ]
    parts: list[str] = []
    for s in statuses:
        try:
            _, count = opinion_tracking_repo.select_many(condition={"status": s})  # type: ignore
            parts.append(f"{s}={count or 0}")
        except Exception as e:
            logger.error("status_summary: failed counting %s: %s", s, e)
            parts.append(f"{s}={str(e)}")

    draft_count = post_migrator.count_posts_by_status("draft")
    parts.append(f"blog draft={draft_count or 0}")

    # A stalled promote step is otherwise invisible: the pipeline still ends
    # "done" while posts pile up here.
    try:
        promo = post_migrator.promotion_counts()
        parts.append(f"awaiting promotion={promo['ready']}")
        if promo["failed"]:
            parts.append(f"promote-failed={promo['failed']}")
        if promo["review"]:
            parts.append(f"promote-held-for-review={promo['review']}")
    except Exception as e:
        logger.error("status_summary: failed counting posts awaiting promotion: %s", e)
        parts.append(f"awaiting promotion={e}")

    return " ".join(parts)
