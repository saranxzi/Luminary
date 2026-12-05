"""Walks library folders and keeps the database in step with what is on disk.

Every file is re-resolved on every scan (filename parsing is cheap), so a changed folder
category, a per-title override, or a smarter parser reconciles existing items and watch
history automatically. Only files whose assignment or size/mtime/parse changed touch the DB.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config
from .db import Database
from .parser import KIND_MOVIE, ParsedFile, normalize_key, parse_path

SKIP_DIRS = {"$recycle.bin", "system volume information", "__pycache__", "node_modules"}
SAMPLE_MAX_BYTES = 300 * 1024 * 1024


@dataclass
class ScanResult:
    added: int = 0      # files seen for the first time
    moved: int = 0      # known files re-filed (category change, override, parser improvement)
    removed: int = 0
    unchanged: int = 0
    total: int = 0


def iter_video_files(root: str):
    app_dir = os.path.normcase(str(config.APP_DIR))
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and d.lower() not in SKIP_DIRS
                       and not os.path.normcase(os.path.join(dirpath, d)).startswith(app_dir)]
        for f in filenames:
            if os.path.splitext(f)[1].lower() not in config.VIDEO_EXTS:
                continue
            full = os.path.join(dirpath, f)
            if "sample" in f.lower():
                try:
                    if os.path.getsize(full) < SAMPLE_MAX_BYTES:
                        continue
                except OSError:
                    continue
            yield full


def _norm_folders(folders) -> list[dict]:
    return [{"path": f, "kind": "auto"} if isinstance(f, str) else f for f in folders]


def _contains(folder: str, path: str) -> bool:
    nf, np = os.path.normcase(folder), os.path.normcase(path)
    return np == nf or np.startswith(os.path.join(nf, ""))


def classify(path: str, folders: list[dict], overrides: dict[str, str] | None = None):
    """(root, forced kind) for a file: the most specific override beats the folder category."""
    root = kind = None
    for f in _norm_folders(folders):
        if _contains(f["path"], path) and (root is None or len(f["path"]) > len(root)):
            root, kind = f["path"], (f["kind"] if f["kind"] != "auto" else None)
    best = None
    for pre, okind in (overrides or {}).items():
        if _contains(pre, path) and (best is None or len(pre) > len(best[0])):
            best = (pre, okind)
    if best:
        kind = best[1]
        if best[0] != path and os.path.isdir(best[0]) and kind != KIND_MOVIE:
            root = str(Path(best[0]).parent)  # the overridden folder is the series folder
    return root, kind


def media_key(pf: ParsedFile, path: str, by_key: dict[str, dict] | None = None,
              scanned_folders: dict[tuple[str, str], str] | None = None) -> str:
    if pf.kind == KIND_MOVIE:
        return f"movie:{os.path.normcase(path)}"
    if scanned_folders and pf.show_folder:
        existing_key = scanned_folders.get((pf.kind, os.path.normcase(pf.show_folder)))
        if existing_key:
            return existing_key
    base = f"series:{normalize_key(pf.title)}"
    if by_key and pf.year:
        existing = by_key.get(base)
        if existing and existing["kind"] == pf.kind and existing.get("parsed_year"):
            if abs(int(existing["parsed_year"]) - int(pf.year)) >= 2:
                if os.path.normcase(existing.get("folder") or "") != os.path.normcase(pf.show_folder or ""):
                    return f"{base}:{pf.year}"
    return base


def _target(pf: ParsedFile) -> tuple:
    if pf.kind == KIND_MOVIE:
        return None, None, None, 0
    return pf.season, pf.episode, pf.episode_end, int(pf.absolute)


def scan(db: Database, folders, progress: Callable[[str, int, int], None] | None = None,
         overrides: dict[str, str] | None = None) -> ScanResult:
    folders = _norm_folders(folders)
    res = ScanResult()
    known = db.known_files()
    index = db.media_index()
    by_key = {m["key"]: m for m in index}
    by_id = {m["id"]: m for m in index}
    scanned_folders: dict[tuple[str, str], str] = {}
    found = list(dict.fromkeys(p for f in folders if os.path.isdir(f["path"]) for p in iter_video_files(f["path"])))
    res.total = len(found)
    seen: set[str] = set()
    for i, path in enumerate(found):
        if progress and (i % 10 == 0 or i == res.total - 1):
            progress(Path(path).name, i + 1, res.total)
        try:
            st = os.stat(path)
        except OSError:
            continue
        root, forced = classify(path, folders, overrides)
        pf = parse_path(path, root, forced)
        if pf is None:  # extras (trailers, featurettes…)
            continue
        seen.add(path)
        key, target = media_key(pf, path, by_key, scanned_folders), _target(pf)
        prev = known.get(path)
        item = by_key.get(key)
        if (prev and item and prev["media_id"] == item["id"] and prev["size"] == st.st_size
                and abs((prev["mtime"] or 0) - st.st_mtime) < 1
                and (prev["season"], prev["episode"], prev["episode_end"], prev["absolute"]) == target
                and (forced is None or item["kind"] == pf.kind)
                and item.get("parse_signature") == pf.parse_signature):
            if pf.kind != KIND_MOVIE and pf.show_folder:
                scanned_folders[(pf.kind, os.path.normcase(pf.show_folder))] = key
            res.unchanged += 1
            continue

        folder = str(Path(path).parent) if pf.kind == KIND_MOVIE else pf.show_folder
        mid: int
        prev_m = by_id.get(prev["media_id"]) if prev else None
        if prev_m and prev_m["key"] != key and pf.kind != KIND_MOVIE and prev_m["kind"] != KIND_MOVIE:
            same_folder = os.path.normcase(prev_m.get("folder") or "") == os.path.normcase(folder or "")
            if item is None and same_folder:
                mid = db.reconcile_media(
                    prev_m["id"], key, pf.kind, pf.title, pf.year, folder,
                    force_kind=forced is not None,
                    title_candidates=pf.title_candidates,
                    parse_signature=pf.parse_signature,
                )
                by_key.pop(prev_m["key"], None)
                prev_m.update(key=key, parsed_title=pf.title, parsed_year=pf.year,
                              folder=folder, parse_signature=pf.parse_signature)
                if forced is not None:
                    prev_m["kind"] = pf.kind
                by_key[key] = prev_m
            elif item is not None and item["id"] != prev_m["id"] and same_folder:
                mid = db.merge_media(prev_m["id"], item["id"])
                by_key.pop(prev_m["key"], None)
                by_id.pop(prev_m["id"], None)
                for row in known.values():
                    if row["media_id"] == prev_m["id"]:
                        row["media_id"] = mid
            else:
                mid = db.upsert_media(
                    key, pf.kind, pf.title, pf.year, folder,
                    force_kind=forced is not None,
                    title_candidates=pf.title_candidates,
                    parse_signature=pf.parse_signature,
                )
        else:
            mid = db.upsert_media(
                key, pf.kind, pf.title, pf.year, folder,
                force_kind=forced is not None,
                title_candidates=pf.title_candidates,
                parse_signature=pf.parse_signature,
            )

        if key not in by_key or by_key[key]["id"] != mid:
            row = {
                "id": mid,
                "key": key,
                "kind": pf.kind,
                "title": pf.title,
                "parsed_title": pf.title,
                "parsed_year": pf.year,
                "folder": folder,
                "parse_signature": pf.parse_signature,
            }
            by_key[key] = row
            by_id[mid] = row
        else:
            row = by_key[key]
            row["parse_signature"] = pf.parse_signature
            if forced is not None:
                row["kind"] = pf.kind
        if pf.kind != KIND_MOVIE and folder:
            scanned_folders[(pf.kind, os.path.normcase(folder))] = key

        db.add_file(path, st.st_size, st.st_mtime, mid, *target[:3], absolute=bool(target[3]))
        if prev:
            res.moved += 1
        else:
            res.added += 1
    gone = [p for p in known if p not in seen]
    db.remove_files(gone)
    db.finish_scan()
    res.removed = len(gone)
    return res
