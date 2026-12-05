import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.db import Database  # noqa: E402
from core.scanner import scan  # noqa: E402


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "Media"
        self.db = Database(Path(self.tmp.name) / "t.db")
        files = [
            "Movies/500 Days of Summer (2009)  [1080p x265 10bit FS69 Joy].mkv",
            "Movies/Memento.2000.REMASTERED.1080p.BluRay.DDP5.1.x265.10bit-GalaxyRG265.mkv",
            "Anime/Bleach [BD] [1080p] [HEVC]/[2004] [Season 1] Bleach/Bleach 001 1080p HEVC 10 bit FLAC.mkv",
            "Anime/Bleach [BD] [1080p] [HEVC]/[2004] [Season 1] Bleach/Bleach 002 1080p HEVC 10 bit FLAC.mkv",
            "Anime/Bleach [BD] [1080p] [HEVC]/[2004] [Season 1] Bleach/Bleach 366 1080p HEVC 10 bit FLAC.mkv",
            "Shows/Breaking Bad/Season 1/Breaking.Bad.S01E01.mkv",
            "Shows/Breaking Bad/Season 1/notes.txt",
        ]
        for f in files:
            p = self.root / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")

    def tearDown(self):
        self.db.shutdown()
        self.tmp.cleanup()

    def test_full_then_incremental(self):
        r = scan(self.db, [str(self.root)])
        self.assertEqual((r.total, r.added), (6, 6))
        lib = {m["title"]: m for m in self.db.library()}
        self.assertEqual(set(lib), {"500 Days of Summer", "Memento", "Bleach", "Breaking Bad"})
        self.assertEqual(lib["Bleach"]["kind"], "anime")
        self.assertEqual(lib["Bleach"]["numbering"], "absolute")
        self.assertEqual(lib["Bleach"]["owned"], 3)
        self.assertEqual(lib["Breaking Bad"]["kind"], "show")

        r = scan(self.db, [str(self.root)])
        self.assertEqual((r.added, r.unchanged, r.removed), (0, 6, 0))

        os.remove(self.root / "Movies/Memento.2000.REMASTERED.1080p.BluRay.DDP5.1.x265.10bit-GalaxyRG265.mkv")
        os.remove(self.root / "Anime/Bleach [BD] [1080p] [HEVC]/[2004] [Season 1] Bleach/Bleach 366 1080p HEVC 10 bit FLAC.mkv")
        r = scan(self.db, [str(self.root)])
        self.assertEqual(r.removed, 2)
        lib = {m["title"]: m for m in self.db.library()}
        self.assertNotIn("Memento", lib)
        self.assertEqual(lib["Bleach"]["owned"], 2)



class CategoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "t.db")
        for f in ["Stuff/Naruto/Naruto 001.mkv", "Stuff/Naruto/Naruto 002.mkv",
                  "Films/Ocean's 11 (2001).mkv", "Films/2046 (2004).mkv",
                  "TV/Severance/Severance S01E01.mkv", "TV/Severance/Behind the scenes.mkv"]:
            p = self.root / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")

    def tearDown(self):
        self.db.shutdown()
        self.tmp.cleanup()

    def folders(self):
        return [{"path": str(self.root / "Stuff"), "kind": "anime"},
                {"path": str(self.root / "Films"), "kind": "movie"},
                {"path": str(self.root / "TV"), "kind": "show"}]

    def test_folder_category_wins(self):
        scan(self.db, self.folders())
        lib = {m["title"]: m for m in self.db.library()}
        self.assertEqual(lib["Naruto"]["kind"], "anime")
        self.assertEqual(lib["Naruto"]["owned"], 2)
        # numbers in titles must not turn movies into episodes
        self.assertEqual(lib["Ocean's 11"]["kind"], "movie")
        self.assertEqual(lib["2046"]["kind"], "movie")
        sev = lib["Severance"]
        self.assertEqual(sev["kind"], "show")
        eps = self.db.episodes(sev["id"])
        self.assertEqual(sorted((e["season"], e["number"]) for e in eps), [(0, 1), (1, 1)])
        self.assertEqual([e["title"] for e in eps if e["season"] == 0], ["Behind the scenes"])

    def test_override_reclassifies(self):
        scan(self.db, self.folders())
        naruto = [m for m in self.db.library() if m["title"] == "Naruto"][0]
        scan(self.db, self.folders(), overrides={naruto["folder"]: "show"})
        lib = {m["title"]: m for m in self.db.library()}
        self.assertEqual(lib["Naruto"]["kind"], "show")
        self.assertEqual(lib["Naruto"]["id"], naruto["id"])  # same item, watch state kept

    def test_category_change_refiles_existing_files(self):
        films = [{"path": str(self.root / "Films"), "kind": "anime"}]
        scan(self.db, films)  # wrong category: "Ocean's 11" becomes an anime episode
        self.assertEqual({m["kind"] for m in self.db.library()}, {"anime"})
        films[0]["kind"] = "movie"
        r = scan(self.db, films)  # unchanged files, new category -> re-filed without "forgetting"
        lib = {m["title"]: m for m in self.db.library()}
        self.assertEqual((r.added, r.moved), (0, 2))
        self.assertEqual(lib["Ocean's 11"]["kind"], "movie")
        self.assertEqual(set(lib), {"Ocean's 11", "2046"})

    def test_movie_override_moves_a_single_file(self):
        f = str(self.root / "Films" / "2046 (2004).mkv")
        scan(self.db, self.folders(), overrides={f: "show"})
        kinds = {m["title"]: m["kind"] for m in self.db.library()}
        self.assertEqual(kinds["Ocean's 11"], "movie")
        self.assertNotEqual(kinds.get("2046"), "movie")


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "t.db")

    def tearDown(self):
        self.db.shutdown()
        self.tmp.cleanup()

    def test_reparse_preserves_watch_history_and_ids(self):
        show_dir = self.root / "Shows" / "Loki (2021) Season 1 S01 (1080p BluRay x265 HEVC 10bit EAC3 5.1 Silence)"
        show_dir.mkdir(parents=True)
        ep1 = show_dir / "Loki (2021) - S01E01 - Glorious Purpose (1080p BluRay x265 Silence).mkv"
        ep2 = show_dir / "Loki (2021) - S01E02 - The Variant (1080p BluRay x265 Silence).mkv"
        ep1.write_bytes(b"a")
        ep2.write_bytes(b"b")
        st1, st2 = os.stat(ep1), os.stat(ep2)

        # Simulate legacy broken scan ("series:lokis01silence") with existing watch progress
        old_id = self.db.upsert_media("series:lokis01silence", "show", "Loki S01 Silence", 2021, str(show_dir))
        self.db.add_file(str(ep1), st1.st_size, st1.st_mtime, old_id, 1, 1, absolute=False)
        self.db.add_file(str(ep2), st2.st_size, st2.st_mtime, old_id, 1, 2, absolute=False)
        self.db.mark_meta_failed(old_id, error="No match", query="Loki S01 Silence")
        self.db.set_prefs(old_id, {"audio": 2, "sub": 1})
        eps_before = {e["number"]: e for e in self.db.episodes(old_id)}
        self.db.set_progress(episode_id=eps_before[1]["id"], position=2400, duration=2500)  # watched
        self.db.set_progress(episode_id=eps_before[2]["id"], position=600, duration=2500)   # in progress

        # Rescan with new parser
        scan(self.db, [{"path": str(self.root / "Shows"), "kind": "show"}])
        lib = self.db.library()
        self.assertEqual(len(lib), 1)
        m = lib[0]
        self.assertEqual(m["id"], old_id)
        self.assertEqual(m["key"], "series:loki")
        self.assertEqual(m["parsed_title"], "Loki")
        self.assertEqual(m["meta_status"], "pending")
        self.assertEqual(m["prefs"], {"audio": 2, "sub": 1})
        eps_after = {e["number"]: e for e in self.db.episodes(old_id)}
        self.assertEqual(eps_after[1]["id"], eps_before[1]["id"])
        self.assertEqual(eps_after[1]["watched"], 1)
        self.assertEqual(eps_after[2]["position"], 600)

    def test_manual_match_preserved_across_rescan(self):
        show_dir = self.root / "Shows" / "Loki (2021) Season 1 S01 (1080p BluRay x265 Silence)"
        show_dir.mkdir(parents=True)
        ep1 = show_dir / "Loki (2021) - S01E01 - Glorious Purpose.mkv"
        ep1.write_bytes(b"a")
        st1 = os.stat(ep1)
        mid = self.db.upsert_media("series:lokis01silence", "show", "Loki S01 Silence", 2021, str(show_dir))
        self.db.add_file(str(ep1), st1.st_size, st1.st_mtime, mid, 1, 1, absolute=False)
        self.db.apply_metadata(mid, {"title": "Loki (Custom)", "year": 2021, "ext_source": "tvmaze", "ext_id": "41007"}, lock=True)

        scan(self.db, [{"path": str(self.root / "Shows"), "kind": "show"}])
        m = self.db.media(mid)
        self.assertEqual(m["title"], "Loki (Custom)")
        self.assertEqual(m["match_locked"], 1)
        self.assertEqual(m["ext_id"], "41007")
        self.assertEqual(m["meta_status"], "ok")
        self.assertEqual(self.db.pending_metadata(), [])

    def test_same_title_different_years_stay_separate(self):
        for yr in (1990, 2014):
            d = self.root / "Shows" / f"The Flash ({yr})"
            d.mkdir(parents=True)
            (d / f"The.Flash.{yr}.S01E01.mkv").write_bytes(b"x")
        scan(self.db, [{"path": str(self.root / "Shows"), "kind": "show"}])
        lib = self.db.library()
        self.assertEqual(len(lib), 2)
        self.assertEqual({m["parsed_year"] for m in lib}, {1990, 2014})

    def test_merge_media_preserves_history_on_conflict(self):
        src = self.db.upsert_media("series:old", "show", "Old", 2021, "C:/Loki")
        dst = self.db.upsert_media("series:loki", "show", "Loki", 2021, "C:/Loki")
        self.db.add_file("C:/Loki/e1.mkv", 10, 1.0, src, 1, 1)
        self.db.add_file("C:/Loki/e2.mkv", 10, 1.0, dst, 1, 2)
        se1 = self.db.episodes(src)[0]
        self.db.set_progress(episode_id=se1["id"], position=900, duration=1000)  # watched
        merged = self.db.merge_media(src, dst)
        self.assertEqual(merged, dst)
        self.assertIsNone(self.db.media(src))
        eps = {e["number"]: e for e in self.db.episodes(dst)}
        self.assertEqual(eps[1]["watched"], 1)
        self.assertEqual(eps[2]["file_path"], "C:/Loki/e2.mkv")


if __name__ == "__main__":
    unittest.main()
