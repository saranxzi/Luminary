"""Keyless metadata providers with confidence-aware matching and bounded fallbacks.

Movies : Cinemeta (IMDb-backed, no key) - optional TMDB if a key is configured.
Shows  : TVMaze (no key), with Cinemeta series as fallback.
Anime  : AniList GraphQL for show info + TVMaze for per-episode titles and fallback.
"""
from __future__ import annotations

import difflib
import html
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import requests

from .parser import normalize_key

UA = {"User-Agent": "Luminary/1.0 (local media library)"}
CINEMETA = "https://v3-cinemeta.strem.io"
TVMAZE = "https://api.tvmaze.com"
ANILIST = "https://graphql.anilist.co"
TMDB = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p"

MAX_TITLE_CANDIDATES = 3
MAX_SEARCH_REQUESTS = 5
AUTO_MATCH_MIN_SCORE = 70.0
AUTO_MATCH_MIN_SIM = 0.72
AMBIGUOUS_MIN_SCORE = 45.0
AMBIGUOUS_MIN_SIM = 0.60
MIN_SEPARATION = 10.0

_session = requests.Session()
_session.headers.update(UA)
_anilist_lock = threading.Lock()
_anilist_last = 0.0


class ScrapeError(Exception):
    def __init__(self, message: str, *, kind: str = "network_error", retry_after: float | None = None):
        super().__init__(sanitize_error(message))
        self.kind = kind
        self.retry_after = retry_after


@dataclass
class MatchResult:
    status: str  # matched | ambiguous | not_found | network_error
    meta: dict | None = None
    episodes: list[dict] | None = None
    candidates: list[dict] = field(default_factory=list)
    query: str = ""
    provider: str = ""
    error: str = ""
    retry_after: float | None = None


def sanitize_error(msg: str) -> str:
    """Strip any API key parameter before logging or persisting diagnostics."""
    return re.sub(r"(api_key=)[^&\s]+", r"\1***", str(msg), flags=re.I)


def _parse_retry_after(header_val: str | None) -> float | None:
    if not header_val:
        return None
    try:
        return max(1.0, float(header_val.strip()))
    except ValueError:
        return None


def _get(url: str, **kw):
    last_retry_after = None
    for attempt in range(3):
        try:
            r = _session.get(url, timeout=15, **kw)
            if r.status_code == 429:
                ra = _parse_retry_after(r.headers.get("Retry-After"))
                last_retry_after = ra
                wait = min(ra if ra is not None else (2 + attempt * 2), 10.0)
                time.sleep(wait)
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            if attempt == 2:
                raise ScrapeError(
                    f"request failed ({exc.__class__.__name__}): {url}",
                    kind="network_error",
                    retry_after=last_retry_after,
                ) from exc
            time.sleep(1)
    raise ScrapeError(f"rate limited: {url}", kind="network_error", retry_after=last_retry_after)


def _anilist(query: str, variables: dict):
    global _anilist_last
    with _anilist_lock:  # AniList allows ~30 req/min when degraded; stay polite
        wait = 0.8 - (time.time() - _anilist_last)
        if wait > 0:
            time.sleep(wait)
        _anilist_last = time.time()
    last_retry_after = None
    for attempt in range(3):
        try:
            r = _session.post(ANILIST, json={"query": query, "variables": variables}, timeout=15)
            if r.status_code == 429:
                ra = _parse_retry_after(r.headers.get("Retry-After")) or 5.0
                last_retry_after = ra
                time.sleep(min(ra, 10.0))
                continue
            r.raise_for_status()
            return r.json().get("data") or {}
        except (requests.RequestException, ValueError) as exc:
            if attempt == 2:
                raise ScrapeError(
                    f"AniList request failed ({exc.__class__.__name__})",
                    kind="network_error",
                    retry_after=last_retry_after,
                ) from exc
            time.sleep(1)
    raise ScrapeError("AniList rate limited", kind="network_error", retry_after=last_retry_after)


