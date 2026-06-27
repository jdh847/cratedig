# CrateDig

Trace the loops in your Apple Music library back to the records they were dug from.

Not a recommender — a **provenance graph**. It reads what you actually own,
finds which of your tracks sample older recordings, follows each loop to its
source, and surfaces the **source records you don't own yet**, ranked by how
many of your tracks descend from them.

```
your library  ──►  sample edges  ──►  source recordings  ──►  records you don't own
 (Apple Music)     (real data)        (the genealogy)         (the recommendation)
```

## The one rule

**Sample facts come only from real sources. No LLM ever decides what samples what.**

A model that confidently invents a lineage would poison the entire tool, so the
fact path contains zero inference:

- **MusicBrainz** `samples material` relationships — live, open, no API key.
- A hand-curated **`seed_samples.json`** where every row carries a `verify_url`.

The prose is templated; the facts are sourced and checkable. That boundary is
the whole point — it's what separates this from the thousand AI recommenders.

## Why this angle

Every music tool is Spotify API + collaborative filtering. None of them do
reverse sample-archaeology. The value isn't "recommend an album" — it's the
**non-obvious convergence**: when six unrelated tracks in your library all
descend from the same record you've never heard.

## Run it

Local-first. Stdlib only. Nothing to install.

```bash
python3 cratedig.py                 # curated seed + a few MusicBrainz lookups
python3 cratedig.py --no-musicbrainz # offline, curated edges only
python3 cratedig.py --mb-limit 50   # scan more tracks (≈1s each, rate-limited)
```

Outputs a console report and `report.html` (the shareable artifact).

## Honest limitations (MVP)

- **Coverage is partial, by nature.** MusicBrainz sample data is sparse for
  hip-hop; the curated seed is tiny. This is the real bottleneck — the data,
  not the code. WhoSampled has the best edges but no affordable API.
- MusicBrainz scan is capped (`--mb-limit`) and rate-limited to 1 req/sec.
- Source artist from MusicBrainz isn't always resolved (shown as a MB link).

## Roadmap

- **Genius API** enrichment for sample edges (better hip-hop coverage).
- **Producer mining map** — which crates Madlib vs Dilla vs Kanye dig from.
- **Genealogy tree** visualisation (your library at the base, sources fanning up).
- Community-contributed seed (the sparse-data weakness becomes a PR surface).
