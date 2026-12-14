#!/usr/bin/env python3
"""Where to Where — public server (Render free tier).

Endpoints:
  GET /health                   -> {"ok": true, ...}
  GET /search?q=...             -> live TMDB search (any title)
  GET /person?q=...             -> titles by actor / director (TMDB person credits)
  GET /providers/<type>/<id>    -> live TMDB watch providers, every country
  GET /crosscheck/<type>/<id>   -> Streaming Availability (Movie of the Night)
                                   for the same title, slimmed, so the app can
                                   merge it with the TMDB table and flag where
                                   the two sources disagree
  GET /catalog                  -> pointer (catalog lives in the app build)

Keys come from environment variables set in the host's dashboard.
They are never in this code or the repo:
  TMDB_API_KEY   - TMDB (required for /search and /providers)
  MOTN_API_KEY   - Streaming Availability direct key (developers.movieofthenight.com)
  RAPIDAPI_KEY   - optional alternative: Streaming Availability via RapidAPI
Cross-check results are cached (memory + a JSON file) for days at a time
so the free MOTN quota (1,000 calls/month) is spent once per title,
not once per view.
"""
import json, os, sys, threading, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://api.themoviedb.org/3"
KEY = os.environ.get("TMDB_API_KEY", "")
MOTN_KEY = os.environ.get("MOTN_API_KEY", "")
RAPIDAPI_KEY = os.environ.get("RAPIDAPI_KEY", "")
PORT = int(os.environ.get("PORT", "10000"))

MOTN_DIRECT = "https://api.movieofthenight.com/v4"
MOTN_RAPID = "https://streaming-availability.p.rapidapi.com"

CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "xcheck_cache.json")
CACHE_TTL_FOUND = 7 * 24 * 3600      # a title MOTN lists: re-check weekly
CACHE_TTL_MISSING = 3 * 24 * 3600    # a title MOTN does not list: retry sooner
# Hard caps on the cache. The free instance has 512 MB and, kept warm,
# can run for weeks; an unbounded cache grew until Render force-restarted
# the service for exceeding its memory limit (Dec 13, 2026). A 500-entry
# count cap (added that day) was NOT enough: payloads run 20-100+ KB of
# JSON each, and as Python objects they weigh several times more, so 500
# entries could still fill the instance (second alert Dec 14). The binding
# limit is therefore a byte budget on the serialized payloads; the entry
# cap stays as a backstop. Expired entries are pruned on load and on
# every put, and the oldest entries are evicted first.
CACHE_MAX_ENTRIES = 500
CACHE_MAX_BYTES = 24 * 1024 * 1024  # total serialized payload budget
_cache_lock = threading.Lock()
_cache = None  # lazily loaded dict: "movie/238" -> {at, ttl, n, payload}
_last_write = 0.0  # last cache-file persist (debounced; see _cache_put)


def _entry_bytes(ent):
    n = ent.get("n")
    if n is None:
        n = len(json.dumps(ent.get("payload")).encode("utf-8"))
        ent["n"] = n
    return n


def _cache_prune(cache, now):
    """Drop expired entries, then evict oldest until within both caps."""
    for k in [k for k, e in cache.items()
              if now - e.get("at", 0) >= e.get("ttl", 0)]:
        del cache[k]
    total = sum(_entry_bytes(e) for e in cache.values())
    for k in sorted(cache, key=lambda k: cache[k].get("at", 0)):
        if len(cache) <= CACHE_MAX_ENTRIES and total <= CACHE_MAX_BYTES:
            break
        total -= _entry_bytes(cache[k])
        del cache[k]


def _cache_load():
    global _cache
    if _cache is None:
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                _cache = json.load(f)
        except Exception:
            _cache = {}
        _cache_prune(_cache, time.time())
    return _cache


def _cache_get(key):
    with _cache_lock:
        ent = _cache_load().get(key)
        if ent and time.time() - ent.get("at", 0) < ent.get("ttl", 0):
            return ent["payload"]
    return None