def strip_html(s: str | None) -> str | None:
    if not s:
        return s
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"\(Source:[^)]*\)\s*$", "", s.strip()).strip()
    return re.sub(r"\n{3,}", "\n\n", s)


def _int(s) -> int | None:
    try:
        m = re.search(r"\d+", str(s))
        return int(m.group(0)) if m else None
    except (TypeError, ValueError):
        return None


def _float(s) -> float | None:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _word_tokens(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (s or "").lower()))


def _title_similarity(query: str, cand_title: str, alt_titles: list[str] | None = None) -> float:
    q_key = normalize_key(query)
    if not q_key:
        return 0.0
    c_key = normalize_key(cand_title or "")
    if c_key == q_key:
        return 1.0
    best = 0.0
    for alt in alt_titles or []:
        ak = normalize_key(alt or "")
        if ak == q_key:
            return 0.96
        if ak:
            best = max(best, _pair_similarity(query, alt, q_key, ak) * 0.96)
    if c_key:
        best = max(best, _pair_similarity(query, cand_title, q_key, c_key))
    return best


def _pair_similarity(a_raw: str, b_raw: str, a_key: str, b_key: str) -> float:
    seq = difflib.SequenceMatcher(None, a_key, b_key).ratio()
    ta, tb = _word_tokens(a_raw), _word_tokens(b_raw)
    jacc = (len(ta & tb) / len(ta | tb)) if (ta and tb) else 0.0
    return 0.55 * seq + 0.45 * jacc


def _type_compatible(kind: str, cand: dict, expected_episodes: int = 0) -> int:
    """Return +1 if compatible, 0 if unknown, -1 if clearly incompatible."""
    mt = (cand.get("media_type") or "").lower()
    if not mt:
        return 0
    if kind == "movie":
        return 1 if mt in ("movie", "film") else (-1 if mt in ("series", "show", "tv", "episode") else 0)
    if kind == "show":
        return 1 if mt in ("series", "show", "tv", "scripted", "animation", "reality", "documentary") else (
            -1 if mt in ("movie", "film") else 0)
    if kind == "anime":
        if mt == "movie" and expected_episodes >= 2:
            return -1
        if mt in ("tv", "tv_short", "ona", "ova", "series", "show", "special"):
            return 1
    return 0


def score_candidate(cand: dict, title: str, year: int | None, kind: str = "show",
                    expected_episodes: int = 0) -> tuple[float, float]:
    """Return (score, title_similarity) for a single search candidate."""
    sim = _title_similarity(title, cand.get("title") or "", cand.get("alt_titles"))
    score = sim * 65.0

    cyear = cand.get("year")
    if year and cyear:
        diff = abs(int(cyear) - int(year))
        if diff == 0:
            score += 25.0
        elif diff == 1:
            score += 10.0
        elif diff == 2:
            score -= 10.0
        else:
            score -= 35.0
    elif year and not cyear:
        score -= 5.0

    compat = _type_compatible(kind, cand, expected_episodes)
    if compat > 0:
        score += 5.0
    elif compat < 0:
        score -= 25.0

    ceps = cand.get("episodes")
    if expected_episodes and isinstance(ceps, int) and ceps > 0:
        if ceps >= expected_episodes:
            score += 5.0
        elif expected_episodes >= 4 and ceps * 2 < expected_episodes:
            score -= 10.0

    return round(score, 2), round(sim, 4)


def evaluate_candidates(cands: list[dict], title: str, year: int | None, kind: str = "show",
                        expected_episodes: int = 0) -> tuple[str, dict | None, list[dict]]:
    """Classify candidates into ('matched'|'ambiguous'|'not_found', best, ranked)."""
    if not cands:
        return "not_found", None, []
    scored = []
    for idx, c in enumerate(cands):
        sc, sim = score_candidate(c, title, year, kind, expected_episodes)
        scored.append((sc, sim, idx, c))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))

    ranked = [{**c, "_score": sc, "_sim": sim} for sc, sim, _i, c in scored]
    best_sc, best_sim, _bi, best = scored[0]
    if best_sim < AMBIGUOUS_MIN_SIM or best_sc < AMBIGUOUS_MIN_SCORE:
        return "not_found", None, ranked

    if len(scored) > 1:
        sec_sc, _sec_sim, _si, sec = scored[1]
        exact_year_win = (
            best_sim >= 0.99
            and year is not None
            and best.get("year") == year
            and not (_title_similarity(title, sec.get("title") or "", sec.get("alt_titles")) >= 0.99 and sec.get("year") == year)
        )
        if not exact_year_win and sec_sc >= 55.0 and (best_sc - sec_sc) < MIN_SEPARATION:
            return "ambiguous", None, ranked

    if best_sc >= AUTO_MATCH_MIN_SCORE and best_sim >= AUTO_MATCH_MIN_SIM:
        return "matched", best, ranked
    return "ambiguous", None, ranked


