"""Unsubscribe pages the dashboard shows on our behalf."""

import html
import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

from app.config import EXPIRY_OPT_OUTS_COLLECTION
from app.services import database

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/unsubscribe", tags=["unsubscribe"])

PAGE = """<html><head><title>Unsubscribe</title><style>
body {{ font-family: Arial, sans-serif; max-width: 30em; margin: 4em auto; color: #333; }}
button {{ font-size: 1em; padding: 0.6em 1.2em; }}
</style></head><body>{body}</body></html>"""


async def _email_for_batch(batch_id: str) -> tuple[str, str]:
    """Look up the recipient for a notification batch.

    Args:
        batch_id: Notification batch ID from the unsubscribe link.

    Returns:
        The recipient email address and STARS resource ID.

    Raises:
        HTTPException: If the batch, its email address or resource ID is missing.
    """
    batch = await database.get_notification_batch(batch_id) or {}
    email, resource_id = batch.get("userEmail"), batch.get("resourceId")
    if not email or not resource_id:
        raise HTTPException(status_code=404, detail="Unknown unsubscribe link")
    return email, resource_id


@router.get("/{batch_id}", response_class=HTMLResponse)
async def confirm_unsubscribe(batch_id: str) -> str:
    """Show a confirmation page so link scanners cannot unsubscribe by accident."""
    email, _ = await _email_for_batch(batch_id)
    return PAGE.format(
        body=(
            f"<h2>Unsubscribe {html.escape(email)}?</h2>"
            "<p>You will stop getting STARS expiry emails. "
            "Roster emails and sign-in codes still arrive.</p>"
            f'<form method="post" action="/unsubscribe/{html.escape(batch_id)}">'
            '<button type="submit">Unsubscribe</button></form>'
        )
    )


@router.post("/{batch_id}", response_class=HTMLResponse)
async def do_unsubscribe(batch_id: str) -> str:
    """Stop expiry emails for this person. Also the one-click target."""
    email, resource_id = await _email_for_batch(batch_id)

    try:
        # Our own list so sign-in codes still get through
        opt_outs = database.get_collection(EXPIRY_OPT_OUTS_COLLECTION)
        await opt_outs.document(resource_id).set({"email": email})
    except Exception as e:
        logger.error("Failed to save opt-out for %s: %s", resource_id, e)
        raise HTTPException(status_code=502, detail="Unsubscribe failed") from e

    logger.info("Unsubscribed %s via batch %s", email, batch_id)
    return PAGE.format(
        body=f"<h2>Unsubscribed</h2><p>{html.escape(email)} has been removed.</p>"
    )
