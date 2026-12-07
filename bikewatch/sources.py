"""Fetch and parse listing pages from DoneDeal and Adverts.ie.

Neither site has a public API, and both change their markup from time to
time, so the parsers avoid CSS class names. They find ads by the shape of
their URLs (".../<slug>/<numeric id>") and read the title, price, location
and photo from the HTML around each link. DoneDeal is a Next.js site, so we
also try its embedded __NEXT_DATA__ JSON first, which is more reliable when
present.
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36 bike-watch/1.0 (personal stolen-bike monitor)"
)

PRICE_RE = re.compile(r"€\s?([\d,]+(?:\.\d{1,2})?)")


@dataclass
class Listing:
    source: str
    id: str
    url: str
    title: str = ""
    price_eur: float | None = None
    location: str = ""
    description: str = ""
    image_urls: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"

    def text(self) -> str:
        return " ".join([self.title, self.description, self.location])


def parse_price(text: str | None) -> float | None:
    if not text:
        return None
    if re.search(r"\bfree\b", text, re.I):
        return 0.0
    m = PRICE_RE.search(text)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


class PoliteSession:
    """A requests session that waits between requests."""

    def __init__(self, delay: float):
        self.delay = delay
        self._last = 0.0
        self.s = requests.Session()
        self.s.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-IE,en;q=0.9",
            }
        )

    def _wait(self):
        gap = self.delay + random.uniform(0, self.delay * 0.5)
        elapsed = time.monotonic() - self._last
        if elapsed < gap:
            time.sleep(gap - elapsed)
        self._last = time.monotonic()

    def get(self, url: str, **kw) -> requests.Response:
        self._wait()
        kw.setdefault("timeout", 30)
        r = self.s.get(url, **kw)
        log.info("GET %s -> %s (%d bytes)", url, r.status_code, len(r.content))
        return r

    def get_bytes(self, url: str, max_bytes: int = 8_000_000) -> bytes | None:
        """Image downloads go to the sites' CDNs; a short pause is enough."""
        time.sleep(0.5)
        try:
            r = self.s.get(url, timeout=30)
            if r.ok and len(r.content) <= max_bytes:
                return r.content
        except requests.RequestException as e:
            log.warning("image fetch failed %s: %s", url, e)
        return None


# ---------------------------------------------------------------------------
# Generic link-shape parser (works for both sites)
# ---------------------------------------------------------------------------


def _img_src(img: Tag, base: str) -> str | None:
    for attr in ("data-src", "data-original", "data-lazy", "src"):
        v = img.get(attr)
        if v and not v.startswith("data:"):
            return urljoin(base, v)
    srcset = img.get("srcset") or img.get("data-srcset")
    if srcset:
        # take the largest candidate
        parts = [p.strip().split(" ")[0] for p in srcset.split(",") if p.strip()]
        if parts:
            return urljoin(base, parts[-1])
    return None


def _card_for(anchors: list[Tag], all_ids_re: re.Pattern, my_id: str) -> Tag | None:
    """Walk up from the first anchor to the biggest ancestor that still only
    contains links to this one ad. That ancestor is the listing card."""
    node = anchors[0]
    best = None
    for _ in range(8):
        parent = node.parent
        if parent is None or parent.name in ("body", "html", "[document]"):
            break
        ids = {
            m.group("id")
            for a in parent.find_all("a", href=True)
            if (m := all_ids_re.search(a["href"]))
        }
        if ids - {my_id}:
            break
        best = parent
        node = parent
    return best


