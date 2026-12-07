"""One monitoring pass: fetch new listings, score them, alert on likely matches.

    python -m bikewatch.run               # normal run
    python -m bikewatch.run --dry-run     # score and print, send nothing, save nothing
    python -m bikewatch.run --no-images   # text matching only
    python -m bikewatch.run --test-alert  # send a test notification and exit
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from . import matcher, notify, sources

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("bikewatch")

MAX_NEW_PER_RUN = 400
SEEN_TTL_DAYS = 180
RAW_HISTORY = 400


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"seen": {}, "raw_history": [], "source_failures": {}, "last_health_alert": None}


def save_state(path: Path, state: dict):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=SEEN_TTL_DAYS)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v.get("first_seen", "") >= cutoff}
    state["raw_history"] = state["raw_history"][-RAW_HISTORY:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1, sort_keys=True))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Scorer:
    def __init__(self, cfg: dict, session: sources.PoliteSession, images: bool, history: list[float]):
        self.cfg = cfg
        self.bike = cfg["bike"]
        self.session = session
        self.history = history
        self.img = None
        if images:
            try:
                emb = matcher.Embedder(cache_dir=os.environ.get("FASTEMBED_CACHE"))
                self.img = matcher.ImageMatcher(emb, ROOT / "reference")
            except Exception as e:  # noqa: BLE001
                log.error("image matching disabled: %s", e)

    def score(self, l: sources.Listing, max_images: int) -> dict:
        tr = matcher.text_score(l.text(), self.bike)
        raw, dup, img_score = 0.0, False, None
        thumb = l.image_urls[0] if l.image_urls else None
        if self.img and l.image_urls:
            imgs = [
                im
                for u in l.image_urls[:max_images]
                if (b := self.session.get_bytes(u)) and (im := matcher.load_image(b))
            ]
            raw, dup = self.img.similarity(imgs)
            if raw:
                self.history.append(round(raw, 4))
            img_score = matcher.calibrate(raw, matcher.baseline_from(self.history))
        total = matcher.combine(tr.score, img_score, self.cfg.get("weights", {}), dup)
        if l.location and l.location in (self.cfg.get("nearby_counties") or []):
            total = min(1.0, total + self.cfg.get("nearby_boost", 0))
        return {
            "key": l.key,
            "source": l.source,
            "url": l.url,
            "title": l.title,
            "price_eur": l.price_eur,
            "location": l.location,
            "thumb": thumb,
            "text_score": tr.score,
            "hits": tr.hits,
            "image_raw": raw,
            "image_score": img_score or 0.0,
            "duplicate_photo": dup,
            "score": total,
        }


def run(args) -> int:
    cfg = yaml.safe_load((ROOT / args.config).read_text())
    state_path = ROOT / "state" / "state.json"
    state = load_state(state_path)
    debug_dir = ROOT / "debug"

    if args.test_alert:
        ok = notify.notify(cfg, "✅ bike-watch test alert: notifications are working.", "bike-watch test")
        print("sent" if ok else "NOT sent (check secrets and the notify section of config.yaml)")
        return 0 if ok else 1

    session = sources.PoliteSession(cfg.get("request_delay_seconds", 8))

    # 1. Collect listings
    found: dict[str, sources.Listing] = {}
    for src, sc in (cfg.get("sources") or {}).items():
        if not sc.get("enabled"):
            continue
        n_src = 0
        for url in sc.get("urls", []):
            ls = sources.fetch_source(session, src, url, debug_dir)
            n_src += len(ls)
            for l in ls:
                found.setdefault(l.key, l)
        fails = state["source_failures"]
        fails[src] = 0 if n_src else fails.get(src, 0) + 1
        log.info("%s: %d listings", src, n_src)

    # 2. Keep the new, plausible ones
    new = [l for k, l in found.items() if k not in state["seen"]][:MAX_NEW_PER_RUN]
    log.info("%d listings total, %d new", len(found), len(new))
    bike, band = cfg["bike"], cfg.get("price_band", {})
    candidates = []
    for l in new:
        why = matcher.excluded(l.text(), bike)
        if why or not matcher.price_ok(l.price_eur, bike, band):
            state["seen"][l.key] = {"first_seen": now_iso(), "skipped": why or "price"}
            continue
        candidates.append(l)

    # 3. Score: thumbnail + title first, then full ad page for promising ones
    scorer = Scorer(cfg, session, images=not args.no_images, history=state["raw_history"])
    results = []
    for l in candidates:
        r = scorer.score(l, max_images=1)
        if r["score"] >= cfg.get("detail_fetch_threshold", 0.45):
            try:
                resp = session.get(l.url)
                if resp.ok:
                    sources.parse_detail(resp.text, l)
                    r = scorer.score(l, max_images=6)
            except Exception as e:  # noqa: BLE001
                log.warning("detail fetch failed for %s: %s", l.url, e)
        results.append(r)
        state["seen"][l.key] = {
            "first_seen": now_iso(),
            "score": round(r["score"], 3),
            "title": l.title[:80],
        }

    results.sort(key=lambda r: r["score"], reverse=True)

    # 4. Alert
    threshold = cfg.get("alert_threshold", 0.6)
    alerts = [r for r in results if r["score"] >= threshold]
    for r in alerts:
        text = notify.format_alert(r)
        print(text, "\n")
        if not args.dry_run:
            if notify.notify(cfg, text, f"Possible stolen bike match: {r['title'][:60]}", r["thumb"]):
                state["seen"][r["key"]]["alerted"] = now_iso()

    # 5. Tell you if a site has stopped returning results (blocked / changed)
    broken = [s for s, n in state["source_failures"].items() if n >= 3]
    last = state.get("last_health_alert")
    if broken and not args.dry_run and (not last or last < (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()):
        notify.notify(
            cfg,
            f"⚠️ bike-watch: no listings from {', '.join(broken)} for 3+ runs. "
            "The site may be blocking the runner or its page layout changed. "
            "Check the latest run's 'debug-html' artifact.",
            "bike-watch: source not returning listings",
        )
        state["last_health_alert"] = now_iso()

    write_summary(results, found, new, alerts, state)
    if not args.dry_run:
        save_state(state_path, state)
    return 0


def write_summary(results, found, new, alerts, state):
    lines = [
        f"## bike-watch run {now_iso()}",
        f"{len(found)} listings fetched, {len(new)} new, {len(alerts)} alerts. "
        f"Source failures in a row: {state['source_failures']}",
        "",
        "| score | photo | text | price | where | title |",
        "|---|---|---|---|---|---|",
    ]
    for r in results[:15]:
        price = "" if r["price_eur"] is None else f"€{r['price_eur']:,.0f}"
        lines.append(
            f"| {r['score']:.2f} | {r['image_score']:.2f} ({r['image_raw']:.3f}) | {r['text_score']:.2f} "
            f"| {price} | {r['location']} | [{r['title'][:60]}]({r['url']}) |"
        )
    md = "\n".join(lines)
    print(md)
    if p := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(p, "a") as f:
            f.write(md + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-images", action="store_true")
    ap.add_argument("--test-alert", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    t = time.monotonic()
    rc = run(args)
    log.info("done in %.0fs", time.monotonic() - t)
    sys.exit(rc)


if __name__ == "__main__":
    main()
