"""Alerts by Telegram and/or email. Secrets come from environment variables."""

from __future__ import annotations

import html
import logging
import os
import smtplib
from email.message import EmailMessage

import requests

log = logging.getLogger(__name__)


def _fmt_price(p):
    if p is None:
        return "no price"
    return "free/swap" if p == 0 else f"€{p:,.0f}"


def format_alert(c: dict) -> str:
    return (
        f"🚲 Possible match ({c['score']:.0%})\n"
        f"{c['title'] or '(no title)'}\n"
        f"{_fmt_price(c['price_eur'])} · {c['location'] or 'unknown area'} · {c['source']}\n"
        f"Photo {c['image_score']:.0%} · Text {c['text_score']:.0%}"
        + (" · SAME PHOTO AS YOURS" if c.get("duplicate_photo") else "")
        + (f"\nMatched: {', '.join(c['hits'][:8])}" if c.get("hits") else "")
        + f"\n{c['url']}"
    )


def send_telegram(text: str, photo_url: str | None = None) -> bool:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        log.warning("Telegram not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        return False
    base = f"https://api.telegram.org/bot{token}"
    try:
        if photo_url:
            r = requests.post(
                f"{base}/sendPhoto",
                data={"chat_id": chat, "photo": photo_url, "caption": text[:1024]},
                timeout=30,
            )
            if r.ok:
                return True
            log.info("sendPhoto failed (%s), falling back to text", r.status_code)
        r = requests.post(
            f"{base}/sendMessage",
            data={"chat_id": chat, "text": text, "disable_web_page_preview": "false"},
            timeout=30,
        )
        if not r.ok:
            log.error("Telegram error %s: %s", r.status_code, r.text[:200])
        return r.ok
    except requests.RequestException as e:
        log.error("Telegram send failed: %s", e)
        return False


def send_email(subject: str, text: str, photo_url: str | None = None) -> bool:
    env = os.environ
    need = ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "ALERT_EMAIL_TO"]
    if not all(env.get(k) for k in need):
        log.warning("Email not configured (%s)", ", ".join(need))
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = env.get("SMTP_FROM", env["SMTP_USER"])
    msg["To"] = env["ALERT_EMAIL_TO"]
    msg.set_content(text)
    body = "<pre style='font-family:sans-serif'>" + html.escape(text) + "</pre>"
    if photo_url:
        body += f"<p><img src='{html.escape(photo_url)}' style='max-width:480px'></p>"
    msg.add_alternative(f"<html><body>{body}</body></html>", subtype="html")
    try:
        with smtplib.SMTP(env["SMTP_HOST"], int(env.get("SMTP_PORT", "587")), timeout=30) as s:
            s.starttls()
            s.login(env["SMTP_USER"], env["SMTP_PASSWORD"])
            s.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError) as e:
        log.error("email send failed: %s", e)
        return False


def notify(cfg: dict, text: str, subject: str, photo_url: str | None = None) -> bool:
    n = cfg.get("notify", {})
    sent = False
    if n.get("telegram"):
        sent |= send_telegram(text, photo_url)
    if n.get("email"):
        sent |= send_email(subject, text, photo_url)
    return sent
