import logging
import time
import requests
from . import db

log = logging.getLogger(__name__)

NWS_BASE = "https://api.weather.gov"
NWS_HEADERS = {
    "User-Agent": "NationalCampForecastBureau/1.0 (travel.henzi.org; john.lamar@gmail.com)",
    "Accept": "application/geo+json",
}
NWS_HOURLY_CAP = 1000   # self-imposed; NWS has no hard published limit
REQUEST_DELAY  = 0.1    # seconds between calls — polite to NWS

# Module-level cache for grid URLs used by the YAML/legacy path only.
# Avoids re-hitting the points endpoint for the three horizon passes the
# scheduler makes each cycle.  Persisted across the process lifetime;
# DB caches the same URLs across restarts.
_points_cache: dict = {}


# ── PUBLIC API (signatures unchanged from open-meteo version) ─────────────────

def is_rate_limited():
    return db.api_call_count('nws', window_seconds=3600) >= NWS_HOURLY_CAP


def cache_last_updated():
    return db.cache_last_updated()


def cache_invalidate():
    db.cache_invalidate()


def refresh_campground_forecasts(horizon=10):
    """Scheduler path: refresh all campgrounds that have been previously fetched."""
    campgrounds = db.get_campgrounds_with_forecasts()
    if not campgrounds:
        log.info('No previously-fetched campgrounds — skipping scheduler refresh')
        return

    ok = fail = 0
    for camp in campgrounds:
        if _at_cap():
            log.warning('NWS hourly cap reached — pausing refresh at %d/%d', ok + fail, len(campgrounds))
            break
        try:
            if _fetch_and_store_one(camp, horizon):
                ok += 1
            else:
                fail += 1
        except Exception as exc:
            log.error('Forecast failed for %s: %s', camp['name'], exc)
            fail += 1

    log.info('Forecast refresh complete — %d ok, %d failed', ok, fail)


def refresh_forecasts_for(campgrounds, horizon=10):
    """On-demand path: called from routes.py background thread for stale camps."""
    if _at_cap():
        log.warning('NWS hourly cap reached — skipping on-demand fetch')
        return

    ok = fail = 0
    for camp in campgrounds:
        try:
            if _fetch_and_store_one(camp, horizon):
                ok += 1
            else:
                fail += 1
        except Exception as exc:
            log.error('On-demand fetch failed for %s: %s', camp['name'], exc)
            fail += 1

    log.info('On-demand fetch complete — %d ok, %d failed out of %d', ok, fail, len(campgrounds))


def fetch_forecasts(destinations, horizon=7, force=False):
    """Legacy path for curated YAML destinations. Returns {name: [day_dicts]}."""
    if not force:
        cached = db.cache_get(horizon)
        if cached is not None:
            return cached

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _fetch_one(dest):
        lat, lon = dest['lat'], dest['lon']
        key = (round(lat, 4), round(lon, 4))
        grid_url = _points_cache.get(key)
        if not grid_url:
            grid_url = _nws_points(lat, lon)
            if not grid_url:
                return dest['name'], None
            _points_cache[key] = grid_url
        raw = _nws_forecast(grid_url, horizon)
        if raw is None:
            _points_cache.pop(key, None)
            return dest['name'], None
        return dest['name'], [
            {
                'date':        d['date'],
                'temp_max':    d['temp_max'],
                'precip_prob': d['precip_prob'],
                'emoji':       wmo_to_emoji(d['weathercode']),
                'label':       wmo_to_label(d['weathercode']),
                'icy':         is_winter_hazard(d['weathercode']),
            }
            for d in raw
        ]

    results = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {pool.submit(_fetch_one, dest): dest for dest in destinations}
        for future in as_completed(futures):
            name, days = future.result()
            if days is not None:
                results[name] = days

    db.cache_set(horizon, results)
    return results


# ── NWS FETCH INTERNALS ───────────────────────────────────────────────────────

def _at_cap():
    return db.api_call_count('nws', window_seconds=3600) >= NWS_HOURLY_CAP


def _fetch_and_store_one(camp, horizon):
    """Fetch NWS forecast for one campground and write to DB. Returns True on success."""
    grid_url = db.get_nws_grid_url(camp['id'])

    if not grid_url:
        time.sleep(REQUEST_DELAY)
        grid_url = _nws_points(camp['lat'], camp['lon'])
        if not grid_url:
            return False
        db.update_nws_grid_url(camp['id'], grid_url)

    time.sleep(REQUEST_DELAY)
    days = _nws_forecast(grid_url, horizon)
    if days is None:
        # Grid URL may have changed (NWS occasionally restructures offices);
        # clear the cached URL so next attempt does a fresh points lookup.
        db.update_nws_grid_url(camp['id'], None)
        return False

    db.upsert_forecasts(camp['id'], days)
    return True


