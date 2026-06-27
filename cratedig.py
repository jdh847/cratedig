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
    s = s.lower()
    s = re.sub(r"\(feat[^)]*\)|\[feat[^\]]*\]", " ", s)
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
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


def genius_lookup(artist: str, track: str, cache: dict) -> list:
    """What this track samples/interpolates, from Genius. Sourced, not inferred."""
    ck = f"{norm(artist)}|{norm(track)}"
    if ck in cache:
        return cache[ck]

    edges = []
    try:
        q = urllib.parse.quote(f"{artist} {track}")
        hits = _genius_get(f"https://genius.com/api/search/multi?q={q}")
        song = None
        for sec in hits.get("response", {}).get("sections", []):
            if sec.get("type") == "song" and sec.get("hits"):
                song = sec["hits"][0]["result"]
                break
        if song:
            detail = _genius_get(
                f"https://genius.com/api/songs/{song['id']}?text_format=plain")
            sd = detail.get("response", {}).get("song", {})
            for rel in sd.get("song_relationships", []):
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
    except Exception:  # noqa: BLE001  network / shape change -> skip, stay quiet
        pass

    cache[ck] = edges  # cache misses too: don't re-hammer a track with no data
    return edges


def dedup_edges(edges: list) -> list:
    seen, out = set(), []
    for e in edges:
        k = (norm(e["consumer_track"]), norm(e["source_artist"]), norm(e["source_track"]))
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
    return out


# --------------------------------------------------------------------------- #
# step 3 — aggregate into recommendations
# --------------------------------------------------------------------------- #
def owned_artist_set(library: list) -> set:
    return {norm(a) for a, _ in library}


def recommend(edges: list, owned: set) -> list:
    """Source records you don't own, ranked by convergence then crate-dig depth.

    Primary: how many of your tracks descend from it (convergence).
    Secondary: how old the source is (older = deeper dig = more interesting).
    """
    by_src = {}
    for e in edges:
        key = norm(e["source_artist"])
        if not key or key.startswith("see "):  # rows w/o a resolved artist
            continue
        if key in owned:
            continue  # you already have this artist
        slot = by_src.setdefault(key, {
            "source_artist": e["source_artist"],
            "albums": set(),
            "year": year_int(e["source_year"]),
            "descendants": [],
        })
        if e["source_album"]:
            slot["albums"].add((e["source_album"], e["source_year"]))
        slot["descendants"].append(f"{e['consumer_artist']} — {e['consumer_track']}")
        yr = year_int(e["source_year"])
        if yr and (slot["year"] is None or yr < slot["year"]):
            slot["year"] = yr
    ranked = sorted(
        by_src.values(),
        key=lambda x: (len(x["descendants"]), -(x["year"] or THIS_YEAR)),
        reverse=True,
    )
    return ranked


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

    print("\n\n  SOURCE RECORDS YOU DON'T OWN " + "-" * 33)
    if not recs:
        print("  (nothing to recommend from traced edges yet)")
    for r in recs:
        alb = sorted(r["albums"])
        album_str = alb[0][0] if alb else "(explore this artist)"
        ay = alb[0][1] if alb and alb[0][1] else r["year"]
        ys = f" ({ay})" if ay else ""
        print(f"\n  ◆ {r['source_artist']} — {album_str}{ys}")
        print(f"     {len(r['descendants'])} track(s) in your library descend from it:")
        for d in r["descendants"]:
            print(f"       · {d}")
    print()


