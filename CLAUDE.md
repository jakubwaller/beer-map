# CLAUDE.md

Guidance for coding agents working in this repository.

## What this is

A map of German, Austrian, Czech, Polish and Slovak drinking venues filterable by draft beer brand and serving type (Fassbier/Tankbier); every venue in all five countries is in the DB (`pipeline/country.py` sweeps nationwide, tile by tile), branded venues are exported to GeoJSON, and the brandless majority is served per viewport via `/api/gray`. A Python pipeline builds a SQLite DB + GeoJSON export; a static vanilla-JS frontend renders it; a FastAPI app adds tile/search endpoints and anonymous submissions with a moderation queue. Deployed as a Docker container behind Caddy on a Linux VPS (it ran on a Raspberry Pi until August 2026 — older notes still say "the Pi").

## Working in this repo

**Work in a git worktree, not this checkout.** More than one session runs here at once and they
share the working tree. Run `git status` before you edit anything: modified or untracked files you
did not create mean someone else is mid-task, and a `git add -A` or `git checkout -- .` will eat
their work with no warning. Isolate instead:

```bash
git fetch origin
git worktree add -b <branch> ~/gitlab/.worktrees/beermap-<task> origin/main
```

Branch from `origin/main`, never the local `main` — that ref is whatever a past session left
checked out, and fetching is safe from any session while pulling rewrites files under a
concurrent one. For the same reason, read `git show origin/main:<path>` rather than the shared
checkout when you need to know what is on `main`.

Stage by naming paths, never `git add -A` / `git commit -a`, in any checkout you share.

## Commands

```bash
source .venv/bin/activate            # venv with requirements.txt installed

pytest -v                            # Python pipeline + API tests
pytest tests/test_matching.py -v     # one file
pytest tests/test_api.py::test_submit_ok -v   # one test
node --test web/*.test.js            # frontend pure-function tests (Node)

python -m pipeline.run               # full dataset rebuild -> web/data/venues.json
python -m pipeline.country           # nationwide venue sweep (weekly; --resume to continue)
python -m pipeline.rekey             # dry run (asks the OSM API): venues the next build re-keys
python -m http.server -d web 8000    # serve frontend only (no API)
uvicorn api.app:app                  # serve frontend + API on one origin
python -m pipeline.export_curation   # print approved community subs as curation.yaml entries
python -m pipeline.osm_push --dry-run # push approved hours corrections to OSM (docs/OSM-WRITEBACK.md)
python -m pipeline.osm_notes --dry-run # post approved new places / closures OSM lacks as OSM Notes
```

Code targets Python 3.9+ — every module starts with `from __future__ import annotations`; keep union type hints (`str | None`) behind it.

## Architecture

### Trust hierarchy (the core concept)

Every venue↔brand link (`venue_brand` edge) records its `source`, and sources are ranked: `manual` (curation.yaml) > `community` (approved submissions) > `finder:<brand>` (scraped brand locators) > `osm` (`brewery=` tags). This ranking is implemented **twice and must stay in sync**: the SQL `ORDER BY CASE` in `fetch_venues_with_brands` (`pipeline/db.py`) and `rank()` in `web/datasource.js` (its `dedupeBrands` assumes best-trust-first order).

### Pipeline (`pipeline/run.py`)

One idempotent build, run nightly via cron and by `docker-run.sh`:

1. **OSM**: fetch the sweep cities' pubs/bars (plus brewery-tagged venues nationwide) via Overpass (`osm.py` — tries mirror list `OVERPASS_URLS` with retry/backoff on transient statuses), upsert venues, extract edges from `brewery=` tags. The `opening_hours` tag rides along on the venue row and into the export (OSM is its only source — nothing else writes it). Two kinds of answer that look like success are refused there: one from a database older than `OVERPASS_MAX_DATA_AGE_H` (read off `osm3s.timestamp_osm_base` — in August 2026 private.coffee was 102 days behind and kumi 23, both HTTP 200) and one carrying a timeout `remark`. Neither is retried on the same mirror; the next one gets the query. Before each request to a host in `OVERPASS_STATUS_HOSTS`, `/api/status` is read and the announced slot wait slept off — the main instance holds a used slot ~40 s no matter how short the query, so firing back to back only collects 429s.
   Before the import writes, `rekey.py` merges a visible OSM venue no import has seen for 10 days into the one visible, freshly seen OSM venue with the same `fold()`ed name within 50 m (10 m for a name 2+ other visible venues within 300 km carry, the pair itself and hidden venues not counted; a different street address blocks it) — the duplicate a mapper kept, or the node a pub moved onto from its building way — but only once the OSM API confirms the old element is deleted (410) or has no `name` tag at all (its name is not compared with ours: partner names differ). Age alone proves nothing: partner-hint and `/admin`-linked venues are never refreshed by an import, and a missed weekly sweep ages every country-only venue. Edges merge (newest `last_seen` per brand), submissions are rewritten, and `osm_rekeys` remembers the old id so curation.yaml entries, cached duplicate candidates and partner reports still carrying it resolve to the survivor (`db.resolve_osm_id`). None or several candidates, an element OSM still has, a 404 (unknown id, e.g. wrong `OSM_API_URL`: backed off 10 days like a kept venue, lookups go on) or a failed lookup: left alone.