def _nws_points(lat, lon):
    """Call /points to get the gridpoint forecast URL. Returns URL string or None."""
    url = f"{NWS_BASE}/points/{round(lat, 4)},{round(lon, 4)}"
    try:
        db.log_api_call('nws')
        resp = requests.get(url, headers=NWS_HEADERS, timeout=15)
        resp.raise_for_status()
        return resp.json()['properties']['forecast']
    except Exception as exc:
        log.warning('NWS points lookup failed (%.4f, %.4f): %s', lat, lon, exc)
        return None


def _nws_forecast(grid_url, horizon):
    """Fetch daily forecast from a gridpoint URL. Returns list of day dicts or None."""
    try:
        db.log_api_call('nws')
        resp = requests.get(grid_url, headers=NWS_HEADERS, timeout=15)
        resp.raise_for_status()
        periods = resp.json()['properties']['periods']
        return _periods_to_days(periods, horizon)
    except Exception as exc:
        log.warning('NWS forecast fetch failed (%s): %s', grid_url, exc)
        return None


def _periods_to_days(periods, horizon):
    """
    Convert NWS 12-hour periods to daily day dicts compatible with our DB schema.

    NWS returns alternating day/night periods.  We take:
      temp_max  — max temperature across all periods on that date
      precip_prob — max probabilityOfPrecipitation across all periods
      weathercode — mapped from daytime shortForecast; fallback to night
    """
    from collections import defaultdict
    days = defaultdict(lambda: {'temp_max': None, 'precip_prob': 0, 'short': None})

    for p in periods:
        date = p['startTime'][:10]  # YYYY-MM-DD
        temp  = p.get('temperature')
        precip = (p.get('probabilityOfPrecipitation') or {}).get('value') or 0
        is_day = p.get('isDaytime', True)

        d = days[date]
        if temp is not None and (d['temp_max'] is None or temp > d['temp_max']):
            d['temp_max'] = temp
        if precip > d['precip_prob']:
            d['precip_prob'] = precip
        if is_day and d['short'] is None:
            d['short'] = p.get('shortForecast', '')

    result = []
    for date in sorted(days.keys())[:horizon]:
        d = days[date]
        result.append({
            'date':        date,
            'temp_max':    d['temp_max'] if d['temp_max'] is not None else 70,
            'precip_prob': int(d['precip_prob'] or 0),
            'weathercode': _short_to_wmo(d['short'] or ''),
        })
    return result


def _short_to_wmo(short):
    """Map NWS shortForecast text to the nearest WMO weather code."""
    s = short.lower()
    if 'thunderstorm' in s or 't-storm' in s:       return 95
    if 'snow shower' in s:                           return 85
    if 'heavy snow' in s:                            return 75
    if 'snow' in s or 'blizzard' in s:               return 73
    if 'sleet' in s or 'freezing rain' in s:         return 67
    if 'heavy rain' in s:                            return 65
    if 'rain shower' in s or 'shower' in s:          return 80
    if 'rain' in s or 'drizzle' in s:                return 61
    if 'fog' in s or 'mist' in s:                    return 45
    if 'mostly cloudy' in s or 'overcast' in s:      return 3
    if 'partly cloudy' in s or 'partly sunny' in s:  return 2
    if 'mostly clear' in s or 'mostly sunny' in s:   return 1
    if 'clear' in s or 'sunny' in s:                 return 0
    return 2


# ── WMO CODE HELPERS (unchanged — still used for DB reads & YAML path) ────────

WMO_CODES = {
    0:  ("Clear sky",                   "☀️"),
    1:  ("Mainly clear",                "🌤️"),
    2:  ("Partly cloudy",               "⛅"),
    3:  ("Overcast",                    "☁️"),
    45: ("Fog",                         "🌫️"),
    48: ("Icy fog",                     "🌫️"),
    51: ("Light drizzle",               "🌦️"),
    53: ("Drizzle",                     "🌦️"),
    55: ("Heavy drizzle",               "🌧️"),
    61: ("Light rain",                  "🌧️"),
    63: ("Rain",                        "🌧️"),
    65: ("Heavy rain",                  "🌧️"),
    67: ("Freezing rain",               "🌧️"),
    71: ("Light snow",                  "🌨️"),
    73: ("Snow",                        "❄️"),
    75: ("Heavy snow",                  "❄️"),
    77: ("Snow grains",                 "❄️"),
    80: ("Light showers",               "🌦️"),
    81: ("Showers",                     "🌧️"),
    82: ("Violent showers",             "⛈️"),
    85: ("Snow showers",                "🌨️"),
    86: ("Heavy snow showers",          "❄️"),
    95: ("Thunderstorm",                "⛈️"),
    96: ("Thunderstorm w/ hail",        "⛈️"),
    99: ("Thunderstorm w/ heavy hail",  "⛈️"),
}


