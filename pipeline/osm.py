from __future__ import annotations

import re
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

from .config import (OVERPASS_BACKOFF_S, OVERPASS_MAX_DATA_AGE_H,
                     OVERPASS_MIN_INTERVAL_S, OVERPASS_QL,
                     OVERPASS_RATE_LIMIT_WAIT_S, OVERPASS_RETRIES,
                     OVERPASS_SLOT_WAIT_MAX_S, OVERPASS_STATUS_HOSTS, OVERPASS_TRIP_AFTER,
                     OVERPASS_TRIP_COOLDOWN_S, OVERPASS_TRIP_MAX_S,
                     OVERPASS_URLS, SKIP_BRANDS, USER_AGENT)
from .models import BrandEdge, Venue

# Transient responses worth retrying: rate limiting (429) and gateway/overload
# (5xx). A 406 is a ban on our user agent and rests the host instead. Anything
# else (e.g. 400 for a bad query) is our fault and no mirror will fix it.
_RETRY_STATUS = {429, 500, 502, 503, 504}



def _coords(el):
    if "lat" in el and "lon" in el:
        return el["lat"], el["lon"]
    c = el.get("center")
    return (c["lat"], c["lon"]) if c else (None, None)


def _address(tags):
    # A village address carries addr:place instead of a street, often without a city.
    place = tags.get("addr:place")
    street = tags.get("addr:street")
    line1 = " ".join(p for p in (street or place, tags.get("addr:housenumber")) if p)
    # A bare place (no street, no number) is already line 1; repeating it as the town helps nobody.
    town = tags.get("addr:city") or (place if street or tags.get("addr:housenumber") else None)
    line2 = " ".join(p for p in (tags.get("addr:postcode"), town) if p)
    return ", ".join(p for p in (line1, line2) if p) or None


def _brands_from_tags(tags):
    raw = tags.get("brewery")
    if not raw:
        return []
    # ';' is the OSM list separator, but mappers use ',' too
    # ("Dithmarscher,Holsten, Flensburger" is one real tag).
    return [p.strip() for p in re.split(r"[;,]", raw)
            if p.strip().lower() not in SKIP_BRANDS]


def parse_overpass(data):
    venues, edges = [], []
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        name = tags.get("name")
        if not name:
            continue
        lat, lon = _coords(el)
        if lat is None:
            continue
        osm_id = f"{el['type']}/{el['id']}"
        venues.append(Venue(osm_id, name, lat, lon, _address(tags),
                            tags.get("website") or tags.get("contact:website"),
                            tags.get("opening_hours")))
        for brand in _brands_from_tags(tags):
            edges.append(BrandEdge(osm_id, brand, "osm"))
    return venues, edges


def slot_wait_s(url: str, get=None) -> float:
    """Seconds until this host will accept a query from our IP, per its
    /api/status page ("2 slots available now." or "Slot available after: ...,
    in 37 seconds."). Waiting for the announced moment is both quicker and
    politer than colliding with the limit and being told off with a 429. Hosts
    without that page (the mirrors) and any failure to read it answer 0 — the
    fetch then simply tries."""
    host = url.split("/")[2] if "//" in url else ""
    if host not in OVERPASS_STATUS_HOSTS:
        return 0
    try:
        resp = (get or httpx.get)(f"https://{host}/api/status",
                                  headers={"User-Agent": USER_AGENT}, timeout=15)
        text = resp.text
    except httpx.HTTPError:
        return 0
    if re.search(r"[1-9]\d* slots? available now", text):
        return 0
    waits = [int(x) for x in re.findall(r"in (\d+) seconds", text)]
    return min(min(waits) + 1, OVERPASS_SLOT_WAIT_MAX_S) if waits else 0


class StaleMirror(httpx.RequestError):
    """The mirror answered from a database older than OVERPASS_MAX_DATA_AGE_H.
    Its data is complete and well-formed — just from another season."""


class OverpassRemark(httpx.RequestError):
    """The server gave up mid-query and said so in a `remark` — the elements it
    did return are a fragment, not the answer."""


def check_fresh(data: dict, url: str, now: datetime | None = None,
                max_age_h: float | None = None) -> None:
    ts = (data.get("osm3s") or {}).get("timestamp_osm_base")
    if not ts:
        return  # not every frontend reports it; absence is not evidence
    base = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    max_age_h = OVERPASS_MAX_DATA_AGE_H if max_age_h is None else max_age_h
    age = (now or datetime.now(timezone.utc)) - base
    if age > timedelta(hours=max_age_h):
        raise StaleMirror(f"{url}: database is {age.days} days old ({ts})")


# --- Circuit breaker ---------------------------------------------------------
# Per host: when it may be contacted again (time.monotonic()), how many
# queries in a row exhausted their retries on it, the earliest time it gets the
# next query (pacing; success does not clear it), and how many times in a row
# it has been rested — the cool-down doubles with the latter. A resting host
# is skipped without a single packet; when every configured host is resting,
# fetch_overpass raises OverpassUnavailable at once and the caller can wait
# breaker_wait_s() instead of failing tile after tile in milliseconds. See
# config.OVERPASS_TRIP_* for the numbers and the night that earned them.
_breaker: dict[str, dict] = {}


class OverpassUnavailable(httpx.RequestError):
    """Every configured host is resting after failures; nothing was contacted."""

    def __init__(self, message: str):
        super().__init__(message, request=httpx.Request("GET", "https://overpass"))


def _host(url: str) -> str:
    return url.split("/")[2] if "//" in url else url


def _state(url: str) -> dict:
    return _breaker.setdefault(_host(url), {"until": 0.0, "strikes": 0, "trips": 0, "next": 0.0})


