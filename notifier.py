"""
notifier.py - Vendor dispatcher for outbound SMS.

Re-exports `send`, `alert` and `status_summary` from the vendor module selected
via `settings.notification_vendor` ('twilio' or 'clicksend'). Pipeline code
imports from here only and never sees the gateway-specific modules directly.
"""
from util.settings import settings

if settings.notification_vendor == "clicksend":
    from notifiers.clicksend.clicksend_notifier import send, status_summary, reply

    def alert(headline: str, detail: str = "") -> bool:
        """SMS carries no formatting, so flatten the alert into one plain message."""
        body = f"{headline}: {detail.strip()}" if detail else headline
        return send(" ".join(body.split()))
elif settings.notification_vendor == "telegram":
    from notifiers.telegram.telegram_notifier import send, status_summary, reply, alert
else:
    raise ValueError(f"Unsupported notification vendor: {settings.notification_vendor}")

__all__ = ["send", "status_summary", "reply", "alert"]
