"""Path → (kind, title, season, episode) resolution for movies, TV shows and anime.

Uses GuessIt as the primary structured release-name parser, backed by custom
rules for anime numbering, specials, multi-episode patterns, and Kodi/Jellyfin
folder conventions. Only the path is used — no network.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePath

try:
    from guessit import guessit as _guessit_parse
except ImportError:  # pragma: no cover - guessit is in requirements.txt
    _guessit_parse = None

KIND_MOVIE, KIND_SHOW, KIND_ANIME = "movie", "show", "anime"
SERIES_KINDS = (KIND_SHOW, KIND_ANIME)

_CATEGORY_DIRS = {
    "movies": KIND_MOVIE, "movie": KIND_MOVIE, "films": KIND_MOVIE, "film": KIND_MOVIE,
    "shows": KIND_SHOW, "tv": KIND_SHOW, "tv shows": KIND_SHOW, "tvshows": KIND_SHOW, "series": KIND_SHOW,
    "anime": KIND_ANIME, "animes": KIND_ANIME,
}
_GENERIC_DIRS = set(_CATEGORY_DIRS) | {
    "downloads", "download", "videos", "video", "media", "library", "inbox", "new", "unsorted", "incoming",
}
_GENERIC_MOVIE_NAMES = {"movie", "film", "feature", "main", "video"}
_EXTRAS_DIRS = {
    "extras", "extra", "featurettes", "featurette", "behind the scenes", "deleted scenes", "interviews",
    "scenes", "shorts", "trailers", "trailer", "samples", "sample", "other", "backdrops", "theme-music",
    "clips", "bonus",
}
_EXTRAS_SUFFIX_RE = re.compile(
    r"[-_. ](?:trailer|sample|featurette|behindthescenes|deleted|deletedscene|interview|scene|short|other|extra)$",
    re.I)

_JUNK = [
    r"\d{3,4}[pi]", r"[248]k", r"uhd", r"hdr10\+?", r"hdr", r"dv", r"dovi", r"sdr",
    r"[xh]\.?26[45]", r"hevc", r"avc", r"av1", r"xvid", r"divx", r"vp9",
    r"1[02][ ._-]?bits?", r"8[ ._-]?bits?", r"hi10p?",
    r"flac", r"aac(?:[ ._]?\d\.\d)?", r"e?-?ac-?3", r"ddp?\+?(?:[ ._]?\d\.\d)?", r"dts(?:-?hd)?(?:[ ._]?ma)?",
    r"truehd", r"atmos", r"opus", r"mp3", r"lpcm", r"\d\.\d",
    r"blu-?ray", r"bd(?:rip|remux)?", r"brrip", r"web-?dl", r"web-?rip", r"web", r"hdtv", r"hdrip",
    r"dvd(?:rip|scr)?", r"remux", r"amzn", r"nf", r"dsnp", r"hmax", r"atvp", r"cr",
    r"remastered", r"extended", r"unrated", r"uncut", r"directors?[ ._]?cut", r"proper", r"repack", r"limited",
    r"imax", r"multi", r"dual(?:[ ._-]?audio)?", r"subbed", r"dubbed", r"internal", r"complete",
]
_JUNK_RE = re.compile(r"(?<![a-z0-9])(?:" + "|".join(_JUNK) + r")(?![a-z0-9])", re.I)
_BRACKETS_RE = re.compile(r"\[[^\]]*\]|\{[^}]*\}")
_BRACKET_EP_RE = re.compile(r"\[(\d{1,4})(?:v\d)?\]")       # "[Group] Title [05][1080p]"
_GROUP_TAG_RE = re.compile(r"^\s*\[[^\]]+\]")               # leading release-group tag (anime style)
_PAREN_YEAR_RE = re.compile(r"\((19\d{2}|20\d{2})\)")
_YEAR_RE = re.compile(r"(?<![0-9])(19[2-9]\d|20[0-4]\d)(?![0-9])")
_TRAILING_GROUP_RE = re.compile(r"-[A-Za-z0-9]+$")          # "...x265-GalaxyRG265"

_SEASON_DIR_RE = re.compile(
    r"(?<![a-z0-9])(?:season|series|saison|staffel|temporada)[ ._-]*(\d{1,3})(?![0-9])"
    r"|(?<![a-z0-9])s(\d{1,3})(?![0-9a-z])",
    re.I,
)
_SPECIALS_DIR_RE = re.compile(r"^(?:specials?|ova|ovas|oad|omake)$", re.I)

_NUM_END = r"(?:v\d)?(?![0-9])"  # optional "v2" revision suffix, then no more digits

# ---- episode rules: (name, regex, gives_season). Order matters: strict → optimistic.
_RULES: list[tuple[str, re.Pattern, bool]] = [
    # S01E02, S01 E02, S01.E02, S01E02E03, S01E02-E03, S01E02-03
    ("sxe", re.compile(r"(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,4})(?:(?:[ ._]*-[ ._]*e?|[ ._]*e)(\d{1,4}))*"
                       + _NUM_END, re.I), True),
    # Season 1 Episode 2 / Season 1, Ep 2
    ("words", re.compile(r"season[ ._-]*(\d{1,3})[ ._,-]*(?:episode|ep)[ ._-]*(\d{1,4})" + _NUM_END, re.I), True),
    # 1x02, 1x02-1x03
    ("nxn", re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?:[ ._]*-[ ._]*(?:\d{1,2}x)?(\d{2,3}))?" + _NUM_END,
                       re.I), True),
    # anime: "Title S2 - 05", "Title 2nd Season - 05"
    ("anime_season", re.compile(r"(?<![a-z0-9])(?:s(\d{1,2})|(\d{1,2})(?:st|nd|rd|th)[ ._]+season)[ ._]+-[ ._]+(\d{1,4})"
                                + _NUM_END, re.I), True),
    # Episode 5, Ep05, Ep.5, E05, E05-E06
    ("ep", re.compile(r"(?<![a-z0-9])(?:episode|ep|e)[ ._-]*(\d{1,4})(?:[ ._]*-[ ._]*(?:episode|ep|e)?[ ._]*(\d{1,4}))?"
                      + _NUM_END, re.I), False),
    # optimistic: "Title - 07", "Title - 07 - Name", "Title - 07v2"
    ("dash", re.compile(r"[ ._]-[ ._]*(\d{1,4})" + _NUM_END + r"(?:[ ._]*-[ ._]*(\d{1,4})" + _NUM_END + r")?"), False),
    # optimistic: leading "07 - Name" / "07.mkv" or bare "Bleach 001"
    ("bare", re.compile(r"(?<![a-z0-9.])(\d{1,4})" + _NUM_END + r"(?![a-z])", re.I), False),
]
_STRICT = {"sxe", "words", "nxn", "anime_season", "ep"}


@dataclass(frozen=True)
class ParsedFile:
    kind: str
    title: str
    year: int | None = None
    season: int | None = None        # 0 = specials; None for movies
    episode: int | None = None       # None for movies and unnumbered extras in a series
    episode_end: int | None = None   # multi-episode files (S01E01-E02)
    absolute: bool = False           # number counts across the whole series (anime-style)
    show_folder: str | None = None   # folder that groups the series (for "open folder")
    title_candidates: tuple[str, ...] = ()
    quality: str | None = None
    source: str | None = None
    video_codec: str | None = None
    audio: str | None = None
    release_group: str | None = None
    parse_signature: str = ""


@dataclass(frozen=True)
class _Episode:
    season: int | None
    episode: int
    episode_end: int | None
    start: int           # where the episode marker begins (title is what precedes it)
    rule: str


@dataclass(frozen=True)
class _ReleaseInfo:
    title: str | None
    alt_title: str | None
    year: int | None
    season: int | None
    episode: int | None
    episode_end: int | None
    media_type: str | None
    quality: str | None
    source: str | None
    video_codec: str | None
    audio: str | None
    release_group: str | None
    country: str | None


# ----------------------------------------------------------------------------- text helpers
def _seps(s: str) -> str:
    """Underscores and dots act as word separators in release names ("Mr. Robot" stays readable)."""
    s = s.replace("_", " ")
    if s.count(".") >= 2 or (" " not in s and "." in s):
        s = re.sub(r"(?<!\s[A-Z])\.(?!\s)", " ", s)
    return s


def _blank_junk(s: str) -> str:
    """Replace quality tags with spaces of equal length so match offsets stay valid."""
    return _JUNK_RE.sub(lambda m: " " * len(m.group(0)), s)


def _strip_tech_parens(s: str) -> str:
    """Strip parenthesized blocks that contain technical release tags (not meaningful title text)."""
    def repl(m: re.Match) -> str:
        inner = m.group(1)
        return " " if _JUNK_RE.search(inner) else m.group(0)
    return re.sub(r"\(([^)]*)\)", repl, s)


def clean_title(raw: str) -> str:
    s = _BRACKETS_RE.sub(" ", raw)
    s = _strip_tech_parens(s)
    s = _JUNK_RE.sub(" ", _seps(s))
    s = re.sub(r"\(\s*\)|[()]", " ", s)
    return re.sub(r"\s{2,}", " ", s).strip(" -._,")


def normalize_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def _is_year(num: str) -> bool:
    return len(num) == 4 and _YEAR_RE.fullmatch(num) is not None


def _is_generic_title(t: str | None) -> bool:
    if not t:
        return True
    low = re.sub(r"\s+", " ", t.strip()).lower()
    if low in _GENERIC_DIRS or low in _GENERIC_MOVIE_NAMES:
        return True
    if _SPECIALS_DIR_RE.match(low):
        return True
    if re.fullmatch(r"(?:season|series|saison|staffel|temporada|s)\s*\d{1,3}", low):
        return True
    return False


def _guessit_extract(text: str, media_type: str | None = None) -> _ReleaseInfo:
    if _guessit_parse is None or not text.strip():
        return _ReleaseInfo(None, None, None, None, None, None, None, None, None, None, None, None, None)
    opts = {"type": media_type} if media_type in ("movie", "episode") else {}
    try:
        g = _guessit_parse(text, opts)
    except Exception:
        return _ReleaseInfo(None, None, None, None, None, None, None, None, None, None, None, None, None)

    def _first_str(val) -> str | None:
        if isinstance(val, list):
            val = val[0] if val else None
        return str(val).strip() if val is not None and str(val).strip() else None

    title = _first_str(g.get("title"))
    alt_title = _first_str(g.get("alternative_title"))
    country_obj = g.get("country")
    country = None
    if country_obj is not None:
        if isinstance(country_obj, list):
            country_obj = country_obj[0]
        country = getattr(country_obj, "alpha2", None) or str(country_obj)
        if country and len(country) > 4:
            country = None

    year = g.get("year")
    if isinstance(year, list):
        year = year[0] if year else None
    year = int(year) if isinstance(year, int) else None

    season = g.get("season")
    if isinstance(season, list):
        season = season[0] if season else None
    season = int(season) if isinstance(season, int) else None

    ep_val = g.get("episode")
    ep_end = None
    if isinstance(ep_val, list):
        nums = sorted(int(x) for x in ep_val if isinstance(x, int))
        episode = nums[0] if nums else None
        ep_end = nums[-1] if len(nums) > 1 and nums[-1] > nums[0] else None
    elif isinstance(ep_val, int):
        episode = ep_val
    else:
        episode = None

    audio_parts = [x for x in (_first_str(g.get("audio_codec")), _first_str(g.get("audio_channels"))) if x]
    audio = " ".join(audio_parts) or None
    return _ReleaseInfo(
        title=title,
        alt_title=alt_title,
        year=year,
        season=season,
        episode=episode,
        episode_end=ep_end,
        media_type=_first_str(g.get("type")),
        quality=_first_str(g.get("screen_size")),
        source=_first_str(g.get("source")),
        video_codec=_first_str(g.get("video_codec")),
        audio=audio,
        release_group=_first_str(g.get("release_group")),
        country=country,
    )


def _guessit_full_title(info: _ReleaseInfo, raw_text: str) -> str | None:
    """Reconstruct a full title from GuessIt output without dropping meaningful parts."""
    if not info.title:
        return None
    title = info.title
    # Preserve subtitle split (e.g. "2001 - A Space Odyssey" -> title="2001", alt="A Space Odyssey")
    if info.alt_title and normalize_key(info.alt_title) not in normalize_key(title):
        # Check if raw text had ":" or " - " joining them before any season/year marker
        combined = f"{title} {info.alt_title}"
        if normalize_key(combined) in normalize_key(raw_text):
            title = f"{title}: {info.alt_title}" if ":" in raw_text else combined
    # Preserve country suffix when it appeared explicitly in the title (e.g. "The Office US" / "The Office (US)")
    if info.country and re.search(rf"\b{re.escape(info.country)}\b", _seps(raw_text), re.I):
        if not re.search(rf"\b{re.escape(info.country)}\b", title, re.I):
            title = f"{title} {info.country.upper()}"
    # Preserve meaningful non-tech parenthesized subtitles stripped into release_group by GuessIt
    if info.release_group and re.search(rf"\({re.escape(info.release_group)}\)", raw_text):
        if not _JUNK_RE.search(info.release_group) and re.search(
            rf"\({re.escape(info.release_group)}\).*(?:19\d{{2}}|20\d{{2}})", raw_text
        ):
            title = f"{title} ({info.release_group})"
    return title.strip() or None


def folder_title(name: str) -> tuple[str, int | None]:
    """'Bleach [BD] [1080p]' -> ('Bleach', None); '[2004] [Season 1] Bleach' -> ('Bleach', 2004)."""
    info = _guessit_extract(name, "episode")
    m = re.search(r"[\[(](19\d{2}|20\d{2})[\])]", name) or _YEAR_RE.search(name)
    year = info.year or (int(m.group(1)) if m else None)
    gtitle = _guessit_full_title(info, name)
    if gtitle and not _is_generic_title(gtitle):
        return gtitle, year
    s = _SEASON_DIR_RE.sub(" ", _BRACKETS_RE.sub(" ", name))
    s = _YEAR_RE.sub(" ", clean_title(s))
    return re.sub(r"\s{2,}", " ", s).strip(" -._"), year


def _season_of_folder(name: str) -> int | None:
    if _SPECIALS_DIR_RE.match(name.strip()):
        return 0
    m = _SEASON_DIR_RE.search(name)
    return int(m.group(1) or m.group(2)) if m else None


# ----------------------------------------------------------------------------- episode detection
def _prepare(stem: str) -> str:
    s = _BRACKET_EP_RE.sub(lambda m: f" - {m.group(1)} ", stem)   # [05] -> " - 05 "
    s = _BRACKETS_RE.sub(lambda m: " " * len(m.group(0)), s)
    return _blank_junk(_seps(s))


def find_episode(stem: str, optimistic: bool, show_kind: str | None = None,
                 folder_season: int | None = None) -> _Episode | None:
    text = _prepare(stem)
    for name, rx, gives_season in _RULES:
        if name not in _STRICT and not optimistic:
            break
        for m in rx.finditer(text):
            g = [x for x in m.groups()]
            if name == "anime_season":
                season, ep, end = int(g[0] or g[1]), int(g[2]), None
            elif gives_season:
                season, ep = int(g[0]), int(g[1])
                end = int(g[2]) if len(g) > 2 and g[2] else None
            else:
                if _is_year(g[0]):
                    continue
                season, ep, end = None, int(g[0]), (int(g[1]) if len(g) > 1 and g[1] else None)
                if name == "bare" and show_kind == KIND_SHOW and folder_season and len(g[0]) in (3, 4) \
                        and g[0].startswith(str(folder_season)) and len(g[0]) - len(str(folder_season)) == 2:
                    season, ep = folder_season, int(g[0][len(str(folder_season)):])  # Kodi "101" style
            if end is not None and end <= ep:
                end = None
            return _Episode(season, ep, end, m.start(), name)
    return None


# ----------------------------------------------------------------------------- resolution
def _rel_parts(p: PurePath, root: str | None) -> list[str]:
    if root:
        try:
            return list(p.parent.relative_to(PurePath(root)).parts)
        except ValueError:
            pass
    return list(p.parent.parts[1:])


def is_extra(path: str, root: str | None = None) -> bool:
    p = PurePath(path)
    return any(d.lower() in _EXTRAS_DIRS for d in _rel_parts(p, root)) or bool(_EXTRAS_SUFFIX_RE.search(p.stem))


def _dedup_candidates(items: list[str | None]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        if not raw:
            continue
        t = re.sub(r"\s{2,}", " ", raw).strip(" -._,")
        if not t or _is_generic_title(t):
            continue
        k = normalize_key(t)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(t)
    return tuple(out)


def _signature(path: str, root: str | None, force_kind: str | None,
               title: str, year: int | None, kind: str, candidates: tuple[str, ...]) -> str:
    payload = "|".join([
        "v2",
        force_kind or "",
        kind,
        title,
        str(year or ""),
        "|".join(candidates),
    ])
    return hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()[:16]


def _pick_meta(*infos: _ReleaseInfo) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    def first(attr: str) -> str | None:
        for i in infos:
            v = getattr(i, attr, None)
            if v:
                return v
        return None
    return first("quality"), first("source"), first("video_codec"), first("audio"), first("release_group")


def parse_path(path: str, root: str | None = None, force_kind: str | None = None) -> ParsedFile | None:
    """Resolve a video file. Returns None for extras (trailers, featurettes, samples…).

    ``root`` is the library folder the file was found in; ``force_kind`` is that folder's
    category (or a per-title override) and is never second-guessed.
    """
    p = PurePath(path)
    if is_extra(path, root):
        return None
    parts = _rel_parts(p, root)
    stem = _TRAILING_GROUP_RE.sub("", p.stem) if _JUNK_RE.search(p.stem[-24:]) else p.stem
    force_kind = force_kind if force_kind in (KIND_MOVIE, KIND_SHOW, KIND_ANIME) else None

    # Walk folders upward: season folders, then show folder, stopping at category folder
    category = None
    folder_season = season_year = None
    show_dir_index = None
    season_dir_indices: list[int] = []
    for i in range(len(parts) - 1, -1, -1):
        name = parts[i]
        if name.lower() in _CATEGORY_DIRS:
            category = _CATEGORY_DIRS[name.lower()]
            break
        s = _season_of_folder(name)
        if s is not None:
            season_dir_indices.append(i)
            if folder_season is None:
                folder_season, season_year = s, folder_title(name)[1]
            continue
        if show_dir_index is None:
            show_dir_index = i
    hint = force_kind or category

    if hint == KIND_MOVIE:
        return _movie(p, stem, parts, path, root, force_kind)

    in_series_context = hint in SERIES_KINDS or folder_season is not None
    ep = find_episode(stem, optimistic=in_series_context, show_kind=hint, folder_season=folder_season)
    if ep is None and not in_series_context:
        if _GROUP_TAG_RE.match(stem):
            ep = find_episode(stem, optimistic=True)
            if ep is None or ep.rule not in ("dash", "anime_season", "ep", "sxe"):
                ep = None
        if ep is None:
            g_probe = _guessit_extract(p.name)
            if g_probe.media_type == "episode" and (g_probe.season is not None or g_probe.episode is not None):
                ep = _Episode(g_probe.season, g_probe.episode or 1, g_probe.episode_end, len(stem), "guessit")
            else:
                return _movie(p, stem, parts, path, root, force_kind)

    kind = hint if hint in SERIES_KINDS else (KIND_ANIME if _GROUP_TAG_RE.match(stem) else KIND_SHOW)

    # Parse filename, immediate/season folder, and parent show folder independently
    file_info = _guessit_extract(p.name, "episode")
    prefix = stem[: ep.start] if ep else stem
    prefix_title = clean_title(_YEAR_RE.sub(" ", prefix))
    guess_file_title = _guessit_full_title(file_info, p.name)
    # Prefer GuessIt title on standard shows, but keep prefix_title when GuessIt mis-splits numbers (e.g. "Mob Psycho 100")
    if guess_file_title and prefix_title and normalize_key(prefix_title).startswith(normalize_key(guess_file_title)) \
            and len(normalize_key(prefix_title)) > len(normalize_key(guess_file_title)) \
            and re.search(r"\b\d+\b", prefix_title):
        file_title = prefix_title
    else:
        file_title = guess_file_title or prefix_title
    if _is_generic_title(file_title):
        file_title = ""
    file_year = file_info.year or _year_in(prefix)

    folder_info = _ReleaseInfo(None, None, None, None, None, None, None, None, None, None, None, None, None)
    folder_cand = ""
    folder_year = None
    show_folder = None
    if show_dir_index is not None and not _is_generic_title(parts[show_dir_index]):
        folder_info = _guessit_extract(parts[show_dir_index], "episode")
        folder_cand, folder_year = folder_title(parts[show_dir_index])
        fk, sk = normalize_key(folder_cand), normalize_key(file_title)
        if hint in SERIES_KINDS or not sk or (fk and (fk in sk or sk in fk)):
            up = len(parts) - 1 - show_dir_index
            show_folder = str(p.parent if up == 0 else p.parent.parents[up - 1])
        else:
            folder_cand = ""

    season_folder_cand = ""
    season_folder_info = _ReleaseInfo(None, None, None, None, None, None, None, None, None, None, None, None, None)
    season_folder_year = None
    season_folder_path = None
    for idx in season_dir_indices:
        seg = parts[idx]
        sinfo = _guessit_extract(seg, "episode")
        stitle, syear = folder_title(seg)
        if stitle and not _is_generic_title(stitle):
            season_folder_cand, season_folder_info, season_folder_year = stitle, sinfo, syear
            up = len(parts) - 1 - idx
            season_folder_path = str(p.parent if up == 0 else p.parent.parents[up - 1])
            break

    # Evidence-based title selection
    title, year = "", season_year
    if folder_cand:
        title, year = folder_cand, folder_year or year or file_year
    elif file_title and season_folder_cand:
        fk, sk = normalize_key(season_folder_cand), normalize_key(file_title)
        # Prefer cleaner evidence when a noisy season folder disagrees with a clear filename title
        if fk == sk or fk in sk or sk in fk:
            title = file_title if len(sk) <= len(fk) else season_folder_cand
        else:
            title = file_title
        year = file_year or season_folder_year or year
    elif season_folder_cand:
        title, year = season_folder_cand, season_folder_year or year
    elif file_title:
        title, year = file_title, file_year or year

    if not show_folder:
        if season_folder_path and (not folder_cand) and season_folder_cand:
            show_folder = season_folder_path
        elif root and force_kind and not title:
            title, ryear = folder_title(PurePath(root).name)
            year = year or ryear
            show_folder = str(root)
    if not title and root and force_kind:
        title, ryear = folder_title(PurePath(root).name)
        year = year or ryear
        show_folder = show_folder or str(root)

    title = title or clean_title(stem)
    show_folder = show_folder or str(p.parent)

    candidates = _dedup_candidates([
        title,
        file_title,
        prefix_title,
        folder_cand,
        season_folder_cand,
        file_info.title,
        folder_info.title,
        season_folder_info.title,
    ])
    quality, source, vcodec, audio, rgroup = _pick_meta(file_info, folder_info, season_folder_info)
    sig = _signature(path, root, force_kind, title, year, kind, candidates)

    if ep is None:  # unnumbered file inside a series -> Specials
        return ParsedFile(kind, title, year, 0, None, None, False, show_folder,
                          candidates, quality, source, vcodec, audio, rgroup, sig)

    season = ep.season if ep.season is not None else folder_season
    absolute = ep.season is None and (folder_season in (None, 1)) and (kind == KIND_ANIME or folder_season is None)
    if season is None:
        season = 1
    return ParsedFile(kind, title, year, season, ep.episode, ep.episode_end, absolute, show_folder,
                      candidates, quality, source, vcodec, audio, rgroup, sig)


def _year_in(s: str) -> int | None:
    m = _PAREN_YEAR_RE.search(s)
    if m:
        return int(m.group(1))
    years = [y for y in _YEAR_RE.finditer(_seps(s)) if y.start() > 0]
    return int(years[-1].group(1)) if years else None


def _movie(p: PurePath, stem: str, parts: list[str], path: str, root: str | None,
           force_kind: str | None) -> ParsedFile:
    norm = _seps(stem)
    info = _guessit_extract(p.name, "movie")
    gtitle = _guessit_full_title(info, p.name)
    m = _PAREN_YEAR_RE.search(stem)
    if m:
        raw_year, raw_title = int(m.group(1)), clean_title(stem[: m.start()])
    else:
        years = [y for y in _YEAR_RE.finditer(norm) if y.start() > 0]
        raw_year = int(years[-1].group(1)) if years else None
        raw_title = clean_title(norm[: years[-1].start()]) if years else clean_title(stem)

    # Forced movie category on a file carrying an episode marker ("The Office S01E01.mkv")
    if force_kind == KIND_MOVIE and not raw_year and info.season is not None and info.episode is not None \
            and not _JUNK_RE.search(stem) and normalize_key(raw_title) != normalize_key(gtitle or ""):
        title, year = raw_title, None
    else:
        title = gtitle or raw_title
        year = info.year or raw_year

    folder_cand, folder_year = "", None
    folder_info = _ReleaseInfo(None, None, None, None, None, None, None, None, None, None, None, None, None)
    if parts and parts[-1].lower() not in _GENERIC_DIRS:
        folder_info = _guessit_extract(parts[-1], "movie")
        folder_cand = _guessit_full_title(folder_info, parts[-1]) or ""
        if not folder_cand:
            folder_cand, folder_year = folder_title(parts[-1])
        else:
            folder_year = folder_info.year or folder_title(parts[-1])[1]
        if (not title or title.lower() in _GENERIC_MOVIE_NAMES or (folder_cand and folder_year and (year is None or len(title) <= 3))) \
                and folder_cand and not _is_generic_title(folder_cand):
            title, year = folder_cand, folder_year or year

    title = title or clean_title(stem)
    candidates = _dedup_candidates([title, raw_title, folder_cand, info.title, folder_info.title])
    quality, source, vcodec, audio, rgroup = _pick_meta(info, folder_info)
    sig = _signature(path, root, force_kind, title, year, KIND_MOVIE, candidates)
    return ParsedFile(KIND_MOVIE, title, year, None, None, None, False, None,
                      candidates, quality, source, vcodec, audio, rgroup, sig)
