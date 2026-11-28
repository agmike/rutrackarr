"""From a Torznab request to ranked, renamed releases."""

import asyncio
import functools
import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from rutrackarr.releases.language import LanguageVerdict, assess
from rutrackarr.releases.naming import categories, is_absolute, is_movie, is_special, release_name
from rutrackarr.releases.sections import Catalogue, Section
from rutrackarr.releases.title import Episodes, ParsedTitle, parse_title
from rutrackarr.rutracker.client import RuTrackerClient
from rutrackarr.rutracker.errors import RuTrackerError, unavailable
from rutrackarr.rutracker.parse import Forum, SearchRow
from rutrackarr.torznab.idsearch import Match, Resolver, SeriesContext, match, with_override

_WORD = re.compile(r"[^\W_]+")
CATALOGUE_TTL = 7 * 24 * 3600
log = logging.getLogger(__name__)


@dataclass
class Request:
    kind: str  # "search" | "tvsearch" | "movie"
    q: str = ""
    season: int | None = None
    ep: int | None = None
    absolute: int | None = None  # anime absolute episode, from the end of a t=search query
    # A series with one season: an absolute number is that season's episode number.
    single_season: bool = False
    cats: list[int] = field(default_factory=list)
    tvdbid: int | None = None
    tmdbid: int | None = None
    imdbid: str | None = None


@dataclass
class Release:
    row: SearchRow
    title: ParsedTitle
    section: Section
    language: LanguageVerdict
    name: str
    categories: list[int]
    season: int | None = None  # from metadata (ID search), wins over the title
    tvdbid: int | None = None
    tmdbid: int | None = None
    imdbid: str | None = None
    # How the name was made (to name single episodes of the same topic the same way).
    query: str | None = None
    series_title: str | None = None
    offset: int = 0
    original_language: str | None = None
    episode: int | None = None  # a single episode of a pack: its number in the topic's numbering
    size: int | None = None  # a single episode of a pack: its share of the topic's size


@dataclass
class Trace:
    """How a search went, for the sandbox and the query log: the context it resolved to, the
    RuTracker searches it made, and every topic seen with its release name or why it was
    dropped."""

    context: dict | None = None
    searches: list[dict] = field(default_factory=list)  # {query, results, cached}
    rows: dict[int, dict] = field(default_factory=dict)  # topic id → {..., release, reason}
    tracked: set[int] = field(default_factory=set)  # topic ids that came from tracked topics
    stale: list[str] = field(default_factory=list)  # RuTracker errors answered from the cache

    def seen(self, row: SearchRow, release: "Release | None", reason: str | None) -> None:
        entry = self.rows.setdefault(
            row.topic_id,
            {
                "topic_id": row.topic_id, "title": row.title, "forum": row.forum,
                "forum_id": row.forum_id,
                "size": row.size, "seeders": row.seeders, "release": None, "reason": None,
                "tracked": row.topic_id in self.tracked,
            },
        )  # fmt: skip
        if release is not None and reason is None:
            entry["release"], entry["reason"] = release.name, None
        elif entry["release"] is None:
            entry["reason"] = reason


def absolute_episode(q: str) -> tuple[str, int | None]:
    """Sonarr's anime searches (t=search) append the absolute episode: "Sousou no Frieren 01",
    "One Piece 1156". Without stripping it every episode would be a separate RuTracker search.
    Only numbers of two or more digits — "Taxi 4" stays as it is."""
    if m := re.search(r"\s(\d{2,4})\s*$", q):
        return q[: m.start()].strip(), int(m.group(1))
    return q, None


def clean_query(q: str) -> tuple[str, int | None]:
    """Strip what Sonarr/Radarr append to titles: S01E05, "Season 2", a trailing year."""
    q = re.sub(r"\bS\d{1,2}(?:E\d{1,4})?\b", " ", q, flags=re.I)
    q = re.sub(r"\bseason\s*\d+\b", " ", q, flags=re.I)
    year = None
    if m := re.search(r"\(?\b((?:19|20)\d{2})\)?\s*$", q):
        year, q = int(m.group(1)), q[: m.start()]
    return " ".join(q.split()), year


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text.replace("'", "").replace("’", "")) if len(w) > 1}