def _pick(cands: list[dict], title: str, year: int | None, kind: str = "show") -> dict | None:
    status, best, _ = evaluate_candidates(cands, title, year, kind)
    return best if status == "matched" else None


# ====================================================================== movies
def search_movies(query: str, tmdb_key: str = "") -> list[dict]:
    out = []
    if tmdb_key:
        try:
            data = _get(f"{TMDB}/search/movie", params={"api_key": tmdb_key, "query": query}) or {}
            for m in data.get("results", [])[:15]:
                out.append({"source": "tmdb", "id": str(m["id"]), "title": m.get("title"),
                            "alt_titles": [m["original_title"]] if m.get("original_title") else [],
                            "year": _int((m.get("release_date") or "")[:4]),
                            "media_type": "movie",
                            "poster": f"{TMDB_IMG}/w342{m['poster_path']}" if m.get("poster_path") else None,
                            "overview": m.get("overview")})
        except ScrapeError:
            if not out:
                raise
    if not out:
        data = _get(f"{CINEMETA}/catalog/movie/top/search={quote(query)}.json") or {}
        for m in data.get("metas", [])[:15]:
            out.append({"source": "cinemeta", "id": m["id"], "title": m.get("name"),
                        "year": _int(m.get("releaseInfo") or m.get("year")),
                        "media_type": m.get("type") or "movie",
                        "poster": _metahub(m.get("poster"), "poster", "medium"), "overview": None})
    return out


def _metahub(url: str | None, kind: str, size: str) -> str | None:
    if not url:
        return None
    return re.sub(rf"/{kind}/(small|medium|large)/", f"/{kind}/{size}/", url)


def fetch_movie(source: str, ext_id: str, tmdb_key: str = "") -> dict:
    if source == "tmdb":
        if not tmdb_key:
            raise ScrapeError("TMDB API key is required for TMDB lookup", kind="error")
        m = _get(f"{TMDB}/movie/{ext_id}", params={"api_key": tmdb_key, "append_to_response": "credits"})
        if not m:
            raise ScrapeError("not found", kind="not_found")
        crew = (m.get("credits") or {}).get("crew") or []
        return {
            "title": m.get("title"), "year": _int((m.get("release_date") or "")[:4]),
            "overview": m.get("overview"), "genres": [g["name"] for g in m.get("genres", [])],
            "cast_list": [c["name"] for c in ((m.get("credits") or {}).get("cast") or [])[:8]],
            "director": ", ".join(c["name"] for c in crew if c.get("job") == "Director") or None,
            "rating": _float(m.get("vote_average")), "runtime": m.get("runtime"),
            "poster": f"{TMDB_IMG}/w500{m['poster_path']}" if m.get("poster_path") else None,
            "backdrop": f"{TMDB_IMG}/w1280{m['backdrop_path']}" if m.get("backdrop_path") else None,
            "ext_source": "tmdb", "ext_id": str(ext_id), "imdb_id": m.get("imdb_id"),
        }
    data = _get(f"{CINEMETA}/meta/movie/{ext_id}.json") or {}
    m = data.get("meta")
    if not m:
        raise ScrapeError("not found", kind="not_found")
    return {
        "title": m.get("name"), "year": _int(m.get("releaseInfo") or m.get("year")),
        "overview": m.get("description"), "genres": m.get("genres") or m.get("genre") or [],
        "cast_list": (m.get("cast") or [])[:8],
        "director": ", ".join(m.get("director") or []) or None,
        "rating": _float(m.get("imdbRating")), "runtime": _int(m.get("runtime")),
        "poster": _metahub(m.get("poster"), "poster", "medium"),
        "backdrop": _metahub(m.get("background"), "background", "large"),
        "logo": m.get("logo"),
        "ext_source": "cinemeta", "ext_id": m.get("id") or ext_id, "imdb_id": m.get("imdb_id"),
    }


