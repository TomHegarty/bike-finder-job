"""Read listings from the sites' own saved-search alert emails.

DoneDeal and Adverts.ie put a Cloudflare captcha in front of requests from
cloud servers such as GitHub Actions, so instead of fetching their pages we
let them email us: save searches on each site with email alerts turned on,
sent to a Gmail account, and this module reads those emails over IMAP.

Needs env vars IMAP_USER and IMAP_PASSWORD (a Gmail *app password*, not
your normal password). IMAP_HOST defaults to imap.gmail.com.
"""

from __future__ import annotations

import email
import imaplib
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from email.message import Message
from urllib.parse import parse_qs, unquote, urlparse

import requests

from . import sources

log = logging.getLogger(__name__)

SITE_FOR_SENDER = {"donedeal": "donedeal", "adverts": "adverts"}


def _html_part(msg: Message) -> str | None:
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True) or b""
            return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return None


def _site(msg: Message) -> str | None:
    sender = (msg.get("From") or "").lower()
    for needle, site in SITE_FOR_SENDER.items():
        if needle in sender:
            return site
    return None


AD_URL_RE = re.compile(r"https?://(?:www\.)?(?:donedeal|adverts)\.ie/[^\s\"'<>]+/\d{6,}")


def resolve_tracking_links(html: str, session: requests.Session | None = None) -> str:
    """Alert emails often wrap ad links in click-tracking redirects. Swap each
    one for the real ad URL: first from the query string if it's in there,
    otherwise by asking the tracker where it redirects (without loading the
    ad page itself, which would hit the captcha)."""
    session = session or requests.Session()
    cache: dict[str, str | None] = {}

    def real(href: str) -> str | None:
        if href in cache:
            return cache[href]
        found = None
        decoded = unquote(unquote(href))
        if m := AD_URL_RE.search(decoded):
            found = m.group(0)
        else:
            for vals in parse_qs(urlparse(href).query).values():
                for v in vals:
                    if m := AD_URL_RE.search(unquote(v)):
                        found = m.group(0)
        if not found and urlparse(href).scheme in ("http", "https"):
            url = href
            try:
                for _ in range(5):
                    r = session.head(url, allow_redirects=False, timeout=15)
                    loc = r.headers.get("Location")
                    if not loc:
                        break
                    if m := AD_URL_RE.search(loc):
                        found = m.group(0)
                        break
                    url = loc
            except requests.RequestException:
                pass
        cache[href] = found
        return found

    def swap(m: re.Match) -> str:
        href = m.group(2)
        host = urlparse(href).netloc
        if AD_URL_RE.match(href) or not href.startswith("http"):
            return m.group(0)
        # only chase links that look like they could lead to an ad
        if not re.search(r"donedeal|adverts|click|track|link|url|redirect|email", host + href, re.I):
            return m.group(0)
        r = real(href)
        return f"{m.group(1)}{r}{m.group(3)}" if r else m.group(0)

    return re.sub(r'(href=["\'])([^"\']+)(["\'])', swap, html)


def fetch_email_listings(state: dict, days: int = 3) -> list[sources.Listing]:
    user, pw = os.environ.get("IMAP_USER"), os.environ.get("IMAP_PASSWORD")
    if not (user and pw):
        log.warning("email source enabled but IMAP_USER / IMAP_PASSWORD not set")
        return []
    host = os.environ.get("IMAP_HOST", "imap.gmail.com")
    done: dict = state.setdefault("emails_seen", {})
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
    out: list[sources.Listing] = []
    http = requests.Session()
    http.headers["User-Agent"] = sources.USER_AGENT

    with imaplib.IMAP4_SSL(host) as imap:
        imap.login(user, pw)
        imap.select("INBOX", readonly=True)
        ids: set[bytes] = set()
        for sender in SITE_FOR_SENDER:
            typ, data = imap.search(None, "SINCE", since, "FROM", sender)
            if typ == "OK" and data and data[0]:
                ids.update(data[0].split())
        log.info("email: %d alert emails in the last %d days", len(ids), days)
        for num in sorted(ids):
            typ, data = imap.fetch(num, "(RFC822)")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                continue
            msg = email.message_from_bytes(data[0][1])
            mid = msg.get("Message-ID") or f"{msg.get('Date')}|{msg.get('Subject')}"
            if mid in done:
                continue
            site, html = _site(msg), _html_part(msg)
            if site and html:
                html = resolve_tracking_links(html, http)
                ls = sources.PARSERS[site](html)
                log.info("email %r from %s: %d listings", (msg.get("Subject") or "")[:60], site, len(ls))
                if not ls:
                    log.warning("email from %s had no recognisable ad links", site)
                out += ls
            done[mid] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # forget processed emails after 30 days
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    state["emails_seen"] = {k: v for k, v in done.items() if v >= cutoff}
    return out