def wmo_to_emoji(code):
    entry = WMO_CODES.get(code)
    return entry[1] if entry else "🌡️"


def wmo_to_label(code):
    entry = WMO_CODES.get(code)
    return entry[0] if entry else "Unknown"


# Snow, sleet, freezing rain and icy fog: days when roads and campsites get
# slick.  Used to flag days and to dock the trip score in winter.
WINTER_HAZARD_CODES = {48, 56, 57, 66, 67, 71, 73, 75, 77, 85, 86}


def is_winter_hazard(code):
    return code in WINTER_HAZARD_CODES


# ── COMPUTATION (unchanged) ───────────────────────────────────────────────────

def calc_dry_window(precip_probs, threshold):
    count = 0
    for p in precip_probs:
        if p is not None and p <= threshold:
            count += 1
        else:
            break
    return count


COLD_FLOOR_DEFAULT = 35   # °F; daily highs below this dock the score
ICY_PENALTY = 20          # points per snow/ice day, before day weighting


def calc_trip_score(days, departure_idx, threshold, temp_threshold=82,
                    cold_floor=COLD_FLOOR_DEFAULT):
    window = days[departure_idx: departure_idx + 3]
    if not window:
        return None, True

    d0 = window[0]["precip_prob"] if len(window) > 0 else 0
    d1 = window[1]["precip_prob"] if len(window) > 1 else 0
    d2 = window[2]["precip_prob"] if len(window) > 2 else 0

    if d0 > threshold:
        return None, True

    rain_penalty = d0 * 0.50 + d1 * 0.35 + d2 * 0.15
    weights = [0.50, 0.35, 0.15]
    heat_penalty = sum(
        max(0, day["temp_max"] - temp_threshold) * weights[j] * 1.2
        for j, day in enumerate(window[:3])
    )
    cold_penalty = sum(
        max(0, cold_floor - day["temp_max"]) * weights[j] * 1.2
        for j, day in enumerate(window[:3])
    )
    icy_penalty = sum(
        ICY_PENALTY * weights[j]
        for j, day in enumerate(window[:3]) if day.get("icy")
    )
    score = max(0, round(100 - rain_penalty - heat_penalty - cold_penalty - icy_penalty, 1))
    return score, False


def build_grid_from_db(campgrounds, db_forecasts, threshold=30):
    rows = []
    for camp in campgrounds:
        raw_days = db_forecasts.get(camp['id'], [])
        days = [
            {
                'date':        d['date'],
                'temp_max':    d['temp_max'],
                'precip_prob': d['precip_prob'],
                'emoji':       wmo_to_emoji(d.get('weathercode', 0)),
                'label':       wmo_to_label(d.get('weathercode', 0)),
                'icy':         is_winter_hazard(d.get('weathercode', 0)),
            }
            for d in raw_days
        ]
        precip_probs = [d['precip_prob'] for d in days]
        dry_window = calc_dry_window(precip_probs, threshold)
        rows.append({
            'name':        camp['name'],
            'direction':   camp.get('direction', ''),
            'distance_mi': camp.get('distance_mi'),
            'dry_window':  dry_window,
            'days':        days,
        })
    rows.sort(key=lambda r: r['dry_window'], reverse=True)
    return rows


def build_grid(destinations, horizon=7, threshold=30, force=False):
    forecasts = fetch_forecasts(destinations, horizon, force=force)
    rows = []
    for dest in destinations:
        name = dest["name"]
        days = forecasts.get(name, [])
        precip_probs = [d["precip_prob"] for d in days]
        dry_window = calc_dry_window(precip_probs, threshold)
        rows.append({
            "name":      name,
            "direction": dest["direction"],
            "dry_window": dry_window,
            "days":      days,
        })
    rows.sort(key=lambda r: r["dry_window"], reverse=True)
    return rows


def build_top3(rows, departure_day, threshold, temp_threshold=82,
               cold_floor=COLD_FLOOR_DEFAULT):
    departure_idx = departure_day - 1
    scored = []
    for row in rows:
        score, filtered = calc_trip_score(row["days"], departure_idx, threshold,
                                          temp_threshold, cold_floor)
        if filtered:
            continue
        scored.append({
            "name":         row["name"],
            "direction":    row["direction"],
            "score":        score,
            "dry_window":   row["dry_window"],
            "departure_day": departure_day,
            "days":         row["days"],
        })
    scored.sort(key=lambda r: (r["score"], r["dry_window"]), reverse=True)
    return scored[:3]