2. **Finders**: per-brand "where to drink" scrapers (`pipeline/finders/`), fuzzy-matched to OSM venues by name + distance (`matching.py`, rapidfuzz, 85 threshold / 120 m). A failing finder logs a WARN and never kills the build.
3. **Curation**: `curation.yaml` entries applied as `source="manual"` (`curation.py`). Entries resolve a venue by `osm_id`, by `lat`+`lon` (creates a `manual/<slug>` venue), or by fuzzy name. An entry without `brand` just pins the venue (gray dot) — for places the amenity sweep can't see, e.g. tagged `shop=alcohol`.
4. **Community**: all approved submissions re-applied (`submissions.apply_approved`) — this is why approved venue edits/closures survive the OSM re-import each build.
5. **Export**: GeoJSON to `web/data/venues.json` (`export.py`) — **branded venues only**. Hidden (closed) venues stay in the DB but are excluded. Brandless venues are never exported; `/api/gray/{z}/{x}/{y}` serves them per slippy tile straight off the DB.

`osm.py` also has a circuit breaker, and it is deliberately blunt: a host whose port refuses the connection is rested on the spot with a doubling cool-down (15 min → 2 h), three queries in a row exhausting their retries rest it too, and when every host is resting `fetch_overpass` raises `OverpassUnavailable` without a packet — `country.py` then waits for the first host to come back (three times, then stops with a `--resume` hint) instead of quartering tiles that were never asked. Earned on 2026-08-23, when Overpass had banned the host's IPv4 and the sweep kept knocking 1,500 times. Don't trade it for more retries. Queries to one host are also paced (`OVERPASS_MIN_INTERVAL_S`, 20 s from start to start; 30 s after a 429), because the servers ban automatically and `/api/status` no longer spaces us. A 406 is a ban on the user agent, so the host is rested at once, never retried; a 200 whose body is not JSON (an overloaded mirror's error page) counts as a failed request like a 504.

Separately, `pipeline/country.py` sweeps every venue in DE+CZ+AT+PL+SK into the same `venues` table: a grid of 1° bbox tiles (a single country-wide Overpass query times out), each clipped to the country areas, quartered on failure, recorded in `country_tiles` for `--resume`. It runs weekly; the nightly run never deletes its venues (everything is upserts).

Everything is upserts keyed on `(venue_id, brand_id, source, beer)` — `beer` (specific product, `''` = brand-only) is part of the PK so one venue can list several beers of a brand. Schema migrations are hand-rolled in `pipeline/db.py` (`_MIGRATIONS` + `_migrate_venue_brand_pk`); the DB was created with `CREATE TABLE IF NOT EXISTS`, so new columns must be added there too.

### API (`api/app.py`)

`create_app()` builds a FastAPI app that also mounts `web/` as static files (single origin). `GET /api/gray/{z}/{x}/{y}` returns the brandless venues of one slippy tile (z 8–14, browser-cacheable for an hour); `GET /api/search?q=` searches the whole venue table over the folded `search_key` column — `fold()` in `pipeline/db.py` MUST stay in sync with `fold()` in `web/datasource.js`, the client compares against the same folded strings. `POST /api/submit` takes anonymous add/remove/edit_venue/close_venue/add_venue submissions (honeypot field + per-IP rate limit); `POST /api/partner/submit` is the same queue for partner apps (Dopivatel): bearer token from `PARTNER_TOKENS`, idempotent on the partner's `ref`, a per-partner daily cap instead of the IP limit, one nightly digest (sent by `pipeline.run`) instead of a notification per report, and a `venue` hint that lets approval create a venue the sweeps lack — the contract is **[`docs/PARTNER-API.md`](docs/PARTNER-API.md)**. `/admin` is an HTTP-Basic (`BEERMAP_ADMIN_PW`) moderation page. Approving applies the change immediately and re-exports the GeoJSON — no pipeline run needed. A report's brand and beer can be corrected in the card's inputs before approving (the optional JSON body of the approve call; approve-all refuses while a card has unsent edits). `edit_venue` geocodes the new address via Nominatim (`geocode.py`) to move the pin; geocode failure falls back to text-only update. `add_venue` (the "Ort fehlt?" form) geocodes at approval time and creates a `community/<slug>` venue; the hit is stored on the submission row so nightly re-applies don't re-geocode, and a submission that can't be applied (venue gone, address not geocodable) stays pending instead of being approved into a no-op. Before that, `/admin` shows each add_venue's duplicate candidates (`pipeline/dedupe.py`: our venues within 75 m (250 m for a visitor report, whose pin is a geocoded address; partner rows keep 75 m) with a similar folded name or within 15 m, plus OSM API `map` elements by the same rules, cached on the row — geocode misses too — at most 3 network lookups per page load, fail-soft when OSM is down); "Verknüpfen" sets `assigned_osm_id` (the reported point parks in `hint_lat`/`hint_lon` until "Lösen"), so approval attaches the brand to that venue (or creates it from the OSM element) instead of a `community/<slug>`. Approve-all skips unlinked add_venues with a DB look-alike (same radius). The OSM Note job (`osm_notes`) uses the wide radius only for rows with no cached `osm_candidates`, 75 m otherwise. Client IP comes from `X-Forwarded-For` via ProxyHeadersMiddleware — safe only because the container has no public port and Caddy is the sole ingress.

`pipeline/export_curation.py` renders approved submissions as curation.yaml entries so they can be committed to git and survive DB loss.

`pipeline/osm_push.py` carries approved `edit_hours` submissions upstream to OSM — daily from cron with `--auto` (24 h after approval, at most 5 per run, never forced; refusals stay pending for a human) or by hand, one changeset per venue, the element re-fetched and sent back whole with its `version` so a concurrent edit gets a 409 instead of being overwritten. The changeset says where the hours really come from (a visitor report on zapfkompass.de, moderator-reviewed); never tag it `source=survey`. `submissions.osm_changeset` records the outcome (NULL = to push, N = changeset, 0 = resolved without upload). `pipeline/osm_notes.py` is its sibling for what OSM lacks: an approved `add_venue` not linked to an OSM element, or a `close_venue`, becomes one OSM Note (local language, honest source, no personal data) for a mapper to verify — never a direct edit; `submissions.osm_note_id` has the same NULL/N/0 meaning. `pipeline/osm_auth.py` mints the token. Runbook: **[`docs/OSM-WRITEBACK.md`](docs/OSM-WRITEBACK.md)**.

### Frontend (`web/`)

No build step, no npm deps: vanilla ES modules + vendored MapLibre (`web/vendor/`). The pure functions live in `datasource.js` (load/dedupe/filter, the folded token-scored venue search, and the brand chip/picker lists), `hours.js` (the OSM `opening_hours` subset parser, "open now" and the German week view) and `hittest.js` (nearest-tap-target maths) — those are the unit-tested part, via `node --test web/*.test.js`. `app.js` does the map, filter UI, search dropdown, brand autocomplete, and submission forms.

A tap is resolved by proximity, not by landing on the glyph: every drawn dot registers as a tap target carrying its radius, and the nearest one within the slop of its edge opens (`TOUCH_SLOP` 22px, `MOUSE_SLOP` 6px, picked per click from the `pointerType` of the `pointerdown` that caused it — a touchscreen laptop has both pointers and calls itself the mouse, so the device is the wrong thing to ask, and the click's own label is not trustworthy on every engine). Hitting a 16px venue dot, or a 4px gray one, is otherwise a game of skill on a phone. The dismissal and hold rules below are about fingers only: within its 6px slop a mouse click counts as a direct hit, so it neither waits nor defers to a dismissal. Desktop is not left untouched by that — a click 6px off a gray dot now opens it, and a click that dismisses the dropdown can open a venue with it — but at that distance the pointer was on the dot. What this must keep doing:

- Measure to the dot's **edge**, so a 56px cluster does not lose the tap to a small dot nearer its centre.
- Aim at where the finger came **down** — the `touchstart` lngLat, re-projected when the click arrives. A tap that smears a few pixels drags the map along under it, and the release pixel then names the neighbouring pub.
- Let a finger that **dismisses** the suggestion list do only that — unless it came down inside a dot's glyph, which is unambiguous and opens it, the same answer the dot's own marker gives. That exception is real for a 16px venue dot and a cluster; a gray dot is 4px across at zoom 10, so at low zoom a finger cannot land inside one and the dismissal wins. With the slop this wide there is barely a spot in a city that is not near some dot, so a dismissing tap would otherwise always come with a venue attached.
- Open **nothing** for a finger that landed while the map was still gliding under the user's own fling (`userMoving && map.isMoving()` at `pointerdown`, marker `onclick` included): that tap was there to stop the glide, and it would otherwise open whichever pub slid under the finger. A programmatic easeTo or flyTo does not count — a tap during one of those is aiming at a dot.
- **Hold** a finger's near miss for `NEAR_TAP_HOLD_MS` and drop it if any new press follows (a document-level `pointerdown`, so a hand moving on to the search box or a chip counts): a double tap is how you zoom in, and its first tap arrives here as an ordinary click. A tap that landed *on* a dot is never held — it is unambiguous, and holding it would make the common case feel slow.

Three filters combine: the serving group (all/draught/fass/tank), a brand, and the "Jetzt geöffnet" toggle. Open-now drops every venue whose `opening_hours` is missing or outside the parser's scope — "we don't know" is not a yes — and re-checks itself every minute, since it is the one filter that goes stale while the map just sits there. Only ~9 of the ~1500 brands fit the chip bar; the rest live behind the "Alle Marken" chip, whose picker searches all of them and puts the chosen one in front of the bar so it stays visible and switch-off-able.

Two mobile-Safari rules the UI depends on: form inputs are ≥16px on small screens (anything smaller makes iOS zoom the page on focus), and suggestion lists are hand-rolled rather than `<datalist>`, which mobile Safari renders erratically.

`web/og-image.jpg` is the social preview card referenced by the `og:`/`twitter:` meta in `index.html`; regenerate it with `docs/og-image.md`. Venue names/addresses/brands come from OSM (publicly editable), so **every interpolated value must go through `esc()`** before entering popup HTML.

### Configuration

All runtime config is env vars read in `pipeline/config.py` (`BEERMAP_*`, `TELEGRAM_*` for moderation notifications). Brand spelling variants are folded to canonical display names in `BRAND_ALIASES` there — add new aliases when a brand appears under multiple spellings.

## Common changes

- **New brand finder**: add `pipeline/finders/<brand>.py` subclassing `BaseFinder` (set `brand`, `url`, `serving`; implement `parse`), register in `FINDERS` in `pipeline/finders/__init__.py`, add a fixture-based test in `tests/test_finders.py`. `http_get` in `pipeline/finders/base.py` already rate-limits and sets the identifying User-Agent — external services (Overpass, Nominatim) block generic UAs, so keep using it.
- **Curating data**: edit `curation.yaml` (`action: add|remove`, `serving: fass|tank`, `verified:` date, optional `beer:` for a specific product), then re-run the pipeline.

## Autodeploy workflow

When a bugfix or feature is ready, ship it end to end without being asked for each step:

1. **Test**: `pytest -v` and `node --test web/*.test.js` — all green before anything else.
2. **Branch + commit**: create a descriptive branch off `origin/main` (never commit to `main` directly), commit the change.
3. **PR**: push and open a GitHub PR with `gh pr create` (summary + test results in the body).
4. **Merge**: `gh pr merge --squash --delete-branch` once CI/checks (if any) pass.
5. **Deploy and verify** per **[`docs/DEPLOY.md`](docs/DEPLOY.md)** — that file is the runbook and the only place deploy commands live. Do not copy them here; a second copy is what rots. (It already did: the verify step drifted to a domain that only 301s, and reported a healthy deploy as a failure until #47.)

Verify against **https://zapfkompass.de**, the canonical host. `www.zapfkompass.de` and `beermap.jakubwaller.eu` only redirect there, so checking them reports a healthy deploy as a failure.

A web-only change still needs the deploy, but not a dataset rebuild — the pipeline is what takes the time, not the container. The runbook has that shorter path; it is not `./docker-run.sh` with the last step left off, because the asset cache-buster then has to be passed by hand or Cloudflare keeps serving the old bundle.

If tests fail or the deploy verification fails, stop and report — do not merge or leave the server half-deployed.

## Tests

Tests are offline: finders are tested against inline HTML fixture strings (`parse()` only, no fetch), the pipeline against a stubbed `overpass_fetch`, the API via FastAPI's TestClient with tmp-path DBs. Keep it that way — no live network calls in tests.