def parse_cards(
    html: str, base: str, source: str, ad_href_re: re.Pattern, image_host: str
) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    by_id: dict[str, list[Tag]] = {}
    for a in soup.find_all("a", href=True):
        m = ad_href_re.search(a["href"])
        if m:
            by_id.setdefault(m.group("id"), []).append(a)

    out = []
    for ad_id, anchors in by_id.items():
        url = urljoin(base, anchors[0]["href"]).split("?")[0]
        card = _card_for(anchors, ad_href_re, ad_id) or anchors[0]

        texts = [a.get_text(" ", strip=True) for a in anchors]
        texts += [
            h.get_text(" ", strip=True) for h in card.find_all(["h2", "h3", "h4", "p"])
        ]
        texts = [t for t in texts if t]
        price = None
        title = ""
        for t in texts:
            if price is None and (PRICE_RE.fullmatch(t.strip()) or t.strip().upper() == "FREE"):
                price = parse_price(t)
        title_candidates = [
            t for t in texts if not PRICE_RE.fullmatch(t.strip()) and t.upper() not in ("FREE", "QUICK PEEK")
        ]
        if title_candidates:
            title = max(title_candidates, key=len)[:200]
        card_text = card.get_text(" | ", strip=True)
        if price is None:
            price = parse_price(card_text)

        images = []
        for img in card.find_all("img"):
            src = _img_src(img, base)
            if src and image_host in urlparse(src).netloc:
                images.append(src)

        out.append(
            Listing(
                source=source,
                id=ad_id,
                url=url,
                title=title,
                price_eur=price,
                location=_guess_location(card_text),
                description=card_text[:500],
                image_urls=images[:3],
            )
        )
    return out


COUNTIES = (
    "Antrim Armagh Carlow Cavan Clare Cork Derry Donegal Down Dublin Fermanagh Galway "
    "Kerry Kildare Kilkenny Laois Leitrim Limerick Longford Louth Mayo Meath Monaghan "
    "Offaly Roscommon Sligo Tipperary Tyrone Waterford Westmeath Wexford Wicklow"
).split()


def _guess_location(text: str) -> str:
    for c in COUNTIES:
        if re.search(rf"\b{c}\b", text):
            return c
    return ""


# ---------------------------------------------------------------------------
# DoneDeal
# ---------------------------------------------------------------------------

DD_AD_RE = re.compile(r"(?:donedeal\.ie)?/[a-z0-9-]+-for-sale/[^/?#]+/(?P<id>\d{6,})")


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def parse_donedeal(html: str, base: str = "https://www.donedeal.ie/") -> list[Listing]:
    listings: dict[str, Listing] = {}

    soup = BeautifulSoup(html, "html.parser")
    nd = soup.find("script", id="__NEXT_DATA__")
    if nd and nd.string:
        try:
            data = json.loads(nd.string)
        except json.JSONDecodeError:
            data = None
        for d in _walk(data):
            ad_id = d.get("id")
            url = d.get("friendlyUrl") or d.get("url") or d.get("seoUrl")
            title = d.get("header") or d.get("title")
            if not (ad_id and isinstance(url, str) and isinstance(title, str)):
                continue
            if not DD_AD_RE.search(url):
                continue
            blob = json.dumps(d)
            imgs = re.findall(r'https://media\.donedeal\.ie/[^"\\\s]+', blob)
            price_txt = d.get("price") or d.get("priceText") or d.get("priceEuro")
            price = (
                float(price_txt)
                if isinstance(price_txt, (int, float))
                else parse_price(f"€{price_txt}" if price_txt and "€" not in str(price_txt) else price_txt)
            )
            loc = d.get("county") or d.get("area") or ""
            if isinstance(loc, dict):
                loc = loc.get("displayName") or loc.get("name") or ""
            desc = d.get("description") or ""
            listings[str(ad_id)] = Listing(
                source="donedeal",
                id=str(ad_id),
                url=urljoin(base, url),
                title=title,
                price_eur=price,
                location=str(loc),
                description=desc if isinstance(desc, str) else "",
                image_urls=list(dict.fromkeys(imgs))[:3],
            )

    if not listings:
        for l in parse_cards(html, base, "donedeal", DD_AD_RE, "donedeal.ie"):
            listings[l.id] = l
    return list(listings.values())


# ---------------------------------------------------------------------------
# Adverts.ie
# ---------------------------------------------------------------------------