def is_tripped(url: str, now: float | None = None) -> bool:
    return (time.monotonic() if now is None else now) < _state(url)["until"]


def breaker_wait_s(urls=None, now: float | None = None) -> float:
    """Seconds until the first of `urls` may be contacted again — 0 when any
    of them may be contacted now."""
    now = time.monotonic() if now is None else now
    waits = [max(0.0, _state(u)["until"] - now) for u in (urls or OVERPASS_URLS)]
    return min(waits) if waits else 0.0


def reset_breaker() -> None:
    _breaker.clear()


def _trip(url: str, why: str, now: float | None = None) -> None:
    st = _state(url)
    st["trips"] += 1
    st["strikes"] = 0
    rest = min(OVERPASS_TRIP_COOLDOWN_S * 2 ** (st["trips"] - 1), OVERPASS_TRIP_MAX_S)
    st["until"] = (time.monotonic() if now is None else now) + rest
    print(f"  WARN {url}: resting it for {rest / 60:.0f} min ({why})", file=sys.stderr)


def _strike(url: str, exc: Exception | None) -> None:
    st = _state(url)
    st["strikes"] += 1
    if st["strikes"] >= OVERPASS_TRIP_AFTER:
        _trip(url, f"{st['strikes']} queries in a row failed, last: {_short(exc)}")


def _recover(url: str) -> None:
    st = _state(url)
    st["strikes"] = st["trips"] = 0


def read_timeout_s(ql: str) -> float:
    """Overpass sends nothing until the query is done, so the client must wait as
    long as the query's own [timeout:N] budget (plus slack), else it hangs up on
    an answer that was coming. 120 s when the QL names no budget."""
    m = re.search(r"\[timeout:(\d+)\]", ql)
    return int(m.group(1)) + 30 if m else 120


def _fetch_once(url: str, ql: str) -> dict:
    resp = httpx.get(url, params={"data": ql}, headers={"User-Agent": USER_AGENT},
                     timeout=httpx.Timeout(read_timeout_s(ql), connect=15))
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as exc:
        # An overloaded mirror answers HTTP 200 with an HTML/XML error page.
        raise httpx.DecodingError(f"{url}: answer is not JSON",
                                  request=resp.request) from exc
    # A query that blows its [timeout:...] budget still answers HTTP 200 — with
    # whatever elements it got around to computing and a remark admitting it.
    # Writing that through would silently hole the map.
    remark = data.get("remark") or ""
    if "timed out" in remark or "error" in remark.lower():
        raise OverpassRemark(f"overpass remark: {remark[:160]}")
    check_fresh(data, url)
    return data


def fetch_overpass(ql: str = OVERPASS_QL, urls=None, retries=None, backoff=None) -> dict:
    """Fetch from Overpass, trying each mirror in turn and retrying transient
    failures (429/5xx, timeouts, transport errors, non-JSON bodies) with
    exponential backoff, never querying a host sooner than its pacing allows.
    A 406 rests the host at once. A non-transient status (e.g. 400) raises at
    once — mirrors won't differ. A
    mirror answering from a stale database, or one that ran out of computation
    budget, is not retried but handed over to the next mirror. Only when every
    mirror is exhausted does the last error propagate."""
    urls = urls or OVERPASS_URLS
    retries = OVERPASS_RETRIES if retries is None else retries
    backoff = OVERPASS_BACKOFF_S if backoff is None else backoff
    if not urls:
        raise ValueError("no Overpass URLs configured")
    last_exc: Exception | None = None
    resting = 0
    for url in urls:
        if is_tripped(url):
            resting += 1
            continue
        for attempt in range(retries):
            st = _state(url)
            wait = max(slot_wait_s(url), st["next"] - time.monotonic())
            if wait > 0:
                time.sleep(wait)
            st["next"] = time.monotonic() + OVERPASS_MIN_INTERVAL_S
            try:
                data = _fetch_once(url, ql)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                last_exc = exc
                if status == 406:
                    # Banned by hand; carrying on gets the IP banned too.
                    _trip(url, _short(exc))
                    break
                if status not in _RETRY_STATUS:
                    raise
                if status == 429:
                    st["next"] = time.monotonic() + OVERPASS_RATE_LIMIT_WAIT_S
            except (StaleMirror, OverpassRemark) as exc:
                # Neither heals in five seconds: a frozen database will not
                # thaw, and a query that exhausted the server's budget will
                # exhaust it again. A less loaded mirror may manage both.
                print(f"  WARN {exc} — skipping mirror", file=sys.stderr)
                last_exc = exc
                break
            except httpx.ConnectError as exc:
                # The port never opened — refused, unreachable, no route: what
                # a firewall ban (or a dead host) looks like. It will not open
                # in five seconds either, and knocking three more times is
                # exactly what a ban is meant to discourage. Rest the host.
                last_exc = exc
                _trip(url, _short(exc))
                break
            except httpx.RequestError as exc:  # timeouts, resets, DNS, etc.
                last_exc = exc
            else:
                _recover(url)
                return data
            if attempt < retries - 1:
                time.sleep(backoff * (2 ** attempt))
        else:
            # Without this line the log only ever shows the *last* mirror's
            # excuse, and why the main instance failed is lost.
            print(f"  WARN {url}: gave up after {retries} attempts "
                  f"({_short(last_exc)})", file=sys.stderr)
            _strike(url, last_exc)
    if resting == len(urls):
        raise OverpassUnavailable(
            "every Overpass host is resting after failures, next one back in "
            f"{breaker_wait_s(urls) / 60:.0f} min")
    raise last_exc  # every mirror exhausted its retries


def _short(exc: Exception | None) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return str(exc).split(" for url:")[0][:120]
