import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from bikewatch import matcher, sources

BIKE = {
    "brand": "Norco", "model": "Sight", "frame_size": "M", "original_colour": "dark red",
    "value_eur": 4500,
    "distinctive_terms": ["zeb", "vivid", "dt swiss", "stans"],
    "exclude_terms": ["kids", "wanted"],
}

ADVERTS_HTML = """
<html><body><div class="sr-grid">
 <div class="item">
  <a href="https://www.adverts.ie/mountain-bikes/bike/40789400"><img data-original="https://media.adverts.ie/eyJ/abc.jpg" src="data:image/gif;base64,xx"></a>
  <div class="price"><a href="https://www.adverts.ie/mountain-bikes/bike/40789400">€220</a></div>
  <div class="title"><a href="https://www.adverts.ie/mountain-bikes/bike/40789400">Bike</a></div>
  <div class="location">Blanchardstown, <a href="https://www.adverts.ie/for-sale/sports-fitness/bikes/mountain-bikes/829/county-Dublin/">Dublin</a></div>
 </div>
 <div class="item">
  <a href="/mountain-bikes/canyon-sender/40789401"><img src="https://media.adverts.ie/eyJ/def.jpg"></a>
  <div class="price"><a href="/mountain-bikes/canyon-sender/40789401">€1,950</a></div>
  <div class="title"><a href="/mountain-bikes/canyon-sender/40789401">Canyon sender CFR mullet</a></div>
  <div class="location">Ballincollig, <a href="/for-sale/sports-fitness/bikes/mountain-bikes/829/county-Cork/">Cork</a></div>
 </div>
 <a href="/for-sale/sports-fitness/bikes/209/">Bikes</a>
</div></body></html>
"""

DD_NEXT = {
    "props": {"pageProps": {"ads": [
        {"id": 43460094, "header": "Full suspension mountain bike",
         "friendlyUrl": "https://www.donedeal.ie/bicycles-for-sale/full-suspension-mountain-bike/43460094",
         "price": "1,200", "county": "Meath",
         "media": [{"medium": "https://media.donedeal.ie/eyJhIjoxfQ==?signature=ab12"}]},
        {"id": 43460095, "header": "Kids bike",
         "friendlyUrl": "/bicycles-for-sale/kids-bike/43460095", "price": 50, "county": "Cork"},
    ]}}
}


def test_parse_adverts_cards():
    ls = {l.id: l for l in sources.parse_adverts(ADVERTS_HTML)}
    assert set(ls) == {"40789400", "40789401"}
    a = ls["40789400"]
    assert a.title == "Bike" and a.price_eur == 220 and a.location == "Dublin"
    assert a.image_urls == ["https://media.adverts.ie/eyJ/abc.jpg"]
    b = ls["40789401"]
    assert b.price_eur == 1950 and "Canyon" in b.title and b.location == "Cork"
    assert b.url == "https://www.adverts.ie/mountain-bikes/canyon-sender/40789401"


def test_parse_donedeal_next_data():
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(DD_NEXT)}</script>'
    ls = {l.id: l for l in sources.parse_donedeal(html)}
    a = ls["43460094"]
    assert a.price_eur == 1200 and a.location == "Meath"
    assert a.image_urls[0].startswith("https://media.donedeal.ie/")
    assert ls["43460095"].url.endswith("/43460095")


def test_parse_donedeal_html_fallback():
    html = """<ul><li><a href="/bicycles-for-sale/norco-sight/43460096"><img src="https://media.donedeal.ie/x?signature=1"><p>Norco Sight</p></a>
    <p>Howth, Dublin</p><p>€2,000</p></li>
    <li><a href="/bicycles-for-sale/bmx/43460097"><p>BMX</p></a><p>€90</p></li></ul>"""
    ls = {l.id: l for l in sources.parse_donedeal(html)}
    assert ls["43460096"].price_eur == 2000 and ls["43460096"].location == "Dublin"
    assert ls["43460097"].price_eur == 90


def test_parse_detail_adds_description_and_photos():
    l = sources.Listing("adverts", "1", "https://www.adverts.ie/mountain-bikes/bike/1", image_urls=["https://media.adverts.ie/a.jpg"])
    html = """<meta property="og:description" content="Great bike, rockshox ZEB fork and Vivid coil, DT Swiss rear wheel. Barely used, selling as moving abroad, no time wasters please.">
    <meta property="og:image" content="https://media.adverts.ie/b.jpg"><img src="https://c0.adverts.ie/i/badges/x.svg">"""
    sources.parse_detail(html, l)
    assert "ZEB" in l.description
    assert l.image_urls == ["https://media.adverts.ie/b.jpg", "https://media.adverts.ie/a.jpg"]


