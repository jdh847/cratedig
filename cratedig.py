#!/usr/bin/env python3
"""
CrateDig — sample-genealogy reader for your Apple Music library.

What it does, in one breath:
  read your local Apple Music library  ->  find which of your tracks sample
  older records  ->  trace each loop back to its source recording  ->  surface
  the source albums you DON'T already own, ranked by how many of your tracks
  descend from them.

It is a provenance graph, not a recommender. The recommendation falls out of
the graph; the hard part is the edges.

THE RED LINE (do not cross):
  Sample facts come ONLY from real sources -- the MusicBrainz "samples material"
  relationship (live, open, no key) and a hand-curated seed file where every
  entry carries a `verify_url`. No LLM is ever asked "what does X sample?".
  A model that confidently invents a lineage would poison the whole tool, so
  the fact path here contains zero inference. Prose is templated; facts are sourced.

Local-first: no Spotify, no API keys, no account. Reads what you actually own.
Stdlib only: nothing to pip install.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MB_BASE = "https://musicbrainz.org/ws/2"
MB_UA = "CrateDig/0.1 (https://github.com/; personal library tool)"

# A relationship type whose name contains any of these = a sampling edge.
SAMPLE_REL_HINTS = ("sample",)
STOPWORDS = {"the", "and", "feat", "featuring", "ft", "with", "a", "of"}


# --------------------------------------------------------------------------- #
# normalisation helpers
# --------------------------------------------------------------------------- #
def norm(s: str) -> str:
    """Lowercase, strip feat/brackets/punctuation, collapse whitespace."""
    # fold Latin accents (JAŸ-Z -> jay z); keep CJK and other scripts intact
    s = unicodedata.normalize("NFKD", s.lower())
    s = unicodedata.normalize("NFC", re.sub(r"[\u0300-\u036f]", "", s))
    s = re.sub(r"\(feat[^)]*\)|\[feat[^\]]*\]", " ", s)
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"[\W_]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def tokens(artist: str) -> set:
    """Significant word-tokens of an artist string, for loose matching."""
    return {t for t in norm(artist).split() if t and t not in STOPWORDS}


def clean_artist(name: str) -> str:
    """Strip '(Ft. …)' / '(Feat. …)' cruft down to the primary artist."""
    name = re.sub(r"\s*\((?:ft|feat|featuring)\.?[^)]*\)", "", name, flags=re.I)
    return name.strip(" -·")


def year_int(y) -> int | None:
    try:
        return int(str(y)[:4])
    except (TypeError, ValueError):
        return None


THIS_YEAR = __import__("datetime").date.today().year


# --------------------------------------------------------------------------- #
# step 1 — read the library (AppleScript)
# --------------------------------------------------------------------------- #
LIBRARY_APPLESCRIPT = r'''
tell application "Music"
    set out to ""
    repeat with t in (every track of library playlist 1)
        set ar to album artist of t
        if ar is "" then set ar to artist of t
        set out to out & ar & tab & (name of t) & linefeed
    end repeat
    return out
end tell
'''


def read_library() -> list:
    """Return a deduped list of (artist, track) tuples from Apple Music."""
    try:
        raw = subprocess.run(
            ["osascript", "-e", LIBRARY_APPLESCRIPT],
            capture_output=True, text=True, timeout=120,
        )
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Could not talk to Apple Music: {e}")
    if raw.returncode != 0:
        sys.exit(f"AppleScript error: {raw.stderr.strip()}")

    seen, out = set(), []
    for line in raw.stdout.splitlines():
        if "\t" not in line:
            continue
        artist, track = line.split("\t", 1)
        artist, track = artist.strip(), track.strip()
        if not track:
            continue
        key = (norm(artist), norm(track))
        if key in seen:
            continue
        seen.add(key)
        out.append((artist, track))
    return out


RECENT_APPLESCRIPT = r'''
tell application "Music"
    set pl to library playlist 1
    set aaL to (album artist of every track of pl)
    set arL to (artist of every track of pl)
    set nmL to (name of every track of pl)
    set albL to (album of every track of pl)
    set daL to (date added of every track of pl)
end tell
set nowd to (current date)
set out to ""
repeat with i from 1 to (count of nmL)
    set ar to item i of aaL
    if ar is "" then set ar to item i of arL
    set da to item i of daL
    if da is missing value then
        set secs to -2000000000
    else
        set secs to ((da - nowd) as integer)
    end if
    set out to out & (secs as text) & tab & ar & tab & (item i of nmL) & tab & (item i of albL) & linefeed
end repeat
return out
'''


def recent_targets(n_albums: int):
    """The tracks of the N most-recently-added albums. Returns (targets, albums)."""
    try:
        raw = subprocess.run(["osascript", "-e", RECENT_APPLESCRIPT],
                             capture_output=True, text=True, timeout=180)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Could not talk to Apple Music: {e}")
    if raw.returncode != 0:
        sys.exit(f"AppleScript error: {raw.stderr.strip()}")

    rows = []  # (secs, artist, track, album)
    for line in raw.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 4:
            continue
        try:
            secs = int(parts[0])
        except ValueError:
            continue
        rows.append((secs, parts[1].strip(), parts[2].strip(), parts[3].strip()))
    rows.sort(key=lambda r: r[0], reverse=True)  # most recent (closest to 0) first

    albums, targets = [], []
    album_keys = set()
    for secs, artist, track, album in rows:
        ak = norm(f"{artist} {album}")
        if ak not in album_keys:
            if len(album_keys) >= n_albums:
                continue
            album_keys.add(ak)
            albums.append((artist, album))
        targets.append((artist, track))
    return targets, albums


# --------------------------------------------------------------------------- #
# step 2 — find sample edges (curated seed + MusicBrainz)
# --------------------------------------------------------------------------- #
def load_seed() -> list:
    path = os.path.join(HERE, "seed_samples.json")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def edges_from_seed(library: list, seed: list) -> list:
    """Match curated seed entries against the user's actual tracks."""
    edges = []
    for artist, track in library:
        nt, at = norm(track), tokens(artist)
        for s in seed:
            if norm(s["consumer_track"]) == nt and at & tokens(s["consumer_artist"]):
                edges.append({
                    "consumer_artist": artist,
                    "consumer_track": track,
                    "source_artist": s["source_artist"],
                    "source_track": s["source_track"],
                    "source_album": s.get("source_album"),
                    "source_year": s.get("source_year"),
                    "provenance": s.get("provenance", "curated"),
                    "relation": "samples",
                    "verify_url": s.get("verify_url"),
                })
    return edges


