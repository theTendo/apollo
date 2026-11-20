"""Prepare and deliver English concert digests and quiet-period messages."""

import hashlib
import smtplib
import ssl
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from email.utils import formatdate

from .config import ConfigError, environment, setting_int, setting_text
from .state import get_setting, pending_concerts


@dataclass(frozen=True)
class Notification:
    subject: str
    body: str
    ids: tuple[int, ...]


def prepare_notification(db, today: date, heartbeat_days: int) -> Notification | None:
    concerts = pending_concerts(db, today)
    if concerts:
        return concert_digest(concerts)
    scan = get_setting(db, "latest_scan")
    if not scan or scan["day"] != today.isoformat() or not scan["successful_sources"]:
        return None
    dates = [
        get_setting(db, key) for key in ("first_scan", "last_match", "last_heartbeat")
    ]
    anchor = max(day for day in dates if day)
    quiet_days = (today - date.fromisoformat(anchor)).days
    if quiet_days <= heartbeat_days:
        return None
    text = [
        "Concert Radar is active.",
        "",
        f"No new matching concerts were detected in the last {quiet_days} days.",
        f"Today's scan checked {scan['tracked_artists']} verified artists and "
        f"succeeded on {scan['successful_sources']} concert sources.",
    ]
    if scan["failed_sources"] or scan["origin_errors"]:
        text.append(
            f"Today's scan had {scan['failed_sources']} source failures and "
            f"{scan['origin_errors']} artist lookup failures."
        )
    return Notification("Concert Radar is active", "\n".join(text) + "\n", ())


def concert_digest(concerts: list[dict]) -> Notification:
    count = len(concerts)
    subject = f"Concert Radar: {count} new concert" + ("s" if count != 1 else "")
    lines = ["New matching concert announcements", ""]
    for concert in concerts:
        when = concert["date"]
        if concert["ends_on"] and concert["ends_on"] != when:
            when += f" to {concert['ends_on']}"
        where = ", ".join(dict.fromkeys(
            part for part in (concert["venue"], concert["city"], "Spain") if part
        ))
        lines.extend([
            f"{concert['artist']} ({concert['country']})",
            f"{when} | {where}",
            concert["title"],
        ])
        for url, source in concert["links"].items():
            lines.append(f"{source}: {url}")
        lines.append("")
    return Notification(subject, "\n".join(lines), tuple(concert["id"] for concert in concerts))


def send_notification(notification: Notification, smtp: dict, today: date):
    host = setting_text(smtp, "host")
    security = setting_text(smtp, "security", "starttls").lower()
    if security not in {"starttls", "ssl"}:
        raise ConfigError("smtp.security must be starttls or ssl.")
    port = setting_int(smtp, "port", 465 if security == "ssl" else 587, 1, 65535)
    sender = environment(smtp, "from_env", "SMTP_FROM")
    recipient = environment(smtp, "to_env", "SMTP_TO")
    username = environment(smtp, "username_env", "SMTP_USERNAME", required=False)
    password = environment(smtp, "password_env", "SMTP_PASSWORD", required=False)
    if bool(username) != bool(password):
        raise ConfigError("SMTP credentials require both a username and a password.")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = notification.subject
    message["Date"] = formatdate(usegmt=True)
    if len(message["From"].addresses) != 1 or len(message["To"].addresses) != 1:
        raise ConfigError("Set a single SMTP sender and a single recipient address.")
    identity = notification.ids or (today.isoformat(),)
    digest = hashlib.sha256(repr((sender, recipient, identity)).encode()).hexdigest()
    message["Message-ID"] = f"<{digest}@concert-radar.local>"
    message.set_content(notification.body)
    context = ssl.create_default_context()
    if security == "ssl":
        connection = smtplib.SMTP_SSL(host, port, timeout=25, context=context)
    else:
        connection = smtplib.SMTP(host, port, timeout=25)
    # Record delivery after DATA is accepted, even if the connection closes before QUIT.
    try:
        if security == "starttls":
            connection.starttls(context=context)
        if username:
            connection.login(username, password)
        connection.send_message(message)
    finally:
        connection.close()
