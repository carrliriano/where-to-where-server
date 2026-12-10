#!/usr/bin/env python3
"""Where to Where — public server (Render free tier).

Endpoints:
  GET /health                 -> {"ok": true}
  GET /search?q=...           -> live TMDB search (any title)
  GET /providers/<type>/<id>  -> live TMDB watch providers, every country
  GET /catalog                -> pointer (catalog lives in the app build)

The TMDB API key comes from the TMDB_API_KEY environment variable,
set in the host's dashboard. It is never in this code or the repo.
"""
import json, os, sys, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://api.themoviedb.org/3"
KEY = os.environ.get("TMDB_API_KEY", "")
PORT = int(os.environ.get("PORT", "10000"))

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
                self._json({"ok": True, "service": "where-to-where", "key_set": bool(KEY)})
            elif parsed.path == "/search":
                q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                if not q:
                    self._json({"error": "q is required"}, 400)
                    return
                data = tmdb("/search/multi", {"query": q, "include_adult": "false"})
                results = [slim(r) for r in data.get("results", [])
                           if r.get("media_type") in ("movie", "tv")]
                self._json({"query": q, "results": results})
            elif len(parts) == 3 and parts[0] == "providers" and parts[1] in ("movie", "tv"):
                data = tmdb(f"/{parts[1]}/{parts[2]}/watch/providers")
                regions = {}
                for region, offers in data.get("results", {}).items():
                    entry = {k: [p["provider_name"] for p in offers.get(k, [])]
                             for k in ("flatrate", "free", "rent", "buy", "ads") if offers.get(k)}
                    if entry:
                        regions[region] = entry
                self._json({"id": int(parts[2]), "type": parts[1], "regions": regions})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"error": str(e)}, 502)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
