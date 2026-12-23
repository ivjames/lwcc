# lwcc — worship guides for lwcc.lab980.com

The worship-guide site and the app that keeps it fed: upload the week's PDF
at `/admin`, it converts and publishes immediately, and the newest Sunday
becomes the front page.

## The app

- `GET /` — the current (newest) Sunday's guide
- `GET /<YYYY-MM-DD>/` — any published Sunday (permanent URLs)
- `GET /archive` — every published Sunday
- `GET /admin` — the admin area (batch upload with per-file results, review
  panel, guide editor). Every admin page is behind a sign-in: email and
  password at `/admin/login`, after which an HttpOnly cookie holding a
  server-side session id (~6 months) keeps that browser signed in.
  `POST /admin/logout` destroys the session, so the cookie is dead everywhere
  at once rather than merely forgotten by one browser (the GET only offers
  the button — a `SameSite=Lax` cookie rides along with any cross-site
  navigation, so signing out on a GET would let any page, or a link
  prefetcher, end someone's session). Checking the password and
  opening the session are one transaction, so a reset landing mid-sign-in
  cannot be outrun by someone still holding the old password.
- `GET /invite/<token>` — where accounts come from. There is no sign-up and
  no shared password: an administrator mints a one-time link, the person
  opening it chooses their own password and is signed in on the spot. Links
  work once and expire after seven days. The same mechanism, pinned to an
  existing address, is the password reset — redeeming one signs that
  account's other browsers out.
- `GET /admin/users` — administrators invite, reset, remove and revoke
  (`POST /api/users`). Removing an account signs it out everywhere
  immediately. Staff never see the link and get a 403 at the URL.
- `GET /admin/history` — the per-file upload results (filename, status,
  warnings, errors), browsable long after the upload page is closed:
  every conversion ever run, newest first, filterable by outcome
  (`?status=ok|warned|failed`). Backed by `uploads.log`; the last few also
  appear on `/admin` as a Recent-uploads card.
- `POST /api/upload` — raw PDF body, authenticated by the session cookie.
  There is no API token — a signed-in browser or nothing. The bytes are spooled and accepted
  immediately; a server-side queue converts one file at a time and publishes
  to `public/<date>/`, so batch uploads are bounded by bandwidth, not OCR —
  the admin page polls `GET /api/status?ids=…` for per-file progress, and
  every outcome (with parser warnings) lands in `/admin/history`. Add
  `?sync=1` to convert before the reply and get the result inline (the old
  behavior). `?date=YYYY-MM-DD` pins the publish date, winning over whatever
  the parser reads — for memorial programs whose printed dates are not the
  service date; the admin upload table has a per-file date field for this.
  Failed conversions keep their PDF in `queue/failed/` and show on `/admin`
  with a Retry button (optionally pinned to a date) — after a parser fix,
  no re-upload is needed.
- `GET /healthz` — liveness for the platform `health-check` sweep

## Who can do what

Two roles. **Staff** upload, retry a failed conversion, mark a Sunday
reviewed, and edit a guide's text. **Admins** do all of that plus the
maintenance side: re-render, re-convert (both kinds), the whole-backlog
sweeps, cancel pending re-conversions, unpublish, and `/admin/users`.

The split is enforced twice on purpose. The panel doesn't render an
admin-only button for a staff account (`manage_html` / `recent_uploads_html`
take the signed-in user), and the API refuses the action anyway with a 403
(`ADMIN_ONLY_ACTIONS` near the top of `app.py`). The HTML is a courtesy; the
server is the rule.

Admin is a role, not an address: whoever is invited with `--admin` has it.
Pinning it to one email instead would be a change to `is_admin` in `app.py`
and nowhere else.

Every published Sunday links its printed original: the week-nav strip on a
guide page offers "Original PDF" (`/<date>/original` — an embedded viewer
with a link back to the converted page and a download link) whenever the
source is stored.

Every published Sunday keeps its uploaded PDF as `public/<date>/source.pdf`,
so after a parser upgrade the admin panel's **Re-convert** action re-runs the
converter server-side — no re-upload needed. Sundays uploaded before
retention existed have no stored source; re-upload those once. Re-convert
discards hand-edits to that Sunday (it re-parses the PDF from scratch).

Batch re-conversions are restart-durable: each queued Sunday leaves a
marker in `queue/reconvert/` until its job settles, and the app resumes
survivors on startup — a redeploy mid-sweep pauses the batch instead of
losing it. Conversion workers default to one per core (max 4); set
`CONVERT_WORKERS` in `.env` to override.

**Re-convert, keep edits** merges instead (`wgconvert/merge.py`): the
published guide stays the skeleton — the operator's text, structure, and
classifications win — while any field whose text still matches the printed
PDF (canonically: tags stripped, typography normalized) adopts the fresh
conversion's markup and accent colors, headings with no accent set adopt the
detected one, and the flyer/photo/cover inventory follows the fresh
conversion (photo captions the operator has set win over the fresh parse's).
Edited text simply has no canonical match and passes through untouched. A
"Refresh every Sunday, keep edits" sweep runs the same merge across the
backlog through the server queue; each sweep registers a server-side meter
that the queue banner and the sweep card show live ("37 of 120 done, 3
failed" with a progress bar, in any browser) until its last job settles.

Batching the backlog: select every PDF at once in the `/admin` upload card
(the file picker is multiple, and dragging a folder's worth onto the drop
zone works too) — the uploads go up one after another and the server queue
converts them, so the page can be closed once the last one has uploaded.
Or convert locally with `bin/wg-convert convert backlog/*.pdf -o public/` and
commit/rsync the output — same result, no app involved.

## Deploy on the droplet

`lwcc.lab980.com` is provisioned per lab980 conventions (nginx vhost →
local port, pm2, certbot). First deploy:

```
cd /var/www/lwcc                      # provision-site cloned the repo here
ln -sf /var/www/lwcc/bin/lwcc /usr/local/bin/lwcc
lwcc deploy                           # first pm2 start (from START_CMD in bin/lwcc), probe, save
lwcc invite --admin --for you@example.com   # open the link it prints, set a password
health-check --site lwcc
```

`.env` is optional — every setting in it has a default (see `.env.example`).
**Nobody can sign in until that first invite is redeemed**; the app says so
on startup when `users.json` is empty. That is the intended state of a fresh
install, not a fault.

`lwcc deploy` sees that nothing named `lwcc` is registered with pm2 and runs
the `pm2 start` in `START_CMD` at the top of `bin/lwcc` — `app.py` under
`python3`, `--port 8069`, a 200M memory ceiling, the same shape
`ecosystem.config.cjs` describes. Every pm2 call the CLI makes is scrubbed
(`env -i` plus `PATH`, `HOME`, `LANG`, `PORT`, `PYTHONUNBUFFERED`): nothing
from the shell that ran it reaches pm2, the process, or `~/.pm2/dump.pm2`.
Settings reach the app from `.env` only — there is no box-level key store —
and accounts from `users.json` beside it (mode 0600, gitignored, never
committed). Both survive a deploy; neither belongs in git. If `users.json`
is ever left unparseable by a hand edit, the admin area answers 503 with the
reason and refuses every write rather than treating the damage as an empty
store — the file keeps every account, and fixing the JSON restores them. Don't `pm2 start`
or `pm2 restart --update-env` by hand; use the CLI.

The droplet needs `poppler-utils` and `tesseract-ocr` installed (`apt-get
install -y poppler-utils tesseract-ocr`) for uploads to convert.

**nginx one-time tweak** (the provisioned vhost defaults reject PDF-sized
uploads with a 413 and can time out slow OCR): add inside the `server {`
block with `listen 443` in `/etc/nginx/sites-available/lwcc.lab980.com`:

```
    client_max_body_size 50m;
    proxy_read_timeout 300s;
```

then `nginx -t && systemctl reload nginx`.

**Rate-limiting sign-ins** is nginx's job here, not the app's: only the vhost
sees the real client address (the app is behind a proxy, and trusting an
`X-Forwarded-For` it does not control would be worse than not limiting at
all). The app bounds the *cost* of a burst — at most
`MAX_CONCURRENT_HASHES` scrypt hashes run at once, so wrong passwords cannot
exhaust the process — and sleeps half a second on each failure, but it does
not count attempts per address. If this site ever faces more than the church
office, add to `http {}` and the sign-in location:

```
    limit_req_zone $binary_remote_addr zone=lwcclogin:1m rate=10r/m;
    location = /admin/login { limit_req zone=lwcclogin burst=5 nodelay; proxy_pass ...; }
```

The app listens on **8069** (`--port` in `START_CMD` and in
`ecosystem.config.cjs`; `LWCC_PORT` overrides the CLI); make sure it matches
the `proxy_pass` port in `/etc/nginx/sites-available/lwcc.lab980.com` — edit
whichever side disagrees.

Subsequent deploys, after a merge to `main` (merging does not deploy):

```
lwcc deploy          # fast-forward to origin/main, pm2 restart, probe, save
lwcc restart         # pm2 restart + probe (re-reads .env)
lwcc logs [n]        # tail pm2 logs (default 100 lines)
lwcc status          # HEAD, pm2 state, .env keys, accounts, local + public probe, cert
```

People:

```
lwcc invite --for office@example.com        # staff: upload, review, edit
lwcc invite --admin --for you@example.com   # also maintenance + /admin/users
lwcc invite --reset --for office@example.com  # password reset link
lwcc users                                  # accounts + links waiting to be used
lwcc user-remove office@example.com         # deletes the account, signs it out
lwcc invite-revoke <token>                  # cancels a pending link
```

Day to day this is easier from `/admin/users`; the CLI is what mints the
first administrator, and what recovers the site when nobody can sign in.

`lwcc redeploy` is kept as an alias of `deploy`. **How `deploy` syncs:** `git
fetch` then `git merge --ff-only origin/main` — not the lab980 template's
`reset --hard`, because this repo keeps `main` merge-commits-only and the
droplet checkout follows the same rule; a diverged checkout makes `deploy`
stop and say so rather than discard anything. `deploy` exits non-zero (and
does not `pm2 save`) when nothing answers on `127.0.0.1:8069/healthz`
afterwards; `pm2 save` also only runs when every registered pm2 process is
online. Overrides: `LWCC_FQDN`, `LWCC_BRANCH`, `LWCC_PORT`, `LWCC_PROBE_TRIES`.

Tests: `python3 test/run.py` (converter) and `python3 test/test_app.py`
(upload flow, end to end).

# Worship-guide converter

Converts Community Church Leisure World's weekly worship-guide PDFs into
accessible web pages, one per Sunday. The `wg-convert` CLI writes each as a
self-contained HTML file (images inlined, no external requests); the site
itself publishes pages that link to the image files beside them and to one
shared banner, so image data is stored once and not again inside every page. Built to chew through the backlog of past
guides as well as each new week's PDF.

```
wg-convert convert WG_2026_08_02.pdf            # -> out/2026-08-02/{index.html, guide.json, cover.jpg}
wg-convert convert backlog/*.pdf -o site/       # batch a whole folder
```

## How it works

Three stages, each usable on its own:

Scanned bulletins (no text layer) are read too: pages whose OCR reads as
typed prose are structured through the normal parser — order of worship,
prayers, announcements and all — with a note recording the OCR provenance
(the Original PDF link shows the printed page for verification). Art and
poster pages stay images; engraved scores are dropped as everywhere else.
A scan that is mostly art publishes as a facsimile of page images.

1. **extract** (`wgconvert/extract.py`) — `pdftohtml -xml` gives every text run with
   font, color, position, and bold/italic flags. Sheet-music engraving noise
   (Finale exports: note glyphs, lyric syllables, composer credits) is dropped
   by fontspec — engraving text uses the Maestro music fonts and prints in
   `#231f20`, real text in `#000000`/accent colors. Emoji placeholders
   (invisible glyphs, opacity 0) are dropped too. `pdfimages` pulls the weekly
   cover art (largest photo-shaped image on page 1). Pages with no text layer
   — the GPS notes card and the Prayer Journal are flattened screenshots — are
   OCR'd with tesseract at 300 dpi; each recognized word's ink color is
   sampled from the rendered page (median of the dark pixels in its box), so
   scanned bulletins keep the colored text some sections rely on — scans have
   no boldness, so accent-ink headings are their only structural marker.

2. **parse** (`wgconvert/parse.py`) — classifies the extracted lines into a
   structured `guide.json`: date/season, message series, welcome, the order of
   worship (labels, titles, speakers, prayers with their line structure,
   scripture with verse-number superscripts, congregation refrains, stage
   directions), music team, prayer requests, announcements, special events,
   and the prayer journal. Interstitial photos — images set between the
   prose on otherwise-textual pages, which are neither the cover nor a
   full-page flyer — are kept too (`images` in guide.json): the placed-image
   boxes `pdftohtml` reports are filtered down to content-shaped ones (icons,
   off-page background art, full-page backdrops, and panels with text printed
   on them are not photos; a picture *of* printed music — a hymnal snippet
   pasted in as an image — is recognized by its pixels, colorless bilevel
   print with staff lines, and dropped with a note under the
   music-not-reproduced rule), the caption printed under a photo is claimed
   for it rather than leaking into the surrounding section, and each photo is
   published as a crop of its rendered page (`photo-<page>-<n>.jpg`) in a
   Photos section. Nothing is silently dropped; findings are
   two-tier: **warnings** mean content may be lost or wrong (missing
   sections in a text guide, an uncorroborated OCR date — these flag the
   review panel and exit code 1) while **notes** mean content was kept but
   classified loosely (unrecognized label parsed generically, unlabeled
   block kept) — recorded in guide.json and the upload history, no review
   demanded.

3. **render** (`wgconvert/render.py`) — `guide.json` + `config/church.json` +
   `template/guide.css` → `index.html` in the approved design: sticky section
   nav, large-type serif body, skip link, reduced-motion support, banner and
   cover embedded as data URIs.

The intermediate `guide.json` is the correction point for backlog quirks:

```
wg-convert parse odd-week.pdf        # produces guide.json (+ cover image)
$EDITOR out/1999-03-07/guide.json    # fix whatever parsed oddly
wg-convert render out/1999-03-07/guide.json
```

Body text in `guide.json` may carry only `<b>`, `<i>`, `<sup>`, and
`<span class="fc-…">` markup (already escaped by the parser); prayers use
`\n` for their line breaks. Everything else is plain text. The `fc-` spans
carry printed accent inks **exactly**: `fc-rrggbb` classes hold the print's
own hex, and the renderer generates one CSS rule per ink, darkened only as
far as WCAG 4.5:1 against the page background demands (hue preserved — the
print's orange stays orange). The five named classes (`fc-maroon` …) remain
supported for guides published before exact inks. Headings printed in a
single ink get a `color` field ('#rrggbb'); rainbow-lettered headings
instead get `headingHtml`, per-letter ink spans over the Title Case heading
(dropped automatically if the heading text is later edited); prayer-request
names carry `nameColor`. Deliberate rainbow lettering (single letters in
distinct ink families) is preserved run for run; accidental mid-word ink
changes still unify to one color per word.

## Requirements

- Python 3.10+ (stdlib only, no pip dependencies)
- `poppler-utils` (`pdftohtml`, `pdfimages`, `pdftoppm`, `pdfinfo`)
- `tesseract-ocr` — only for the Prayer Journal page; without it the page is
  skipped with a warning
- Pillow — optional. With it, a cover that comes out of the PDF as a PNG is
  re-encoded as a JPEG at most 1600 px on its longest side (new uploads, and
  existing Sundays when re-rendered). Without it covers are kept as extracted.

## Repo layout

```
bin/wg-convert       CLI (convert | parse | render)
wgconvert/           extract / parse / render / cli / known_texts (Python package)
template/guide.css   the approved page styles
assets/banner.png    church masthead (shared by every issue)
config/church.json   name, address, phone, service time, vision line
samples/             sample PDF + its parsed guide.json (regression reference)
test/run.py          python3 test/run.py — converts the sample, asserts the structure
```

## Conventions & judgment calls

- **Faithful to the source**: typos in the PDF are preserved, not copyedited.
  Fix them in `guide.json` and re-render if desired.
- Hymn/offertory/reflection items keep title + performer only; engraved music
  is web-hostile and is deliberately not reproduced. Fixed liturgy that exists
  *only* as engraving (the Doxology) is filled in from `wgconvert/known_texts.py`.
- The GPS "Notes from the Service" page is intentionally skipped — it's a
  print-only fill-in card.
- Announcement emoji are assigned by heading keyword in `wgconvert/render.py`
  (`announcementEmoji` / `eventEmoji`); extend the maps as new headings appear.
- En dashes between words become em dashes (house style); curly quotes are
  kept in prose, straightened in titles.

## Deployment note

Per lab980 conventions the output is static — `out/` can be rsynced to any
vhost or committed to a site repo. No server component.