def test_text_score():
    strong = matcher.text_score("Norco Sight medium, ZEB fork, vivid coil, dt swiss", BIKE)
    assert strong.score >= 0.9
    components = matcher.text_score("bike for sale, zeb fork, vivid shock, stans wheels", BIKE)
    assert components.score >= 0.6  # repainted, no brand, but components give it away
    vague = matcher.text_score("bike", BIKE)
    assert vague.score == 0
    # "sight" alone is a common word: small credit only
    assert matcher.text_score("great bike, out of sight", BIKE).score < 0.2


def test_filters():
    assert matcher.excluded("Kids bike 20 inch", BIKE) == "kids"
    assert matcher.price_ok(None, BIKE, {"min_fraction": 0.1, "max_fraction": 1.3})
    assert not matcher.price_ok(100, BIKE, {"min_fraction": 0.1, "max_fraction": 1.3})
    assert matcher.price_ok(900, BIKE, {"min_fraction": 0.1, "max_fraction": 1.3})


def test_combine_and_calibrate():
    assert matcher.calibrate(0.78, 0.78) == 0
    assert matcher.calibrate(0.97, 0.78) == 1
    w = {"image": 0.65, "text": 0.35}
    assert matcher.combine(0, 0.9, w) >= 0.8       # photo alone can alert
    assert matcher.combine(0.9, 0.0, w) >= 0.8     # text alone can alert
    assert matcher.combine(0, 0, w, dup=True) == 1.0
    assert matcher.combine(0.3, None, w) == 0.3


class FakeEmbedder:
    """Colour-histogram 'embedding' so the image pipeline can be tested offline."""
    def embed(self, images):
        vs = []
        for im in images:
            h = np.array(im.resize((32, 32)).histogram(), dtype=np.float32)
            vs.append(h / np.linalg.norm(h))
        return np.array(vs)


def _bike_img(colour, offset=0):
    im = Image.new("RGB", (200, 120), "white")
    d = ImageDraw.Draw(im)
    d.ellipse((10 + offset, 60, 70 + offset, 118), outline="black", width=4)
    d.ellipse((130, 60, 190, 118), outline="black", width=4)
    d.polygon([(40, 90), (100, 40), (160, 90)], outline=colour, width=8)
    return im


def test_image_matcher_duplicate_and_similarity(tmp_path: Path):
    ref = _bike_img("darkred")
    ref.save(tmp_path / "ref.jpg")
    m = matcher.ImageMatcher(FakeEmbedder(), tmp_path)
    same, dup = m.similarity([ref])
    assert dup and same > 0.99
    other, dup2 = m.similarity([Image.new("RGB", (200, 120), "green")])
    assert not dup2 and other < same


def test_match_log(tmp_path):
    from bikewatch import run
    m = {"found": "2026-12-07T22:00:00+00:00", "score": 0.8, "image_score": 0.9, "text_score": 0.2,
         "price_eur": 900.0, "location": "Dublin", "source": "donedeal", "title": "Bike | red",
         "url": "https://www.donedeal.ie/bicycles-for-sale/bike/1", "thumb": "https://media.donedeal.ie/x",
         "hits": ["zeb"], "alerted": True, "duplicate_photo": False}
    run.write_match_log(tmp_path, [m], 0.35, 0.7)
    md = (tmp_path / "MATCHES.md").read_text()
    assert "🔔 **0.80**" in md and "Bike / red" in md
    assert "zeb" in (tmp_path / "matches.csv").read_text()


def test_email_tracking_links_resolved_and_parsed():
    from bikewatch import email_source
    html = """<table><tr><td>
      <a href="https://click.email.donedeal.ie/?u=https%3A%2F%2Fwww.donedeal.ie%2Fbicycles-for-sale%2Fbike%2F43460099%3Futm_source%3Demail">
        <img src="https://media.donedeal.ie/abc?signature=1"></a>
      <a href="https://click.email.donedeal.ie/?u=https%3A%2F%2Fwww.donedeal.ie%2Fbicycles-for-sale%2Fbike%2F43460099">Bike</a>
      <p>€300</p><p>Swords, Dublin</p></td></tr></table>"""
    out = email_source.resolve_tracking_links(html)
    ls = {l.id: l for l in sources.parse_donedeal(out)}
    l = ls["43460099"]
    assert l.url == "https://www.donedeal.ie/bicycles-for-sale/bike/43460099"
    assert l.price_eur == 300 and l.location == "Dublin" and l.image_urls
