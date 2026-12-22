"""Deliver a digest.Message over email (SMTP or Power Automate webhook), Teams (Workflows webhook), macOS."""
from __future__ import annotations

import html
import json
import logging
import os
import smtplib
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage

import certifi

from .digest import Message

log = logging.getLogger("workdiary.notify")
MAX_LINES = 30  # per section, keeps Teams cards and emails readable


def _ssl_ctx() -> ssl.SSLContext:
    # python.org builds on macOS ship without system CA certs; certifi avoids CERTIFICATE_VERIFY_FAILED.
    return ssl.create_default_context(cafile=certifi.where())


def _lines(sec) -> list[str]:
    extra = len(sec.lines) - MAX_LINES
    return sec.lines[:MAX_LINES] + ([f"… and {extra} more"] if extra > 0 else [])


# --------------------------------------------------------------------------- renderers

def to_text(msg: Message) -> str:
    out = [msg.title, msg.summary, ""]
    for s in msg.sections:
        out.append(s.title)
        out += [f"  • {ln}" for ln in _lines(s)] or [f"  {s.empty}"]
        out.append("")
    out.append(f"Open: {msg.link}")
    return "\n".join(out)


def to_html(msg: Message) -> str:
    e = html.escape
    parts = [
        '<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;max-width:640px;color:#1f2328">',
        f'<h2 style="margin:0 0 4px">{e(msg.title)}</h2>',
        f'<p style="margin:0 0 16px;color:#59636e">{e(msg.summary)}</p>',
    ]
    for s in msg.sections:
        parts.append(f'<h3 style="margin:16px 0 6px;font-size:15px">{e(s.title)}</h3>')
        if s.lines:
            parts.append('<ul style="margin:0;padding-left:20px">')
            parts += [
                '<li style="margin:2px 0">' + e(ln).replace(
                    "\n    ", '<br><span style="color:#59636e;font-size:13px">') + ("</span>" if "\n    " in ln else "")
                + "</li>"
                for ln in _lines(s)
            ]
            parts.append("</ul>")
        else:
            parts.append(f'<p style="margin:0;color:#59636e">{e(s.empty)}</p>')
    parts.append(f'<p style="margin-top:20px"><a href="{e(msg.link)}">Open Work Diary</a></p></div>')
    return "".join(parts)


def to_teams_payload(msg: Message) -> dict:
    """Adaptive Card wrapped the way Teams 'Workflows' webhooks expect."""
    body: list[dict] = [
        {"type": "TextBlock", "text": msg.title, "weight": "Bolder", "size": "Medium", "wrap": True},
        {"type": "TextBlock", "text": msg.summary, "isSubtle": True, "wrap": True, "spacing": "None"},
    ]
    for s in msg.sections:
        body.append({"type": "TextBlock", "text": s.title, "weight": "Bolder", "wrap": True,
                     "separator": True, "spacing": "Medium"})
        items = _lines(s) or [s.empty]
        body += [{"type": "TextBlock", "text": (f"• {ln}" if s.lines else ln).replace("\n    ", "\n\n   "),
                  "wrap": True,
                  "spacing": "Small", "isSubtle": not s.lines} for ln in items]
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
        "actions": [{"type": "Action.OpenUrl", "title": "Open Work Diary", "url": msg.link}],
    }
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}


# --------------------------------------------------------------------------- channels

def _post_json(url: str, payload: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=_ssl_ctx()) as r:
            if r.status >= 300:
                raise RuntimeError(f"HTTP {r.status}")
    except urllib.error.HTTPError as ex:
        raise RuntimeError(f"HTTP {ex.code}: {ex.read()[:300].decode(errors='replace')}") from ex


def email_recipients(settings: dict) -> list[str]:
    """This person's address(es): their own 'email_to' setting, else the email they sign in with."""
    raw = settings.get("email_to") or settings.get("_account_email") or ""
    return [a.strip() for a in raw.replace(";", ",").split(",") if a.strip()]


def smtp_configured() -> bool:
    if os.getenv("EMAIL_TRANSPORT", "smtp").lower() == "webhook":
        return bool(os.getenv("EMAIL_WEBHOOK_URL"))
    return bool(os.getenv("SMTP_HOST", "smtp.office365.com") and os.getenv("SMTP_USER"))