# ====================================================================== tv (TVMaze + Cinemeta series fallback)
def search_shows(query: str) -> list[dict]:
    data = _get(f"{TVMAZE}/search/shows", params={"q": query}) or []
    out = []
    for hit in data[:15]:
        s = hit["show"]
        out.append({"source": "tvmaze", "id": str(s["id"]), "title": s.get("name"),
                    "year": _int((s.get("premiered") or "")[:4]),
                    "media_type": s.get("type") or "series",
                    "poster": (s.get("image") or {}).get("medium"),
                    "overview": strip_html(s.get("summary"))})
    return out


def search_cinemeta_shows(query: str) -> list[dict]:
    data = _get(f"{CINEMETA}/catalog/series/top/search={quote(query)}.json") or {}
    out = []
    for m in data.get("metas", [])[:15]:
        out.append({"source": "cinemeta", "id": m["id"], "title": m.get("name"),
                    "year": _int(m.get("releaseInfo") or m.get("year")),
                    "media_type": m.get("type") or "series",
                    "poster": _metahub(m.get("poster"), "poster", "medium"),
                    "overview": m.get("description")})
    return out


def tvmaze_episodes(show_id: str, absolute: bool) -> list[dict]:
    data = _get(f"{TVMAZE}/shows/{show_id}/episodes") or []
    eps = [e for e in data if e.get("number") is not None]
    eps.sort(key=lambda e: (e.get("season") or 0, e.get("number") or 0))
    seasons = sorted({e["season"] for e in eps})
    out = []
    for idx, e in enumerate(eps, start=1):
        if absolute:
            season, number = 1, idx
        else:
            # TVMaze sometimes uses years as season numbers; renumber 1..n in that case
            season = seasons.index(e["season"]) + 1 if seasons and seasons[0] > 100 else e["season"]
            number = e["number"]
        out.append({"season": season, "number": number, "title": e.get("name"),
                    "overview": strip_html(e.get("summary")),
                    "still": (e.get("image") or {}).get("original") or (e.get("image") or {}).get("medium"),
                    "air_date": e.get("airdate"), "runtime": e.get("runtime")})
    return out


def _tvmaze_backdrop(show_id: str) -> str | None:
    try:
        imgs = _get(f"{TVMAZE}/shows/{show_id}/images") or []
    except ScrapeError:
        return None
    bgs = [i for i in imgs if i.get("type") == "background"]
    bgs.sort(key=lambda i: (not i.get("main"),))
    if bgs:
        return bgs[0]["resolutions"]["original"]["url"]
    return None


def fetch_show(show_id: str, absolute: bool = False) -> tuple[dict, list[dict]]:
    s = _get(f"{TVMAZE}/shows/{show_id}")
    if not s:
        raise ScrapeError("not found", kind="not_found")
    meta = {
        "title": s.get("name"), "year": _int((s.get("premiered") or "")[:4]),
        "overview": strip_html(s.get("summary")), "genres": s.get("genres") or [],
        "rating": _float((s.get("rating") or {}).get("average")),
        "runtime": s.get("averageRuntime") or s.get("runtime"),
        "poster": (s.get("image") or {}).get("original"),
        "backdrop": _tvmaze_backdrop(show_id),
        "ext_source": "tvmaze", "ext_id": str(show_id),
        "imdb_id": (s.get("externals") or {}).get("imdb"), "status": s.get("status"),
    }
    eps = tvmaze_episodes(show_id, absolute)
    meta["total_episodes"] = len(eps)
    return meta, eps