def _cache_put(key, payload, ttl):
    global _last_write
    with _cache_lock:
        cache = _cache_load()
        ent = {"at": time.time(), "ttl": ttl, "payload": payload}
        ent["n"] = len(json.dumps(payload).encode("utf-8"))
        cache[key] = ent
        _cache_prune(cache, time.time())
        # Persist at most once a minute: dumping the whole cache on every
        # put made each crosscheck pay a full serialization of everything
        # cached so far. On Render the file is wiped at restart anyway.
        now = time.time()
        if now - _last_write >= 60:
            _last_write = now
            try:
                with open(CACHE_FILE, "w", encoding="utf-8") as f:
                    json.dump(cache, f)
            except Exception:
                pass  # ephemeral filesystem: the in-memory copy still helps


def tmdb(path, params=None):
    url = BASE + path + "?api_key=" + urllib.parse.quote(KEY)
    if params:
        url += "&" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def slim(r, media_type=None):
    return {
        "id": r.get("id"),
        "media_type": r.get("media_type") or media_type,
        "title": r.get("title") or r.get("name"),
        "year": (r.get("release_date") or r.get("first_air_date") or "")[:4],
        "rating": r.get("vote_average"),
        "overview": (r.get("overview") or "")[:400],
        "poster": ("https://image.tmdb.org/t/p/w342" + r["poster_path"]) if r.get("poster_path") else None,
    }


def motn_configured():
    return bool(MOTN_KEY or RAPIDAPI_KEY)


def motn_get_show(imdb_id):
    """One Streaming Availability lookup. Returns the raw show dict,
    None when MOTN has no such title (404), and raises on other errors."""
    if MOTN_KEY:
        url = MOTN_DIRECT + "/shows/" + urllib.parse.quote(imdb_id, safe="")
        headers = {"X-API-Key": MOTN_KEY, "Accept": "application/json"}
    else:
        url = MOTN_RAPID + "/shows/" + urllib.parse.quote(imdb_id, safe="")
        headers = {"X-RapidAPI-Key": RAPIDAPI_KEY,
                   "X-RapidAPI-Host": "streaming-availability.p.rapidapi.com",
                   "Accept": "application/json"}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def slim_motn(show):
    """Reduce a MOTN show to what the app merges: per country (upper-case
    code), the list of options with service, way, deep link and price."""
    out = {"title": show.get("title"), "year": show.get("releaseYear")}
    options = {}
    for cc, lst in (show.get("streamingOptions") or {}).items():
        arr = []
        for o in lst or []:
            svc = o.get("service") or {}
            price = o.get("price") or {}
            entry = {
                "service": svc.get("name"),
                "service_id": svc.get("id"),
                "type": o.get("type"),
                "link": o.get("link"),
                "quality": o.get("quality"),
                "price": ({"amount": price.get("amount"),
                           "currency": price.get("currency"),
                           "formatted": price.get("formatted")} if price else None),
                "expiresSoon": bool(o.get("expiresSoon")),
            }
            if o.get("addon"):
                entry["addon"] = (o.get("addon") or {}).get("name")
            if entry["service"] or entry.get("addon"):
                arr.append(entry)
        if arr:
            options[cc.upper()] = arr
    out["options"] = options
    return out