def matches_query(t: ParsedTitle, q: str) -> bool:
    """At least 60% of the query's words appear in one of the release's names."""
    wanted = _words(q)
    if not wanted:
        return True
    need = math.ceil(len(wanted) * 0.6)
    return any(len(wanted & _words(n)) >= need for n in t.names)


_BARE = re.compile(r"^\s*\d{1,4}\s*$")  # a bare episode number as the query

# Results stay this long (past their TTL) for ID searches to fall back on while RuTracker is
# unavailable.
STALE_KEEP = 24 * 3600


class SearchCache:
    """RuTracker results per query. Text searches live long (a season search repeats each query
    for every episode and title, over 10+ minutes); the no-query RSS feed lives short so new
    topics show up quickly. TTLs are read on every lookup, so settings apply immediately."""

    def __init__(
        self,
        client: RuTrackerClient,
        ttl: Callable[[], float] = lambda: 3600,
        rss_ttl: Callable[[], float] = lambda: 300,
        catalogue_path: Path | None = None,
    ) -> None:
        self._client, self._ttl, self._rss_ttl = client, ttl, rss_ttl
        self._data: dict[str, tuple[float, list[SearchRow]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._catalogue_path = catalogue_path
        self.catalogue: Catalogue | None = None
        self._catalogue_at = 0.0
        if catalogue_path and catalogue_path.exists():
            try:
                forums = [Forum(*f) for f in json.loads(catalogue_path.read_text(encoding="utf-8"))]
                self.catalogue = Catalogue(forums)
                self._catalogue_at = catalogue_path.stat().st_mtime
            except (ValueError, TypeError, OSError) as e:
                log.warning("section catalogue unreadable: %s", e)

    def catalogue_info(self) -> tuple[float | None, int]:
        """(updated at, as a timestamp; video sections known)."""
        if self.catalogue is None:
            return None, 0
        return (self._catalogue_at or None), len(self.catalogue.video_ids())

    def _update_catalogue(self) -> None:
        """Rebuild the section catalogue from the last search page, at most once a week."""
        forums = self._client.last_forums
        if not forums or time.time() - self._catalogue_at < CATALOGUE_TTL:
            return
        self.catalogue = Catalogue(forums)
        self._catalogue_at = time.time()
        if self._catalogue_path:
            try:
                rows = [[f.forum_id, f.name, f.parent_id, f.group] for f in forums]
                self._catalogue_path.write_text(
                    json.dumps(rows, ensure_ascii=False), encoding="utf-8"
                )
            except OSError as e:
                log.warning("section catalogue not saved: %s", e)

    async def search(self, q: str) -> list[SearchRow]:
        return (await self.search_ex(q))[0]

    async def search_ex(self, q: str, fresh: bool = False) -> tuple[list[SearchRow], bool]:
        """(rows, answered from cache); `fresh` asks RuTracker even when cached."""
        key = " ".join(q.lower().split())
        ttl = self._ttl() if key else self._rss_ttl()
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:  # concurrent identical queries share one RuTracker request
            now = time.monotonic()
            keep = max(self._ttl(), self._rss_ttl())  # drop entries no lookup can use any more
            self._data = {
                k: v for k, v in self._data.items() if now - v[0] < (STALE_KEEP if k else keep)
            }
            hit = self._data.get(key)
            if hit and now - hit[0] < ttl and not fresh:
                return hit[1], True
            # Video sections only: a common word ("Шерлок") otherwise fills the single result
            # page with audiobooks and books, and the series never shows up.
            forums = self.catalogue.video_ids() if self.catalogue else None
            rows = await self._client.search(q, forums or None)
            self._update_catalogue()
            self._data[key] = (time.monotonic(), rows)
            return rows, False

    def stale(self, q: str) -> list[SearchRow] | None:
        """The last result for this query (up to STALE_KEEP old): for an ID search while
        RuTracker is unavailable."""
        hit = self._data.get(" ".join(q.lower().split()))
        if hit is None or time.monotonic() - hit[0] >= STALE_KEEP:
            return None
        return hit[1]

    def find(self, topic_id: int) -> SearchRow | None:
        """A topic from recent search results (Sonarr grabs what it was just shown)."""
        for _, rows in self._data.values():
            for row in rows:
                if row.topic_id == topic_id:
                    return row
        return None


def _wanted(req: Request, rel: Release, year: int | None) -> bool:
    return _reject(req, rel, year) is None


def _reject(req: Request, rel: Release, year: int | None) -> str | None:
    """None when Sonarr/Radarr asked for this release, else why not."""
    if not rel.section.video:
        return f"not a video section ({rel.section.kind or rel.row.forum})"
    movie = is_movie(rel.section, rel.title)
    if req.kind == "tvsearch" and movie:
        return "a film, Sonarr asked for a series"
    if req.kind == "movie" and not movie:
        return "a series, Radarr asked for a film"
    if not movie and is_special(rel.title):
        return "a specials topic: which of Sonarr's season 0 episodes they are can't be told"
    if req.cats and not set(req.cats) & set(rel.categories):
        return "not in the categories asked for"
    t = rel.title
    if req.season is not None and not movie:
        if rel.season is not None:
            season = last = rel.season
        else:
            season = (
                t.season if t.season is not None else (None if is_absolute(t, rel.section) else 1)
            )
            last = t.season_last or season
        if season is not None and not (season <= req.season <= last):
            span = f"S{season}" if season == last else f"S{season}-S{last}"
            return f"season {req.season} asked for, topic is {span}"
    e = t.episodes
    # Absolute-numbered anime (One Piece 1156-1180) can't be compared with Sonarr's per-season
    # episode numbers; Sonarr maps the absolute numbers itself.
    unchecked = (
        e is None or e.complete or e.first is None or e.last is None
        or (req.absolute is None and is_absolute(t, rel.section))
    )  # fmt: skip
    if req.ep is not None and not unchecked and not (e.first <= req.ep <= e.last):  # type: ignore[union-attr,operator]
        return f"episode {req.ep} asked for, topic has {e.first}-{e.last}"  # type: ignore[union-attr]
    absolute = req.absolute is not None and is_absolute(t, rel.section) and not unchecked
    if absolute and not (e.first <= req.absolute <= e.last):  # type: ignore[union-attr,operator]
        return f"episode {req.absolute} asked for, topic has {e.first}-{e.last}"  # type: ignore[union-attr]
    if year and movie and t.year and abs(t.year - year) > 1:
        return f"year {t.year}, asked for {year}"
    return None


@functools.lru_cache(maxsize=4096)
def _analyse(title_text: str, section: Section) -> tuple[ParsedTitle, Section, LanguageVerdict]:
    """Parse once per title: Sonarr asks for the same results dozens of times per search.
    The returned objects are shared and must not be modified."""
    title = parse_title(title_text)
    return title, section, assess(title, section)


def section_of(row: SearchRow, catalogue: Catalogue | None) -> Section:
    return (
        catalogue.section(row.forum_id, row.forum)
        if catalogue
        else Catalogue([]).section(None, row.forum)
    )


def build(
    row: SearchRow,
    query: str | None,
    ctx: SeriesContext | None = None,
    catalogue: Catalogue | None = None,
) -> Release | None:
    """A release for Sonarr/Radarr. With an ID search context, topics that aren't the series or
    film are dropped (None); season, episode offset, year, original language and name come
    from the metadata."""
    return _build(row, query, ctx, catalogue)[0]


def _build(
    row: SearchRow,
    query: str | None,
    ctx: SeriesContext | None = None,
    catalogue: Catalogue | None = None,
) -> tuple[Release | None, str | None]:
    """build() with the reason a topic was dropped."""
    title, section, language = _analyse(row.title, section_of(row, catalogue))
    if ctx is None:
        name = release_name(title, section, language, query)
        rel = Release(row, title, section, language, name, categories(section, title), query=query)
        return rel, None
    ov = ctx.override
    if ov is not None and (why := ov.allows(row.title)):
        return None, why
    pin = ov.pin(row.topic_id) if ov is not None else None
    m = Match(pin.season, 0, None) if pin else match(ctx, title)
    if m is None:
        if not any(n for n in title.names):
            return None, "unparsed: no names found in the title"
        return None, f"not {ctx.title} (names don't match)"
    movie = ctx.kind == "movie"
    if movie and ctx.year and title.year and abs(title.year - ctx.year) > 1:
        return None, f"a different film: {title.year}, not {ctx.year}"  # remakes
    if movie and not is_movie(section, title) and section.kind == "anime" and _single(title):
        # Anime films share RuTracker's anime sections with series and are often filed as OVA
        # ("Pale Cocoon [OVA]"): one that is this film by name and year is the film.
        title = replace(title, kinds=[*title.kinds, "Movie"])
    season = None if movie or is_absolute(title, section) else m.season
    if (
        season is None
        and not pin
        and not movie
        and ov is not None
        and ov.season_offset
        and title.season is not None
    ):
        season = title.season + ov.season_offset  # fmt: skip
    if season is None and not movie and title.season is None and title.year and ctx.season_years:
        # A topic without a season number: the season that aired that year.
        season = next((n for n, y in sorted(ctx.season_years.items()) if y == title.year), None)
    name = release_name(
        title, section, language, query,
        series_title=ctx.title, season=season, offset=m.offset,
        year=ctx.year if movie else None, original_language=ctx.original_language,
    )  # fmt: skip
    return Release(
        row, title, section, language, name, categories(section, title),
        season, ctx.tvdb_id, ctx.tmdb_id if movie else None, ctx.imdb_id if movie else None,
        query=query, series_title=ctx.title, offset=m.offset,
        original_language=ctx.original_language,
    ), None  # fmt: skip


async def run(
    cache: SearchCache,
    req: Request,
    resolver: Resolver | None = None,
    overrides: "Callable[[str, int | None], object] | None" = None,
    trace: Trace | None = None,
    fresh: bool = False,
    tracked: "Callable[[], list] | None" = None,
) -> list[Release]:
    """`overrides(kind, id)` → the series/film override (or None); `trace` collects how the
    search went; `fresh` bypasses the RuTracker result cache; `tracked()` → tracked topics
    (tracking.tracker.Tracked), which take part in every search like RuTracker's results, answer
    an episode search on their own when they have the episode, and offer their newest episodes
    in RSS after an update."""
    trace = trace if trace is not None else Trace()
    refs = tracked() if tracked else []
    extra = [t.row() for t in refs]
    trace.tracked = {r.topic_id for r in extra}
    ctx = None
    if resolver is not None and req.kind != "movie" and req.tvdbid:
        ctx = await resolver.tv(req.tvdbid, req.season)
        ov = overrides("tv", req.tvdbid) if overrides and ctx else None
        ctx = with_override(ctx, ov) if ctx is not None and ov is not None else ctx
    elif resolver is not None and req.kind == "movie" and (req.tmdbid or req.imdbid):
        ctx = await resolver.movie(req.tmdbid, req.imdbid)
        ov = overrides("movie", ctx.tmdb_id) if overrides and ctx else None
        ctx = with_override(ctx, ov) if ctx is not None and ov is not None else ctx
    if ctx is not None:
        trace.context = _describe(ctx)
        if (
            req.kind == "tvsearch"
            and req.ep is None
            and req.absolute is None
            and _BARE.match(req.q)
        ):
            req.absolute = int(req.q.strip())  # Sonarr's anime search: tvdbid + q=07
            req.single_season = ctx.seasons == (1,)
        return await _run_ids(cache, req, ctx, trace, fresh, extra)
    if (req.tvdbid or req.tmdbid or req.imdbid) and not req.q:
        trace.context = {"error": "nothing known about this id, and no title to search for"}
        return []  # nothing known about this id and no title to fall back on
    q, year = clean_query(req.q)
    if req.kind == "search" and req.absolute is None:
        q, req.absolute = absolute_episode(q)

    async def search(text: str) -> list[Release]:
        rows, cached = await cache.search_ex(text, fresh)
        trace.searches.append({"query": text, "results": len(rows), "cached": cached})
        seen = {r.topic_id for r in rows}
        out = []
        for row in [*rows, *(r for r in extra if r.topic_id not in seen)]:
            rel, _ = _build(row, q, None, cache.catalogue)
            if rel is not None and q and not matches_query(rel.title, q):
                trace.seen(row, None, f"names don't match the query {q!r}")
                continue
            if rel is not None:
                out.append(rel)
        return out

    releases = await search(q)
    if not q and req.kind != "movie" and resolver is not None:
        releases += await _updated_episodes(refs, resolver, cache)
    words = q.split()
    if q and not any(r.section.video for r in releases) and len(words) > 2:
        # RuTracker's search is literal about words ("Journeys" vs "Journey's"): retry wider.
        releases = await search(" ".join(words[:2]))
    return _keep(req, releases, year, trace)


def _single(t: ParsedTitle) -> bool:
    """No episode range beyond one: a film, a one-off OVA or special."""
    e = t.episodes
    return e is None or ((e.last or 1) <= 1 and (e.total or 1) <= 1)


def _keep(req: Request, releases: list[Release], year: int | None, trace: Trace) -> list[Release]:
    out = []
    for rel in releases:
        why = _reject(req, rel, year)
        trace.seen(rel.row, rel, why)
        if why is None:
            out.append(rel)
            if (single := episode_of(rel, req)) is not None:
                out.append(single)
    return out


def single_episode(rel: Release, n: int) -> Release:
    """Episode `n` (the topic's numbering) of a pack, as a release of its own: named like the
    pack, with that episode's number."""
    e = rel.title.episodes
    title = replace(rel.title, episodes=Episodes(n, n, e.total if e else None))
    name = release_name(
        title, rel.section, rel.language, rel.query,
        series_title=rel.series_title, season=rel.season, offset=rel.offset,
        original_language=rel.original_language,
    )  # fmt: skip
    # Sonarr checks a release's size against the profile's per-episode limits: a single episode
    # reported at the whole topic's size is "larger than maximum allowed".
    count = (e.last - e.first + 1) if e and e.first is not None and e.last is not None else 1
    size = rel.row.size // max(count, 1)
    return replace(rel, title=title, name=name, episode=n, size=size)


def wanted_episode(rel: Release, req: Request) -> int | None:
    """The episode asked for, in the topic's numbering; None when it can't be told. An
    absolute number maps to a topic numbered absolutely, or, for a series with one season, to
    that season. With more seasons Sonarr's number can be the series' absolute one or a later
    season's own (scene numbering, e.g. "3rd Season 03"), so it's left alone."""
    if req.absolute is not None:
        if is_absolute(rel.title, rel.section):
            return req.absolute
        season = rel.season if rel.season is not None else (rel.title.season or 1)
        return req.absolute - rel.offset if req.single_season and season == 1 else None
    if req.ep is not None and not is_absolute(rel.title, rel.section):
        return req.ep - rel.offset
    return None


def episode_of(rel: Release, req: Request) -> Release | None:
    """For a search for one episode: that episode of a pack that has more, as its own release
    (Sonarr can grab just the episode it misses — of a growing topic, say)."""
    e = rel.title.episodes
    if e is None or e.first is None or e.last is None or e.first == e.last:
        return None
    n = wanted_episode(rel, req)
    return single_episode(rel, n) if n is not None and e.first <= n <= e.last else None


def _describe(ctx: SeriesContext) -> dict:
    ov = ctx.override
    return {
        "kind": ctx.kind, "title": ctx.title, "queries": ctx.queries,
        "tvdb_id": ctx.tvdb_id, "tmdb_id": ctx.tmdb_id, "imdb_id": ctx.imdb_id,
        "year": ctx.year, "original_language": ctx.original_language,
        "seasons": [
            {"season": e.season, "offset": e.offset, "names": [e.russian, e.romaji]}
            for e in ctx.entries
        ],
        "override": ov.to_json() if ov is not None else None,
    }  # fmt: skip


async def _run_ids(
    cache: SearchCache,
    req: Request,
    ctx: SeriesContext,
    trace: Trace | None = None,
    fresh: bool = False,
    extra: list[SearchRow] | None = None,
) -> list[Release]:
    """One RuTracker search per name of the series (cached), merged by topic, plus the tracked
    topics."""
    trace = trace if trace is not None else Trace()
    if (req.ep is not None or req.absolute is not None) and (
        having := _tracked_with_episode(req, ctx, extra or [], cache.catalogue)
    ):
        # A tracked topic of this series has the episode: no need to ask RuTracker.
        trace.searches.append(
            {"query": "(tracked topic has it)", "results": len(having), "cached": True}
        )
        return _keep(req, having, None, trace)
    rows: dict[int, SearchRow] = {}
    for q in ctx.queries:
        try:
            found, cached = await cache.search_ex(q, fresh)
        except RuTrackerError as e:
            # RuTracker down for now: the last result for this query, if there is one; else the
            # error goes to Sonarr/Radarr as it is.
            stale = cache.stale(q) if unavailable(e) else None
            if stale is None:
                raise
            trace.stale.append(str(e))
            trace.searches.append(
                {"query": q, "results": len(stale), "cached": True, "stale": True}
            )
            found = stale
        else:
            trace.searches.append({"query": q, "results": len(found), "cached": cached})
        for row in found:
            rows.setdefault(row.topic_id, row)
    for row in extra or []:
        rows.setdefault(row.topic_id, row)  # RuTracker's own row (fresh seeders) wins
    releases = []
    for row in rows.values():
        rel, why = _build(row, None, ctx, cache.catalogue)
        if rel is None:
            trace.seen(row, None, why)
        else:
            releases.append(rel)
    return _keep(req, releases, None, trace)


def _tracked_with_episode(
    req: Request, ctx: SeriesContext, rows: list[SearchRow], catalogue: Catalogue | None
) -> list[Release]:
    """Tracked topics of this series that have the episode asked for."""
    out = []
    for row in rows:
        rel, _ = _build(row, None, ctx, catalogue)
        if rel is None or _reject(req, rel, None) is not None:
            continue
        e, n = rel.title.episodes, wanted_episode(rel, req)
        if (
            n is not None
            and e is not None
            and e.first is not None
            and e.last is not None
            and (e.first <= n <= e.last)
        ):
            out.append(rel)
    return out


RSS_UPDATED_DAYS = 3
RSS_EPISODES = 3


async def _updated_episodes(refs: list, resolver: Resolver, cache: SearchCache) -> list[Release]:
    """For RSS: tracked series topics updated in the last few days, as their newest episodes on
    their own (Sonarr grabs the one it misses; a whole growing pack it would reject)."""
    from datetime import UTC, datetime, timedelta

    since = datetime.now(UTC) - timedelta(days=RSS_UPDATED_DAYS)
    out: list[Release] = []
    for t in refs:
        if t.content_kind != "tv" or not t.content_id or not t.last_changed_at:
            continue
        if t.last_changed_at < since:
            continue
        ctx = await resolver.tv(t.content_id, t.season)
        rel = _build(t.row(), None, ctx, cache.catalogue)[0] if ctx else None
        e = rel.title.episodes if rel else None
        if rel is None or e is None or e.first is None or e.last is None:
            continue
        out += [
            single_episode(rel, n)
            for n in range(max(e.first, e.last - RSS_EPISODES + 1), e.last + 1)
        ]
    return out
