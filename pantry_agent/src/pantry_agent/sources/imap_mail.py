"""Find retailer order emails over IMAP.

IMAP with a Gmail app password works for any number of accounts and needs no
Google Cloud project. Gmail's X-GM-RAW lets us reuse Gmail search syntax.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from email.utils import parsedate_to_datetime

from ..config import EmailAccount

log = logging.getLogger(__name__)

# Which emails carry purchased items. The last email for an order wins
# (see Database.save_receipt), so final receipts should sort after confirmations.
STORE_QUERIES: dict[str, str] = {
    "walmart": 'from:help@walmart.com subject:("delivery order" OR "pickup order" OR "Delivered:" OR "Picked up")',
    "costco": '(from:orders.costco.com subject:(completed OR "order confirmation")) '
              'OR (from:instacart.com subject:costco)',
    # "ALDI order receipt" is the post-shop receipt (refunds and replacements
    # applied); the earlier "Order Confirmation" is skipped on purpose.
    "aldi": 'from:orders@shop.aldi.us subject:receipt',
}


@dataclass
class OrderEmail:
    account: str
    store: str
    message_id: str
    subject: str
    sender: str
    date: str
    html: str | None
    text: str | None


def _bodies(msg: email.message.EmailMessage) -> tuple[str | None, str | None]:
    html = msg.get_body(preferencelist=("html",))
    plain = msg.get_body(preferencelist=("plain",))
    return (html.get_content() if html else None, plain.get_content() if plain else None)


class EmailConfigError(ValueError):
    pass


def imap_host_for(account: EmailAccount) -> str:
    """The IMAP server to use, with the common config mistakes caught early."""
    host = (account.imap_host or "").strip().removeprefix("imaps://").removeprefix("imap://").strip("/")
    if not host:
        return "imap.gmail.com"
    if "@" in host:
        raise EmailConfigError(f"imap_host for account {account.name!r} looks like an email address "
                               f"({host!r}); it should be a server name such as imap.gmail.com")
    return host.split(":")[0]


def fetch_order_emails(account: EmailAccount, since: date) -> list[OrderEmail]:
    found: list[OrderEmail] = []
    host = imap_host_for(account)
    try:
        imap_conn = imaplib.IMAP4_SSL(host, timeout=30)
    except OSError as e:
        raise EmailConfigError(f"cannot reach IMAP server {host!r} for account {account.name!r}: {e}. "
                               "Check imap_host in the add-on options (Gmail: imap.gmail.com)") from None
    with imap_conn as imap:
        imap.login(account.username, account.password)
        imap.select('"[Gmail]/All Mail"' if "gmail" in host else "INBOX", readonly=True)
        for store in account.stores:
            query = f"{STORE_QUERIES[store]} after:{(since - timedelta(days=1)).strftime('%Y/%m/%d')}"
            typ, data = imap.uid("SEARCH", "X-GM-RAW", f'"{query.replace(chr(34), chr(92) + chr(34))}"')
            if typ != "OK":
                log.warning("IMAP search failed for %s/%s: %s", account.name, store, data)
                continue
            for uid in data[0].split():
                typ, parts = imap.uid("FETCH", uid, "(RFC822)")
                if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                    continue
                msg = email.message_from_bytes(parts[0][1], policy=email.policy.default)
                html, text = _bodies(msg)
                found.append(OrderEmail(
                    account=account.name, store=store,
                    message_id=str(msg.get("Message-ID") or f"{account.name}:{uid.decode()}"),
                    subject=str(msg.get("Subject", "")), sender=str(msg.get("From", "")),
                    date=parsedate_to_datetime(msg["Date"]).isoformat() if msg.get("Date") else "",
                    html=html, text=text,
                ))
    found.sort(key=lambda m: m.date)  # oldest first, so final receipts overwrite confirmations
    return found