def send_email(msg: Message, settings: dict) -> None:
    to = email_recipients(settings)
    if not to:
        raise RuntimeError("No email address to send to (Settings › Email to)")
    subject = f"[Work Diary] {msg.title}"

    if os.getenv("EMAIL_TRANSPORT", "smtp").lower() == "webhook":
        url = os.getenv("EMAIL_WEBHOOK_URL", "")
        if not url:
            raise RuntimeError("EMAIL_WEBHOOK_URL is not set in .env")
        _post_json(url, {"to": ";".join(to), "subject": subject, "html": to_html(msg), "text": to_text(msg)})
        return

    host = os.getenv("SMTP_HOST", "smtp.office365.com")
    port = int(os.getenv("SMTP_PORT", "587"))
    user, password = os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASSWORD", "")
    em = EmailMessage()
    em["Subject"], em["From"], em["To"] = subject, os.getenv("EMAIL_FROM") or user, ", ".join(to)
    em.set_content(to_text(msg))
    em.add_alternative(to_html(msg), subtype="html")
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=_ssl_ctx(), timeout=30) as s:
            if user:
                s.login(user, password)
            s.send_message(em)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.ehlo()
            s.starttls(context=_ssl_ctx())
            s.ehlo()
            if user:
                s.login(user, password)
            s.send_message(em)


def send_teams(msg: Message, settings: dict) -> None:
    url = (settings.get("teams_webhook") or "").strip()
    if not url:
        raise RuntimeError("No Teams webhook set (Settings › Teams)")
    if not url.startswith("https://"):
        raise RuntimeError("The Teams webhook must be an https:// link")
    _post_json(url, to_teams_payload(msg))


def send_macos(msg: Message, settings: dict) -> None:
    if settings.get("_role") != "admin":
        raise RuntimeError("Desktop pop-ups are only for the admin (they appear on the machine running the app)")
    if sys.platform != "darwin":
        raise RuntimeError("macOS notifications only work on a Mac")
    # Text goes in as argv, so quotes in task titles can't break the AppleScript.
    subprocess.run(
        ["osascript", "-e", "on run argv",
         "-e", 'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"',
         "-e", "end run", msg.title, msg.summary or " "],
        check=True, capture_output=True, timeout=15,
    )


def send_browser(msg: Message, settings: dict) -> None:
    from urllib.parse import urlsplit
    from . import push
    if not settings.get("_uid"):
        raise RuntimeError("No user for browser notifications")
    parts = urlsplit(msg.link or "/")
    push.send_to_user(int(settings["_uid"]), msg.title, msg.summary or "",
                      url=(parts.path or "/") + (f"?{parts.query}" if parts.query else ""), tag=msg.kind)


CHANNELS = {"email": send_email, "teams": send_teams, "macos": send_macos, "browser": send_browser}


def enabled_channels(settings: dict) -> list[str]:
    return [ch for ch in CHANNELS if settings.get(f"notify_{ch}") == "1"]


def channel_status(settings: dict) -> dict[str, str]:
    """What each channel will do for this person (for the Settings page). Never returns secrets."""
    to = email_recipients(settings)
    transport = os.getenv("EMAIL_TRANSPORT", "smtp").lower()
    if not smtp_configured():
        email = "not available: the mail server isn't set up on this server (.env)"
    else:
        via = "mail webhook" if transport == "webhook" else f"SMTP {os.getenv('SMTP_HOST', 'smtp.office365.com')}"
        email = f"to {', '.join(to)} via {via}" if to else "no address"
    hook = (settings.get("teams_webhook") or "").strip()
    return {
        "email": email,
        "teams": "webhook link saved" if hook else "add your Teams webhook link below",
        "macos": "available" if sys.platform == "darwin" else "not a Mac",
        "browser": _browser_status(settings),
    }


def _browser_status(settings: dict) -> str:
    if not settings.get("_uid"):
        return ""
    from .db import get_db
    with get_db(int(settings["_uid"])) as c:
        n = c.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ?", (int(settings["_uid"]),)).fetchone()[0]
    return f"on in {n} browser{'s' if n != 1 else ''}" if n else "not turned on in any browser yet"


def send(msg: Message, settings: dict | None = None, channels: list[str] | None = None) -> dict[str, str | None]:
    """Send on each channel independently. Returns {channel: None if ok else error text}."""
    chans = channels if channels is not None else enabled_channels(settings or {})
    results: dict[str, str | None] = {}
    for ch in chans:
        try:
            CHANNELS[ch](msg, settings or {})
            results[ch] = None
            log.info("sent %s via %s", msg.kind, ch)
        except Exception as ex:  # one broken channel must not block the others
            log.warning("failed %s via %s: %s", msg.kind, ch, ex)
            results[ch] = f"{type(ex).__name__}: {ex}"
    return results