def fetch_cinemeta_show(ext_id: str, absolute: bool = False) -> tuple[dict, list[dict]]:
    data = _get(f"{CINEMETA}/meta/series/{ext_id}.json") or {}
    m = data.get("meta")
    if not m:
        raise ScrapeError("not found", kind="not_found")
    videos = [v for v in (m.get("videos") or []) if (v.get("episode") or v.get("number")) is not None]
    videos.sort(key=lambda v: (v.get("season") or 0, v.get("episode") or v.get("number") or 0))
    eps = []
    for idx, v in enumerate(videos, start=1):
        s_num = v.get("season") if v.get("season") is not None else 1
        e_num = v.get("episode") if v.get("episode") is not None else v.get("number")
        if absolute:
            s_num, e_num = 1, idx
        air = (v.get("firstAired") or v.get("released") or "")[:10] or None
        eps.append({
            "season": int(s_num),
            "number": int(e_num),
            "title": v.get("name") or v.get("title"),
            "overview": v.get("overview") or v.get("description"),
            "still": v.get("thumbnail"),
            "air_date": air,
            "runtime": None,
        })
    meta = {
        "title": m.get("name"),
        "year": _int(m.get("releaseInfo") or m.get("year")),
        "overview": m.get("description"),
        "genres": m.get("genres") or m.get("genre") or [],
        "cast_list": (m.get("cast") or [])[:8],
        "director": ", ".join(m.get("director") or []) or None,
        "rating": _float(m.get("imdbRating")),
        "runtime": _int(m.get("runtime")),
        "poster": _metahub(m.get("poster"), "poster", "medium"),
        "backdrop": _metahub(m.get("background"), "background", "large"),
        "logo": m.get("logo"),
        "ext_source": "cinemeta",
        "ext_id": m.get("id") or ext_id,
        "imdb_id": m.get("imdb_id"),
        "status": m.get("status"),
        "total_episodes": len([e for e in eps if e["season"] != 0]),
    }
    return meta, eps


# ====================================================================== anime (AniList)
_ANI_FIELDS = """
id idMal format status episodes duration averageScore genres description(asHtml:false)
title { romaji english native } synonyms
startDate { year } coverImage { extraLarge large } bannerImage
"""


def search_anime(query: str) -> list[dict]:
    q = "query($s:String){Page(perPage:15){media(search:$s,type:ANIME,sort:SEARCH_MATCH){" + _ANI_FIELDS + "}}}"
    data = _anilist(q, {"s": query})
    out = []
    for m in (data.get("Page") or {}).get("media") or []:
        t = m.get("title") or {}
        out.append({"source": "anilist", "id": str(m["id"]),
                    "title": t.get("english") or t.get("romaji"),
                    "alt_titles": [x for x in (t.get("romaji"), t.get("english"), *(m.get("synonyms") or [])) if x],
                    "year": (m.get("startDate") or {}).get("year"),
                    "media_type": m.get("format"),
                    "episodes": m.get("episodes"),
                    "poster": (m.get("coverImage") or {}).get("large"),
                    "overview": strip_html(m.get("description")), "_raw": m})
    return out


