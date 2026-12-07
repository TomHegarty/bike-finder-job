# bike-watch

Watches DoneDeal and Adverts.ie for listings that could be a stolen bike
(here, a dark red medium Norco Sight with a RockShox ZEB, Vivid coil shock,
DT Swiss rear wheel and Stan's front wheel, taken in Howth) and sends a
Telegram alert with the photo and link when something looks like it.

It runs free on GitHub Actions every 2 hours.

## How it gets listings

DoneDeal and Adverts.ie show a Cloudflare captcha to cloud servers,
GitHub Actions included, so the bot can't load their pages from here. It
reads the sites' own **saved-search alert emails** instead:

1. Make a Gmail account just for this (or use a label-free spare one).
2. On DoneDeal and on Adverts.ie, sign up with that address and save
   broad searches with email alerts on, at the most frequent setting:
   "mountain bike", "mtb", "norco", "full suspension", and the whole
   bikes category if the site lets you save it. All of Ireland.
3. In that Google account turn on 2-step verification, then create an
   **app password** at <https://myaccount.google.com/apppasswords>.
4. Add two repository secrets: `IMAP_USER` (the Gmail address) and
   `IMAP_PASSWORD` (the app password).

Each run reads new alert emails from the last 3 days, pulls out every ad
(title, price, county, thumbnail), and scores it as below.

The direct page fetching (steps 1 and 5 below) is still in the code but
switched off in `config.yaml`. It only works from a home internet
connection, e.g. a self-hosted runner.

## How it decides something is a match

Thieves repaint bikes and list them as just "bike", so it doesn't rely on
the title:

1. **Broad net.** Each run it reads page 1 (the newest ads) of a few
   pages: DoneDeal bicycles, "mountain bike", "mtb" and "norco" searches,
   and the Adverts.ie bikes and mountain bikes categories. That covers all of
   Ireland.
2. **Cheap filters.** Kids' bikes and "wanted" ads are dropped, and so are
   prices outside 4% to 130% of the bike's value. Ads with no price are
   kept.
3. **Text score.** Brand and model count. Components count more, because
   a repaint doesn't change them: ZEB, Vivid, DT Swiss, Stan's. A frame
   size of M and nearby counties (Dublin, Meath, Kildare, Wicklow, Louth)
   give a small bump.
4. **Photo score.** CLIP image embeddings (via `fastembed`, CPU-only and
   no PyTorch) compare each listing photo with your reference photos, and
   their mirror images, so a non-drive-side shot still compares. CLIP picks
   up frame shape, suspension layout and components, not just colour. The
   score is relative to how similar an ordinary bike looks, which the tool
   learns from recent listings. A perceptual-hash check flags any photo that
   is near-identical to one of yours, in case the thief reuses your own
   photos.
5. **Second look.** Ads scoring 0.45 or more on the thumbnail and title
   get their full ad page fetched, to read the description and up to 6
   photos, and are scored again.
6. **Log and alert.** Every listing scoring 0.35+ goes in the match log;
   only 0.70+ (a strong match) sends a Telegram message. A strong photo
   match or a strong text match can trigger an alert alone.

## Where the match log lives

In this repo, updated after every run:

- [`matches/MATCHES.md`](matches/MATCHES.md): a table you can browse on
  GitHub, newest first, with thumbnail, scores, price, county and a link.
  🔔 marks the ones that were sent to Telegram.
- [`matches/matches.csv`](matches/matches.csv): the same data for a
  spreadsheet.

Each run's Actions summary also shows its top 15 listings, including the
ones below the log threshold.

Every run writes a table of the top 15 candidates to the Actions run
summary, so you can see what it's looking at and tune the thresholds.

## Setup (about 10 minutes)

### 1. Make the repo

Already done: this repo. (If you ever recreate it, keep the
`.github/workflows/watch.yml` path.)

### 2. Add photos of your bike

Put as many photos as you have into `reference/` (jpg/png/webp). The best
ones are:

- full side-on shots, drive side and non-drive side (that's how sellers
  photograph bikes)
- close-ups of the fork, shock and wheels
- anything distinctive (stickers, scratches, cable routing)

Ten different photos beat one good one.

### 3. Telegram

1. In Telegram, message **@BotFather** and send `/newbot`. Follow the
   prompts, then copy the **bot token** it gives you.
2. Open a chat with your new bot and send it any message, e.g. "hi".
3. Visit `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser. In
   the JSON, find `"chat":{"id": 123456789`. That number is your **chat
   ID**.
4. In the GitHub repo, go to **Settings → Secrets and variables → Actions →
   New repository secret** and add:
   - `TELEGRAM_BOT_TOKEN`: the token
   - `TELEGRAM_CHAT_ID`: the chat ID

Don't paste the token anywhere else. Anyone with it can send messages as
your bot.

### 4. Turn it on

- **Actions tab → bike-watch → Run workflow**, tick **Just send a test
  alert**, and run it. You should get a Telegram message within a minute.
- Run it again without the tick. That does a real pass and sends alerts
  for anything already listed that matches. Then check the run summary
  table.
- After that it runs by itself every 2 hours.

### 5. Tune

Edit `config.yaml`:

- `value_eur`: set this to what the bike was worth. It sets the price band.
- `distinctive_terms`: add anything a seller might mention.
- `alert_threshold` (Telegram) and `log_threshold` (match log): lower
  either to see more near-misses, raise to cut noise.

## Cost

Public repos get Actions minutes free. Private repos get 2,000 free minutes
a month. A run takes about 2 to 4 minutes, so every 2 hours is roughly
1,000 to 1,400 minutes a month, inside the free tier. To check more often,
change the `cron` line. Every hour would be about double that, so it only
fits if the runs stay quick.

## Being polite to the sites

- One page per search per run, page 1 only, with 8+ seconds between requests
  and an honest user agent.
- Adverts.ie's `robots.txt` disallows keyword-search (`q_`), paging and
  price-filter URLs, so this only reads the plain category pages, which
  are allowed. DoneDeal's `robots.txt` doesn't disallow search pages.
- This is for personal use to find your own property. Keep the request rate
  low.

## Facebook Marketplace

The script can't watch Marketplace, because it needs a login and actively
blocks scraping. Do this instead: in the Facebook app, search Marketplace for
"norco", "mountain bike" and "full suspension", set the location to all of
Ireland (or the widest radius), and **save each search with notifications on**.
Also check `r/irishcycling` and local cycling Facebook groups, and tell bike
shops in north Dublin, since stolen components often get sold or serviced
there.

## If a site stops returning results

DoneDeal and Adverts.ie change their page layouts sometimes, and they may
block GitHub's servers. If a site returns nothing for 3 runs in a row, you
get a Telegram warning. The page that failed is saved as the `debug-html`
artifact on that run, so the parser can be fixed.

## Running locally

```bash
pip install -r requirements.txt
python -m bikewatch.run --dry-run      # prints matches, sends/saves nothing
python -m pytest -q tests
```
