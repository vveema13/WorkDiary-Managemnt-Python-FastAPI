"""Browser notifications (Web Push).

A browser that says "yes" to notifications gives us a subscription (an endpoint URL at its push service plus two
keys). To notify, we encrypt a small JSON payload for that browser and POST it to the endpoint, signed with this
server's VAPID key. The browser's service worker (/sw.js) shows it, even when no Work Diary tab is open.
Payloads are end-to-end encrypted: the push service (Google, Apple, Mozilla, Microsoft) can't read them.
"""
from __future__ import annotations

import base64
import json
import logging
import os

from . import config
from .db import uid

log = logging.getLogger("workdiary.push")


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _vapid():
    """This server's signing key; generated once and kept in the data folder (mode 600)."""
    from py_vapid import Vapid
    path = config.VAPID_KEY_PATH
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        v = Vapid()
        v.generate_keys()
        v.save_key(str(path))
        os.chmod(path, 0o600)
    return Vapid.from_file(str(path))


def public_key() -> str:
    """The applicationServerKey browsers need to subscribe (base64url, uncompressed P-256 point)."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return _b64url(_vapid().public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def subscribe(c, sub: dict, device: str = "") -> None:
    """Save (or move to this user) a browser subscription from PushManager.subscribe()."""
    endpoint = str(sub.get("endpoint") or "")
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("This browser sent an incomplete subscription")
    c.execute("INSERT INTO push_subscriptions(user_id, endpoint, p256dh, auth, device, created_at) "
              "VALUES (?,?,?,?,?,datetime('now','localtime')) "
              "ON CONFLICT(endpoint) DO UPDATE SET user_id = excluded.user_id, p256dh = excluded.p256dh, "
              "auth = excluded.auth, device = excluded.device, last_error = NULL",
              (uid(c), endpoint, keys["p256dh"], keys["auth"], device[:120]))


def unsubscribe(c, endpoint: str) -> None:
    c.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND user_id = ?", (endpoint, uid(c)))


def devices(c) -> list[dict]:
    return [dict(r) for r in c.execute("SELECT id, device, created_at, last_ok_at, last_error FROM push_subscriptions "
                                       "WHERE user_id = ? ORDER BY id", (uid(c),))]


def remove_device(c, sub_id: int) -> None:
    c.execute("DELETE FROM push_subscriptions WHERE id = ? AND user_id = ?", (sub_id, uid(c)))


def send_to_user(user_id: int, title: str, body: str, url: str = "/", tag: str = "") -> int:
    """Push to every browser of this user. Returns how many accepted it. Raises if none did."""
    from pywebpush import WebPushException, webpush
    from .db import get_db
    with get_db(user_id) as c:
        subs = [dict(r) for r in c.execute("SELECT * FROM push_subscriptions WHERE user_id = ?", (user_id,))]
    if not subs:
        raise RuntimeError("No browser is set up for notifications (Settings › Browser › Turn on)")
    payload = json.dumps({"title": title[:120], "body": body[:300], "url": url, "tag": tag})
    vapid = _vapid()
    ok, errors = 0, []
    for s in subs:
        try:
            webpush({"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}}, payload,
                    vapid_private_key=vapid, vapid_claims={"sub": config.WEBPUSH_CONTACT}, ttl=12 * 3600, timeout=20)
            ok += 1
            with get_db(user_id) as c:
                c.execute("UPDATE push_subscriptions SET last_ok_at = datetime('now','localtime'), last_error = NULL "
                          "WHERE id = ?", (s["id"],))
        except WebPushException as ex:
            status = getattr(ex.response, "status_code", None)
            with get_db(user_id) as c:
                if status in (404, 410):     # the browser unsubscribed or the subscription expired
                    c.execute("DELETE FROM push_subscriptions WHERE id = ?", (s["id"],))
                else:
                    c.execute("UPDATE push_subscriptions SET last_error = ? WHERE id = ?", (str(ex)[:300], s["id"]))
            errors.append(f"{s['device'] or 'browser'}: {status or ex}")
        except Exception as ex:  # network etc.
            errors.append(f"{s['device'] or 'browser'}: {ex}")
    if not ok:
        raise RuntimeError("; ".join(errors) or "not delivered")
    return ok