def fetch_anime(anilist_id: str, absolute: bool = True, raw: dict | None = None) -> tuple[dict, list[dict] | None]:
    m = raw
    if m is None:
        q = "query($id:Int){Media(id:$id,type:ANIME){" + _ANI_FIELDS + "}}"
        m = (_anilist(q, {"id": int(anilist_id)}) or {}).get("Media")
    if not m:
        raise ScrapeError("not found", kind="not_found")
    t = m.get("title") or {}
    title = t.get("english") or t.get("romaji")
    year = (m.get("startDate") or {}).get("year")
    meta = {
        "title": title, "year": year, "overview": strip_html(m.get("description")),
        "genres": m.get("genres") or [],
        "rating": (m["averageScore"] / 10.0) if m.get("averageScore") else None,
        "runtime": m.get("duration"),
        "poster": (m.get("coverImage") or {}).get("extraLarge") or (m.get("coverImage") or {}).get("large"),
        "backdrop": m.get("bannerImage"),
        "ext_source": "anilist", "ext_id": str(m["id"]), "total_episodes": m.get("episodes"),
        "status": (m.get("status") or "").replace("_", " ").title() or None,
    }
    # episode titles from TVMaze, matched by title + year and sanity-checked on count
    episodes = None
    names = [x for x in (t.get("english"), t.get("romaji")) if x]
    for name in names:
        try:
            cands = search_shows(name)
        except ScrapeError:
            break
        best = _pick(cands, name, year, kind="show")
        if not best:
            continue
        if year and best.get("year") and abs(best["year"] - year) > 1:
            continue
        try:
            eps = tvmaze_episodes(best["id"], absolute)
        except ScrapeError:
            break
        if m.get("episodes") and absolute and abs(len(eps) - m["episodes"]) > max(3, m["episodes"] * 0.1):
            continue
        # TVMaze lists the broadcast slot (30m); AniList's duration is the real runtime (24m)
        episodes = [{**e, "runtime": None} for e in eps] if meta["runtime"] else eps
        # TVMaze backgrounds are full 16:9 art; AniList banners are thin strips
        meta["backdrop"] = _tvmaze_backdrop(best["id"]) or meta["backdrop"]
        break
    if episodes is None and m.get("episodes") and absolute:
        episodes = [{"season": 1, "number": n} for n in range(1, m["episodes"] + 1)]
    return meta, episodes


# ====================================================================== dispatch
def search(kind: str, query: str, tmdb_key: str = "") -> list[dict]:
    if kind == "movie":
        return search_movies(query, tmdb_key)
    if kind == "anime":
        return search_anime(query)
    return search_shows(query) or search_cinemeta_shows(query)


def fetch(kind: str, cand: dict, numbering: str = "seasons", tmdb_key: str = "") -> tuple[dict, list[dict] | None]:
    absolute = numbering == "absolute"
    src = cand.get("source")
    if kind == "movie":
        return fetch_movie(src, cand["id"], tmdb_key), None
    if src == "anilist":
        return fetch_anime(cand["id"], absolute, cand.get("_raw"))
    if src == "cinemeta":
        return fetch_cinemeta_show(cand["id"], absolute)
    return fetch_show(cand["id"], absolute)


def fetch_by_id(kind: str, ext_source: str, ext_id: str, numbering: str = "seasons",
                tmdb_key: str = "") -> tuple[dict, list[dict] | None]:
    return fetch(kind, {"source": ext_source, "id": ext_id}, numbering, tmdb_key)


def _cached_search(provider: str, query: str, fn, cache: dict | None):
    key = (provider, normalize_key(query))
    if cache is not None and key in cache:
        return cache[key], False
    cands = fn(query)
    if cache is not None:
        cache[key] = cands
    return cands, True


def _providers_for(kind: str, tmdb_key: str) -> list[tuple[str, callable]]:
    if kind == "movie":
        provs = []
        if tmdb_key:
            provs.append(("tmdb", lambda q: _search_tmdb_movies(q, tmdb_key)))
        provs.append(("cinemeta", _search_cinemeta_movies))
        return provs
    if kind == "anime":
        return [("anilist", search_anime), ("tvmaze", search_shows)]
    return [("tvmaze", search_shows), ("cinemeta", search_cinemeta_shows)]


def _search_tmdb_movies(query: str, tmdb_key: str) -> list[dict]:
    data = _get(f"{TMDB}/search/movie", params={"api_key": tmdb_key, "query": query}) or {}
    return [{"source": "tmdb", "id": str(m["id"]), "title": m.get("title"),
             "alt_titles": [m["original_title"]] if m.get("original_title") else [],
             "year": _int((m.get("release_date") or "")[:4]),
             "media_type": "movie",
             "poster": f"{TMDB_IMG}/w342{m['poster_path']}" if m.get("poster_path") else None,
             "overview": m.get("overview")}
            for m in data.get("results", [])[:15]]