def write_html(library, edges, recs, path, interp_n=0):
    def esc(x):
        return html.escape(str(x if x is not None else ""))

    cards = []
    for e in edges:
        yr = f" · {esc(e['source_year'])}" if e["source_year"] else ""
        v = (f'<a href="{esc(e["verify_url"])}">verify ↗</a>'
             if e["verify_url"] else "")
        cards.append(f"""
        <div class="edge">
          <div class="yours">{esc(e['consumer_artist'])} — <b>{esc(e['consumer_track'])}</b></div>
          <div class="arrow">↳ samples</div>
          <div class="src">{esc(e['source_artist'])} — <b>{esc(e['source_track'])}</b>{yr}
            <span class="tag {esc(e['provenance'])}">{esc(e['provenance'])}</span> {v}</div>
        </div>""")

    recs_html = []
    for r in recs:
        alb = sorted(r["albums"])
        album_str = alb[0][0] if alb else "(explore this artist)"
        ds = "".join(f"<li>{esc(d)}</li>" for d in r["descendants"])
        recs_html.append(f"""
        <div class="rec">
          <div class="rechead">◆ {esc(r['source_artist'])} — <b>{esc(album_str)}</b></div>
          <div class="reccount">{len(r['descendants'])} of your tracks descend from it</div>
          <ul>{ds}</ul>
        </div>""")

    doc = f"""<!doctype html><meta charset="utf-8">
<title>CrateDig — your sample genealogy</title>
<style>
  :root{{color-scheme:dark}}
  body{{background:#0d0d0f;color:#e9e6df;font:15px/1.55 -apple-system,Inter,system-ui,sans-serif;
        max-width:760px;margin:48px auto;padding:0 22px}}
  h1{{font-size:21px;letter-spacing:.2px;margin:0 0 2px}}
  .sub{{color:#7c7a73;font-size:13px;margin-bottom:34px}}
  h2{{font-size:12px;text-transform:uppercase;letter-spacing:1.6px;color:#8a8780;
      border-bottom:1px solid #232327;padding-bottom:7px;margin:40px 0 18px}}
  .edge{{margin:0 0 22px;padding-left:14px;border-left:2px solid #2a2a30}}
  .yours{{color:#cfccc4}} .arrow{{color:#5f5d57;font-size:12px;margin:2px 0}}
  .src{{color:#f0ede5}}
  .tag{{font-size:10px;text-transform:uppercase;letter-spacing:1px;padding:1px 6px;
        border-radius:3px;margin-left:6px;vertical-align:1px}}
  .tag.curated{{background:#27331f;color:#9fd07a}}
  .tag.musicbrainz{{background:#1f2a33;color:#7ab8d0}}
  .tag.genius{{background:#33271f;color:#d0a87a}}
  a{{color:#9aa7d6;text-decoration:none;font-size:12px}} a:hover{{text-decoration:underline}}
  .rec{{margin:0 0 20px;padding:14px 16px;background:#141417;border:1px solid #232327;border-radius:8px}}
  .rechead{{font-size:16px}} .reccount{{color:#8a8780;font-size:12px;margin:3px 0 6px}}
  .rec ul{{margin:0;padding-left:18px;color:#b6b3ab;font-size:13px}}
  footer{{color:#56544e;font-size:11px;margin-top:44px;border-top:1px solid #232327;padding-top:14px}}
</style>
<h1>Sample genealogy</h1>
<div class="sub">{len(library)} tracks read from Apple Music · {len(edges)} sampled loops traced to source · {interp_n} interpolations set aside · facts from Genius + curated, never inferred</div>
<h2>Genealogy — receipts</h2>
{''.join(cards) or '<p style="color:#7c7a73">No traced samples yet.</p>'}
<h2>Source records you don't own</h2>
{''.join(recs_html) or '<p style="color:#7c7a73">Nothing yet.</p>'}
<footer>CrateDig MVP · sample facts are sourced & verifiable, not model-generated.</footer>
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
        try:
            for i, (artist, track) in enumerate(scan, 1):
                before = len(cache)
                edges.extend(genius_lookup(artist, track, cache))
                if len(cache) > before:      # a real network call happened
                    time.sleep(0.6)          # be polite to the undocumented endpoint
                if i % 25 == 0:
                    print(f"    …{i}/{len(scan)}")
        finally:
            save_cache(cache)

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

    owned = owned_artist_set(library)
    recs = recommend(samples, owned)

    print_report(library, samples, recs, mb_checked, len(library), len(interps))
    write_html(library, samples, recs, args.html, len(interps))
    print(f"  HTML report → {args.html}\n")


if __name__ == "__main__":
    main()