def crosscheck(media_type, tmdb_id):
    """Build the /crosscheck payload for one title (cached)."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = {"id": int(tmdb_id), "type": media_type}
    if not motn_configured():
        return {**base, "configured": False, "motn": None}
    cache_key = media_type + "/" + str(tmdb_id)
    hit = _cache_get(cache_key)
    if hit is not None:
        return {**hit, "cached": True}
    payload = {**base, "configured": True, "motn": None, "fetched_at": now}
    try:
        ext = tmdb("/" + media_type + "/" + str(tmdb_id) + "/external_ids")
        imdb_id = ext.get("imdb_id")
    except Exception:
        imdb_id = None
    if not imdb_id:
        payload["reason"] = "no-imdb-id"
        _cache_put(cache_key, payload, CACHE_TTL_MISSING)
        return payload
    try:
        show = motn_get_show(imdb_id)
    except Exception as e:
        # Quota, bad key, MOTN outage: report it, never cache it, so the
        # next open retries instead of pinning a failure for days.
        return {**base, "configured": True, "motn": None,
                "reason": "error", "error": str(e)[:200], "fetched_at": now}
    if show is None:
        payload["reason"] = "not-listed"
        _cache_put(cache_key, payload, CACHE_TTL_MISSING)
        return payload
    payload["motn"] = slim_motn(show)
    _cache_put(cache_key, payload, CACHE_TTL_FOUND)
    return payload


def person_search(q):
    """Titles for a person: acting credits plus directing credits.

    Cached like the crosscheck (same byte-bounded cache), 3 days.
    Each result is a slim title plus "role" ("cast" | "director")
    and "person" (the matched name), so the client can group by
    person and label the role.
    """
    key = "person2/" + " ".join(q.lower().split())
    hit = _cache_get(key)
    if hit is not None:
        out = dict(hit)
        out["cached"] = True
        return out
    data = tmdb("/search/person", {"query": q})
    people, results, seen = [], [], set()
    unique_people, seen_people = [], set()
    for x in data.get("results", []):
        # TMDB's person search can repeat the same person; dedupe by id.
        if x.get("id") and x["id"] not in seen_people:
            seen_people.add(x["id"])
            unique_people.append(x)
    # TMDB also carries duplicate person records (same name, different
    # id, no credits). Rank by popularity so the real record leads, and
    # list only people who actually contribute titles.
    unique_people.sort(key=lambda x: -(x.get("popularity") or 0))
    for p in unique_people:
        if len(people) >= 3:
            break
        cred = tmdb("/person/%d/combined_credits" % p["id"])
        credits = {}
        for c in cred.get("cast", []):
            # Skip talk-show / red-carpet "Self" appearances: they swamp
            # an actor's real filmography in popularity order.
            ch = (c.get("character") or "").strip().lower()
            if ch in ("self", "himself", "herself") or ch.startswith(("self ", "self -", "himself ", "herself ")):
                continue
            credits[(c.get("media_type"), c.get("id"))] = ("cast", c)
        for c in cred.get("crew", []):
            if c.get("job") == "Director":
                credits[(c.get("media_type"), c.get("id"))] = ("director", c)
        mine = []
        for (mt, tid), (role, c) in credits.items():
            if mt not in ("movie", "tv") or not tid or (mt, tid) in seen:
                continue
            seen.add((mt, tid))
            item = slim(c, mt)
            item["role"] = role
            item["person"] = p.get("name")
            item["person_id"] = p["id"]
            item["_pop"] = c.get("popularity") or 0
            mine.append(item)
        if mine:
            people.append({
                "id": p["id"], "name": p.get("name"),
                "photo": ("https://image.tmdb.org/t/p/w185" + p["profile_path"])
                         if p.get("profile_path") else None,
            })
            results.extend(mine)
    results.sort(key=lambda r: -r["_pop"])
    results = results[:24]
    for r in results:
        del r["_pop"]
    out = {"query": q, "people": people, "results": results}
    _cache_put(key, out, 3 * 24 * 3600)
    return out


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        try:
            if parsed.path == "/health":
                self._json({"ok": True, "service": "where-to-where",
                            "key_set": bool(KEY),
                            "motn_configured": motn_configured()})
            elif parsed.path == "/search":
                q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                if not q:
                    self._json({"error": "q is required"}, 400)
                    return
                data = tmdb("/search/multi", {"query": q, "include_adult": "false"})
                results = [slim(r) for r in data.get("results", [])
                           if r.get("media_type") in ("movie", "tv")]
                self._json({"query": q, "results": results})
            elif parsed.path == "/person":
                q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                if not q:
                    self._json({"error": "q is required"}, 400)
                    return
                self._json(person_search(q))
            elif len(parts) == 3 and parts[0] == "providers" and parts[1] in ("movie", "tv"):
                data = tmdb(f"/{parts[1]}/{parts[2]}/watch/providers")
                regions = {}
                for region, offers in data.get("results", {}).items():
                    entry = {k: [p["provider_name"] for p in offers.get(k, [])]
                             for k in ("flatrate", "free", "rent", "buy", "ads") if offers.get(k)}
                    if entry:
                        regions[region] = entry
                self._json({"id": int(parts[2]), "type": parts[1], "regions": regions})
            elif len(parts) == 3 and parts[0] == "crosscheck" and parts[1] in ("movie", "tv"):
                self._json(crosscheck(parts[1], parts[2]))
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"error": str(e)}, 502)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