def _search_cinemeta_movies(query: str) -> list[dict]:
    data = _get(f"{CINEMETA}/catalog/movie/top/search={quote(query)}.json") or {}
    return [{"source": "cinemeta", "id": m["id"], "title": m.get("name"),
             "year": _int(m.get("releaseInfo") or m.get("year")),
             "media_type": m.get("type") or "movie",
             "poster": _metahub(m.get("poster"), "poster", "medium"), "overview": None}
            for m in data.get("metas", [])[:15]]


def _candidate_queries(media: dict) -> list[str]:
    raw = [media.get("parsed_title"), *(media.get("title_candidates") or [])]
    out: list[str] = []
    seen: set[str] = set()
    for q in raw:
        if not q:
            continue
        k = normalize_key(q)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(q)
        if len(out) >= MAX_TITLE_CANDIDATES:
            break
    return out


def auto_match(media: dict, tmdb_key: str = "", cache: dict | None = None) -> MatchResult:
    """Resolve metadata for a media item with confidence scoring and bounded fallbacks."""
    kind = media["kind"]
    numbering = media.get("numbering") or "seasons"
    year = media.get("parsed_year") or media.get("year")
    expected_eps = int(media.get("owned") or 0)
    queries = _candidate_queries(media)
    primary_query = queries[0] if queries else (media.get("parsed_title") or media.get("title") or "")

    # Reuse confirmed provider ID when refreshing metadata instead of searching again
    if media.get("ext_source") and media.get("ext_id"):
        src, eid = media["ext_source"], str(media["ext_id"])
        if src != "tmdb" or tmdb_key:
            try:
                meta, eps = fetch_by_id(kind, src, eid, numbering, tmdb_key)
                return MatchResult(status="matched", meta=meta, episodes=eps,
                                   query=primary_query, provider=src)
            except ScrapeError as exc:
                if exc.kind == "network_error":
                    return MatchResult(status="network_error", query=primary_query, provider=src,
                                       error=str(exc), retry_after=exc.retry_after)
                # 404 or provider mismatch -> fall back to search

    providers = _providers_for(kind, tmdb_key)
    requests_used = 0
    ambiguous_best: tuple[str, str, list[dict]] | None = None
    last_net_err: ScrapeError | None = None
    last_provider = providers[0][0] if providers else ""

    for prov_name, prov_fn in providers:
        for q in queries:
            if requests_used >= MAX_SEARCH_REQUESTS:
                break
            try:
                cands, did_net = _cached_search(prov_name, q, prov_fn, cache)
                if did_net:
                    requests_used += 1
            except ScrapeError as exc:
                requests_used += 1
                last_net_err = exc
                last_provider = prov_name
                continue

            status, best, ranked = evaluate_candidates(cands, q, year, kind, expected_eps)
            if status == "matched" and best is not None:
                try:
                    meta, eps = fetch(kind, best, numbering, tmdb_key)
                except ScrapeError as exc:
                    if exc.kind == "network_error":
                        last_net_err = exc
                        last_provider = prov_name
                        continue
                    continue
                try:
                    if year and meta.get("year") and abs(int(meta["year"]) - int(year)) == 1:
                        meta["year"] = year
                except (TypeError, ValueError):
                    pass
                return MatchResult(status="matched", meta=meta, episodes=eps,
                                   candidates=ranked[:5], query=q, provider=prov_name)
            if status == "ambiguous" and ambiguous_best is None:
                ambiguous_best = (prov_name, q, ranked[:5])
        if requests_used >= MAX_SEARCH_REQUESTS:
            break

    if ambiguous_best is not None:
        prov_name, q, ranked = ambiguous_best
        return MatchResult(status="ambiguous", candidates=ranked, query=q, provider=prov_name,
                           error="Multiple possible matches; manual selection required")
    if last_net_err is not None:
        return MatchResult(status="network_error", query=primary_query, provider=last_provider,
                           error=str(last_net_err), retry_after=last_net_err.retry_after)
    return MatchResult(status="not_found", query=primary_query, provider=last_provider,
                       error=f"No confident match found for '{primary_query}'")