def _mb_get(url: str, timeout: int = 8):
    req = urllib.request.Request(url, headers={"User-Agent": MB_UA,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def mb_lookup(artist: str, track: str) -> list:
    """Ask MusicBrainz what this recording samples. Real data, never inferred."""
    q = urllib.parse.quote(f'recording:"{track}" AND artist:"{artist}"')
    search = f"{MB_BASE}/recording/?query={q}&fmt=json&limit=1"
    try:
        hit = _mb_get(search)
        recs = hit.get("recordings") or []
        if not recs:
            return []
        mbid = recs[0]["id"]
        time.sleep(1.1)  # MusicBrainz asks for <=1 req/sec
        detail = _mb_get(f"{MB_BASE}/recording/{mbid}?inc=recording-rels&fmt=json")
    except Exception:  # noqa: BLE001  network off / rate limited -> skip quietly
        return []

    edges = []
    for rel in detail.get("relations", []):
        if not any(h in rel.get("type", "").lower() for h in SAMPLE_REL_HINTS):
            continue
        if rel.get("direction") == "backward":
            continue  # backward = something sampled US; we want what WE sampled
        tgt = rel.get("recording") or {}
        if not tgt:
            continue
        edges.append({
            "consumer_artist": artist,
            "consumer_track": track,
            "source_artist": "(see MusicBrainz)",
            "source_track": tgt.get("title", "?"),
            "source_album": None,
            "source_year": (tgt.get("first-release-date") or "")[:4] or None,
            "provenance": "musicbrainz",
            "relation": "samples",
            "verify_url": f"https://musicbrainz.org/recording/{tgt.get('id', '')}",
        })
    return edges


# --------------------------------------------------------------------------- #
# step 2b — Genius (primary engine): structured song_relationships, no token
#   Real, structured sample facts. Cached forever — an edge never changes, so
#   each lookup is paid once. Genius is hip-hop-native, so coverage is deep.
# --------------------------------------------------------------------------- #
GENIUS_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
CACHE_PATH = os.path.join(HERE, "genius_cache.json")


def load_cache() -> dict:
    if os.path.exists(CACHE_PATH):
        with open(CACHE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def save_cache(cache: dict) -> None:
    with open(CACHE_PATH, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False, indent=0)


def _genius_get(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers={"User-Agent": GENIUS_UA,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def same_song(artist: str, track: str, hit: dict) -> bool:
    """Is this search hit really the library track? Title equal, artist shared."""
    title = norm(hit.get("title") or "")
    names = hit.get("artist_names") or hit.get("primary_artist", {}).get("name", "")
    return bool(title) and title == norm(track) and bool(tokens(artist) & tokens(names))


def search_queries(artist: str, track: str) -> list:
    """Full string first, then lead artist + bare title: long "feat." queries
    often return only translation pages."""
    bare = re.sub(r"\s*[(\[](?:feat|ft|with)\b[^)\]]*[)\]]", "", track, flags=re.I)
    lead = re.split(r"\s*(?:&|,| x )\s*", artist)[0]
    return list(dict.fromkeys([f"{artist} {track}", f"{lead} {bare}", f"{bare} {lead}"]))


def genius_lookup(artist: str, track: str, cache: dict) -> list | None:
    """What this track samples/interpolates, from Genius. Sourced, not inferred.

    Returns None when the lookup itself failed; failures are never cached, so
    the next run retries them.
    """
    # v2: entries written before hits were verified are ignored
    ck = f"v2|{norm(artist)}|{norm(track)}"
    if ck in cache:
        return cache[ck]

    edges = []
    try:
        song = None
        for query in search_queries(artist, track):
            hits = _genius_get("https://genius.com/api/search/multi?q="
                               + urllib.parse.quote(query))
            song = next(
                (h["result"]
                 for sec in hits["response"]["sections"] if sec.get("type") == "song"
                 for h in sec.get("hits", []) if same_song(artist, track, h["result"])),
                None)
            if song:
                break
        if song:
            detail = _genius_get(
                f"https://genius.com/api/songs/{song['id']}?text_format=plain")
            for rel in detail["response"]["song"].get("song_relationships", []):
                rtype = rel.get("relationship_type")
                if rtype not in ("samples", "interpolates"):
                    continue
                for src in rel.get("songs", []):
                    edges.append({
                        "consumer_artist": artist,
                        "consumer_track": track,
                        "source_artist": clean_artist(src.get("artist_names") or src.get("primary_artist", {}).get("name", "?")),
                        "source_track": src.get("title", "?"),
                        "source_album": None,
                        "source_year": (src.get("release_date_for_display") or "")[-4:] or None,
                        "provenance": "genius",
                        "relation": rtype,
                        "verify_url": src.get("url") or song.get("url"),
                    })
    except Exception:  # noqa: BLE001  network / rate limit / shape change
        return None

    cache[ck] = edges  # a clean "no data" is cached; a failure above is not
    return edges


def dedup_edges(edges: list) -> list:
    seen, out = set(), []
    for e in edges:
        k = (norm(e["consumer_artist"]), norm(e["consumer_track"]),
             norm(e["source_artist"]), norm(e["source_track"]))
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
    return out


# --------------------------------------------------------------------------- #
# artwork — iTunes Search API (free, no key, cached). PURE PRESENTATION:
# album covers for the report. Never a fact source.
# --------------------------------------------------------------------------- #
ART_CACHE_PATH = os.path.join(HERE, "art_cache.json")


def load_art() -> dict:
    if os.path.exists(ART_CACHE_PATH):
        with open(ART_CACHE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def save_art(art: dict) -> None:
    with open(ART_CACHE_PATH, "w", encoding="utf-8") as fh:
        json.dump(art, fh, ensure_ascii=False, indent=0)


def art_term_rec(r: dict) -> str:
    alb = sorted(r["albums"])
    tail = alb[0][0] if alb else r["source_track"]
    return f"{r['source_artist']} {tail}".strip()


def art_term_edge(e: dict) -> str:
    tail = e.get("source_album") or e.get("source_track") or ""
    return f"{e['source_artist']} {tail}".strip()


def itunes_art(term: str, art: dict) -> str:
    key = norm(term)
    if key in art:
        return art[key]
    url = ""
    try:
        q = urllib.parse.quote(term)
        data = _genius_get(  # plain JSON GET; iTunes needs no key
            f"https://itunes.apple.com/search?term={q}&entity=album&limit=1")
        results = data.get("results") or []
        if results:
            url = (results[0].get("artworkUrl100", "")
                   .replace("100x100bb", "600x600bb"))
    except Exception:  # noqa: BLE001
        url = ""
    art[key] = url
    return url


# --------------------------------------------------------------------------- #
# step 3 — aggregate into recommendations
# --------------------------------------------------------------------------- #
def owns(library_titles: dict, artist: str, track: str) -> bool:
    """True only if this recording (same title, shared artist) is in the library."""
    wanted = tokens(artist)
    return any(wanted & have for have in library_titles.get(norm(track), []))


def title_index(library: list) -> dict:
    index = {}
    for artist, track in library:
        index.setdefault(norm(track), []).append(tokens(artist))
    return index


def recommend(edges: list, library: list) -> list:
    """Source recordings you don't own, ranked by convergence then crate-dig depth.

    Primary: how many of your tracks sample this same recording (convergence).
    Secondary: how old the source is (older = deeper dig = more interesting).
    """
    owned = title_index(library)
    by_src = {}
    for e in edges:
        artist, title = norm(e["source_artist"]), norm(e["source_track"])
        if not artist or not title or artist.startswith("see "):  # unresolved artist
            continue
        if owns(owned, e["source_artist"], e["source_track"]):
            continue
        slot = by_src.setdefault((artist, title), {
            "source_artist": e["source_artist"],
            "source_track": e["source_track"],
            "albums": set(),
            "year": None,
            "descendants": [],
        })
        if e["source_album"]:
            slot["albums"].add((e["source_album"], e["source_year"]))
        mine = f"{e['consumer_artist']} — {e['consumer_track']}"
        if mine not in slot["descendants"]:
            slot["descendants"].append(mine)
        yr = year_int(e["source_year"])
        if yr and (slot["year"] is None or yr < slot["year"]):
            slot["year"] = yr
    return sorted(
        by_src.values(),
        key=lambda x: (len(x["descendants"]), -(x["year"] or THIS_YEAR)),
        reverse=True,
    )


# --------------------------------------------------------------------------- #
# step 4 — render
# --------------------------------------------------------------------------- #
def print_report(library, edges, recs, mb_checked, mb_total, interp_n=0):
    seed_n = sum(1 for e in edges if e["provenance"] == "curated")
    mb_n = sum(1 for e in edges if e["provenance"] == "musicbrainz")
    gen_n = sum(1 for e in edges if e["provenance"] == "genius")
    print("\n" + "=" * 64)
    print("  CrateDig — sample genealogy of your Apple Music library")
    print("=" * 64)
    print(f"  Library         : {len(library)} unique tracks")
    print(f"  Sample edges    : {len(edges)}  "
          f"(genius {gen_n} · curated {seed_n} · musicbrainz {mb_n})")
    print(f"  Interpolations  : {interp_n} (contemporary references, set aside)")

    print("\n  GENEALOGY (receipts) " + "-" * 41)
    if not edges:
        print("  no traced samples yet — widen the seed or enable --musicbrainz")
    for e in edges:
        yr = f" ({e['source_year']})" if e["source_year"] else ""
        print(f"\n  your  : {e['consumer_artist']} — {e['consumer_track']}")
        print(f"    ↳ samples  {e['source_artist']} — {e['source_track']}{yr}"
              f"   [{e['provenance']}]")
        if e["verify_url"]:
            print(f"      verify: {e['verify_url']}")

    print("\n\n  SOURCE RECORDINGS YOU DON'T OWN " + "-" * 30)
    if not recs:
        print("  (nothing to recommend from traced edges yet)")
    for r in recs:
        alb = sorted(r["albums"])
        album_str = f"  [{alb[0][0]}]" if alb else ""
        ay = alb[0][1] if alb and alb[0][1] else r["year"]
        ys = f" ({ay})" if ay else ""
        print(f"\n  ◆ {r['source_artist']} — {r['source_track']}{ys}{album_str}")
        print(f"     {len(r['descendants'])} track(s) in your library sample it:")
        for d in r["descendants"]:
            print(f"       · {d}")
    print()


def write_html(library, edges, recs, path, interp_n=0, art=None):
    art = art or {}

    def esc(x):
        return html.escape(str(x if x is not None else ""))

    def _grad(seed):  # deterministic gradient for art-less tiles
        h1 = (sum(ord(c) for c in seed) * 7) % 360
        h2 = (h1 + 48) % 360
        return f"linear-gradient(135deg,hsl({h1} 42% 32%),hsl({h2} 38% 18%))"

    def tile(term, label, cls):
        u = art.get(norm(term), "")
        if u:
            return f'<img class="{cls}" src="{esc(u)}" alt="{esc(label)}" loading="lazy">'
        init = esc((label or "?").strip()[:1].upper())
        return (f'<div class="{cls} ph" style="background:{_grad(label or term)}">'
                f'{init}</div>')

    # --- recommendation cards (album-cover grid) ---
    cards = []
    for r in recs:
        alb = sorted(r["albums"])
        title = r["source_track"]
        yr = f" · {esc(alb[0][1])}" if alb and alb[0][1] else (
            f" · {esc(r['year'])}" if r.get("year") else "")
        term = art_term_rec(r)
        n = len(r["descendants"])
        href = ("https://music.apple.com/search?term="
                + urllib.parse.quote(f"{r['source_artist']} {title}"))
        cards.append(f"""
        <a class="card" href="{href}" target="_blank" rel="noopener">
          {tile(term, r['source_artist'], 'cover')}
          <div class="c-title">{esc(title)}</div>
          <div class="c-artist">{esc(r['source_artist'])}{yr}</div>
          <div class="c-badge">{n} in your library</div>
        </a>""")

    # --- genealogy rows (track list) ---
    rows = []
    for e in edges:
        yr = f'<span class="r-yr">{esc(e["source_year"])}</span>' if e["source_year"] else ""
        v = (f'<a class="verify" href="{esc(e["verify_url"])}" target="_blank" rel="noopener">verify</a>'
             if e["verify_url"] else "")
        term = art_term_edge(e)
        rows.append(f"""
        <div class="row">
          {tile(term, e['source_artist'], 'thumb')}
          <div class="r-meta">
            <div class="r-from">{esc(e['consumer_artist'])} — {esc(e['consumer_track'])}</div>
            <div class="r-to">{esc(e['source_artist'])} — <b>{esc(e['source_track'])}</b> {yr}</div>
          </div>
          <div class="r-right"><span class="pill {esc(e['provenance'])}">{esc(e['provenance'])}</span>{v}</div>
        </div>""")

    doc = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CrateDig — your sample genealogy</title>
<style>
  :root{{color-scheme:dark; --red:#fc3c44; --bg:#000; --panel:#1c1c1e;
         --txt:#f5f5f7; --sec:#a1a1a6; --line:#2a2a2c;}}
  *{{box-sizing:border-box}}
  body{{background:var(--bg);color:var(--txt);margin:0;
        font:16px/1.5 -apple-system,"SF Pro Display","SF Pro Text",system-ui,sans-serif;
        -webkit-font-smoothing:antialiased}}
  .wrap{{max-width:980px;margin:0 auto;padding:56px 28px 80px}}
  .eyebrow{{color:var(--red);font-size:13px;font-weight:700;letter-spacing:.4px;
            text-transform:uppercase;margin:0 0 6px}}
  h1{{font-size:40px;font-weight:800;letter-spacing:-.6px;margin:0 0 10px}}
  .sub{{color:var(--sec);font-size:15px;max-width:640px;margin:0 0 8px}}
  h2{{font-size:24px;font-weight:700;letter-spacing:-.3px;margin:54px 0 4px}}
  .h2sub{{color:var(--sec);font-size:14px;margin:0 0 22px}}

  /* recommendation grid */
  .grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));
         gap:26px 22px}}
  .card{{text-decoration:none;color:inherit;display:block}}
  .cover,.cover.ph{{width:100%;aspect-ratio:1;border-radius:12px;object-fit:cover;
         box-shadow:0 10px 30px rgba(0,0,0,.55);display:flex;align-items:center;
         justify-content:center;font-size:46px;font-weight:800;color:#ffffff22;
         transition:transform .18s ease}}
  .card:hover .cover{{transform:translateY(-4px) scale(1.012)}}
  .c-title{{font-size:15px;font-weight:600;margin:11px 0 1px;line-height:1.3;
            display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
  .c-artist{{color:var(--sec);font-size:13px;line-height:1.3}}
  .c-badge{{color:var(--red);font-size:12px;font-weight:600;margin-top:5px}}

  /* genealogy rows */
  .list{{margin-top:6px}}
  .row{{display:flex;align-items:center;gap:14px;padding:10px 8px;border-radius:10px}}
  .row:hover{{background:var(--panel)}}
  .row + .row{{border-top:1px solid var(--line)}}
  .row:hover, .row:hover + .row{{border-color:transparent}}
  .thumb,.thumb.ph{{width:50px;height:50px;border-radius:7px;flex:0 0 auto;object-fit:cover;
         box-shadow:0 4px 12px rgba(0,0,0,.5);display:flex;align-items:center;
         justify-content:center;font-size:20px;font-weight:800;color:#ffffff22}}
  .r-meta{{flex:1;min-width:0}}
  .r-from{{color:var(--sec);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  .r-to{{font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  .r-yr{{color:var(--sec);font-size:12px;margin-left:4px}}
  .r-right{{display:flex;align-items:center;gap:12px;flex:0 0 auto}}
  .pill{{font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;
         padding:3px 8px;border-radius:20px;color:#fff}}
  .pill.curated{{background:#30502a}} .pill.genius{{background:#7a4a1e}}
  .pill.musicbrainz{{background:#1f4a5a}}
  .verify{{color:var(--sec);font-size:12px;text-decoration:none}}
  .verify:hover{{color:var(--txt)}}
  footer{{color:#6e6e73;font-size:12px;margin-top:64px;border-top:1px solid var(--line);padding-top:18px}}
</style>
<body><div class="wrap">
  <p class="eyebrow">CrateDig</p>
  <h1>Your sample genealogy</h1>
  <p class="sub">{len(library)} tracks read from Apple Music · {len(edges)} sampled loops traced to their source · {interp_n} interpolations set aside.</p>
  <p class="sub" style="color:#6e6e73">Every sample is sourced from Genius &amp; verifiable — never model-generated.</p>

  <h2>Recordings you don't own</h2>
  <p class="h2sub">Source recordings your library was dug from, ranked by how many of your tracks sample each one.</p>
  <div class="grid">{''.join(cards) or '<p style="color:var(--sec)">Nothing traced yet.</p>'}</div>

  <h2>Genealogy</h2>
  <p class="h2sub">Each loop in your library, traced back to the record it came from.</p>
  <div class="list">{''.join(rows) or '<p style="color:var(--sec)">No samples traced yet.</p>'}</div>

  <footer>CrateDig · sample facts sourced &amp; verifiable, album artwork via iTunes. Not a recommender — a provenance graph.</footer>
</div></body></html>
"""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(doc)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Sample genealogy of your Apple Music library.")
    ap.add_argument("--genius", action="store_true",
                    help="use Genius as the sample engine (structured, hip-hop-deep, cached)")
    ap.add_argument("--genius-limit", type=int, default=0,
                    help="cap Genius lookups this run (0 = no cap; cached so re-runs are free)")
    ap.add_argument("--only", default="",
                    help="comma-separated artist substrings to restrict the scan, e.g. 'kanye,tyler'")
    ap.add_argument("--latest", type=int, default=0,
                    help="scan only the N most recently added albums")
    ap.add_argument("--mb-limit", type=int, default=0,
                    help="how many tracks to check against MusicBrainz (rate-limited; default off)")
    ap.add_argument("--html", default=os.path.join(HERE, "report.html"),
                    help="path for the HTML report")
    args = ap.parse_args()

    print("reading Apple Music library…")
    library = read_library()
    print(f"  {len(library)} unique tracks")

    seed = load_seed()
    edges = edges_from_seed(library, seed)

    # focus set for engine lookups (the whole library is still what we read/own)
    if args.latest:
        targets, latest_albums = recent_targets(args.latest)
        print(f"  newest {len(latest_albums)} albums added to your library:")
        for artist, album in latest_albums:
            print(f"    · {artist} — {album}")
    else:
        filters = [f.strip() for f in args.only.lower().split(",") if f.strip()]
        targets = [(a, t) for a, t in library
                   if not filters or any(f in a.lower() for f in filters)]

    if args.genius:
        cap = args.genius_limit or len(targets)
        scan = targets[:cap]
        print(f"querying Genius for samples ({len(scan)} tracks"
              f"{' of ' + str(len(targets)) + ' in focus' if cap < len(targets) else ''}, "
              f"cached after first pass)…")
        cache = load_cache()
        failed = 0
        try:
            for i, (artist, track) in enumerate(scan, 1):
                before = len(cache)
                found = genius_lookup(artist, track, cache)
                failed += found is None
                edges.extend(found or [])
                if found is None or len(cache) > before:  # a network call happened
                    time.sleep(0.6)          # be polite to the undocumented endpoint
                if i % 25 == 0:
                    print(f"    …{i}/{len(scan)}")
        finally:
            save_cache(cache)
        if failed:
            print(f"  {failed} lookups failed (not cached; run again to retry)")

    mb_checked = 0
    if args.mb_limit > 0:
        print(f"querying MusicBrainz for samples (first {args.mb_limit} tracks, ~1s each)…")
        for artist, track in targets[:args.mb_limit]:
            edges.extend(mb_lookup(artist, track))
            mb_checked += 1
            time.sleep(1.1)

    edges = dedup_edges(edges)

    # era sanity: a source cannot be newer than today (kills Genius noise like
    # "samples a 2026 record"). Then split the true crate-dig (samples) from
    # contemporary references (interpolations).
    edges = [e for e in edges
             if not (year_int(e.get("source_year")) and year_int(e["source_year"]) > THIS_YEAR)]
    samples = [e for e in edges if e.get("relation", "samples") == "samples"]
    interps = [e for e in edges if e.get("relation") == "interpolates"]

    recs = recommend(samples, library)

    # fetch album artwork (iTunes, cached) for the cover grid
    art = load_art()
    art_terms = [art_term_rec(r) for r in recs] + [art_term_edge(e) for e in samples]
    todo = [t for t in dict.fromkeys(art_terms) if norm(t) not in art]
    if todo:
        print(f"fetching album artwork ({len(todo)} covers, cached after)…")
        for t in todo:
            before = len(art)
            itunes_art(t, art)
            if len(art) > before:
                time.sleep(0.2)
        save_art(art)

    print_report(library, samples, recs, mb_checked, len(library), len(interps))
    write_html(library, samples, recs, args.html, len(interps), art)
    print(f"  HTML report → {args.html}\n")


if __name__ == "__main__":
    main()