AD_AD_RE = re.compile(r"(?:adverts\.ie)?/(?!for-sale/)[a-z0-9-]+/[^/?#]+/(?P<id>\d{6,})/?(?:$|[?#])")


def parse_adverts(html: str, base: str = "https://www.adverts.ie/") -> list[Listing]:
    return parse_cards(html, base, "adverts", AD_AD_RE, "adverts.ie")


# ---------------------------------------------------------------------------
# Ad detail pages (both sites): description and all photos
# ---------------------------------------------------------------------------


def parse_detail(html: str, listing: Listing) -> Listing:
    soup = BeautifulSoup(html, "html.parser")
    host = "donedeal.ie" if listing.source == "donedeal" else "adverts.ie"

    def meta(prop):
        t = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        return t.get("content") if t else None

    desc_parts = [meta("og:description") or ""]
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except json.JSONDecodeError:
            continue
        for d in _walk(data):
            if isinstance(d.get("description"), str):
                desc_parts.append(d["description"])
            if isinstance(d.get("image"), str):
                listing.image_urls.append(d["image"])
            elif isinstance(d.get("image"), list):
                listing.image_urls += [i for i in d["image"] if isinstance(i, str)]

    # Plain-text body as a fallback (keeps component names like "Fox 36")
    body = soup.get_text(" ", strip=True)
    description = " ".join(p for p in desc_parts if p)
    if len(description) < 80:
        description = (description + " " + body[:3000]).strip()
    listing.description = description[:4000]

    og_img = meta("og:image")
    imgs = ([og_img] if og_img else []) + listing.image_urls
    for img in soup.find_all("img"):
        src = _img_src(img, listing.url)
        if src and host in urlparse(src).netloc:
            imgs.append(src)
    # drop badges/icons
    imgs = [u for u in imgs if not re.search(r"\.(svg|gif)(\?|$)|/badges?/|/icons?/|logo", u, re.I)]
    listing.image_urls = list(dict.fromkeys(imgs))[:8]
    return listing


# ---------------------------------------------------------------------------

PARSERS = {"donedeal": parse_donedeal, "adverts": parse_adverts}


def fetch_source(
    session: PoliteSession, source: str, url: str, debug_dir: Path | None = None
) -> list[Listing]:
    try:
        r = session.get(url)
    except requests.RequestException as e:
        log.error("%s fetch failed: %s", source, e)
        return []
    if r.status_code != 200:
        log.error("%s returned HTTP %s for %s (%s)", source, r.status_code, url, describe_block(r))
        _dump(debug_dir, source, url, r.text)
        return []
    listings = PARSERS[source](r.text)
    if not listings:
        log.warning("%s: parsed 0 listings from %s (blocked or markup changed?)", source, url)
        _dump(debug_dir, source, url, r.text)
    return listings


def describe_block(r: requests.Response) -> str:
    """Say what kind of page a refusal is, so a block can be told apart from an outage."""
    t = r.text[:200_000].lower()
    title = re.search(r"<title[^>]*>(.*?)</title>", t, re.S)
    marks = [
        name
        for name, pat in [
            ("cloudflare", r"cloudflare|cf-ray|cf-chl|challenge-platform|just a moment"),
            ("datadome", r"datadome"),
            ("perimeterx", r"perimeterx|px-captcha|_pxhd"),
            ("akamai", r"akamai|ak_bmsc"),
            ("imperva", r"incapsula|imperva"),
            ("captcha", r"captcha"),
        ]
        if re.search(pat, t)
    ]
    hdrs = {k.lower(): v for k, v in r.headers.items()}
    server = hdrs.get("server", "")
    return f"server={server!r} title={title.group(1).strip()[:80] if title else None!r} markers={marks}"


def _dump(debug_dir: Path | None, source: str, url: str, text: str):
    if not debug_dir:
        return
    debug_dir.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^a-z0-9]+", "_", url.lower())[-80:]
    (debug_dir / f"{source}_{name}.html").write_text(text, encoding="utf-8")
