"""Resend HTTPS API email client."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import resend

from app.config import get_settings

logger = logging.getLogger(__name__)


class EmailClient:
    """Outbound email client backed by the Resend HTTPS API."""

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html: str,
        text: str | None = None,
    ) -> str | None:
        """Send email via Resend HTTPS API. Returns a message id-like string on success."""
        settings = get_settings()
        api_key = (settings.RESEND_API_KEY or os.getenv("RESEND_API_KEY", "")).strip()
        from_email = (settings.EMAIL_FROM or "onboarding@resend.dev").strip()

        if not api_key:
            exc = RuntimeError("RESEND_API_KEY is not configured")
            logger.error("Failed to send email to %s: %s", to, exc)
            raise exc

        resend.api_key = api_key
        params: dict[str, Any] = {
            "from": from_email,
            "to": [to],
            "subject": subject,
            "html": html,
        }
        if text:
            params["text"] = text

        try:
            response = await asyncio.to_thread(resend.Emails.send, params)
            message_id = None
            if isinstance(response, dict):
                message_id = str(response["id"]) if response.get("id") else None
            elif hasattr(response, "id") and response.id:
                message_id = str(response.id)
            logger.info("Email sent to %s subject=%s", to, subject)
            return message_id or f"resend-{to}"
        except Exception as exc:
            logger.error("Failed to send email to %s: %s", to, exc)
            raise


_email_client: EmailClient | None = None


def get_email_client() -> EmailClient:
    global _email_client
    if _email_client is None:
        _email_client = EmailClient()
    return _email_client
