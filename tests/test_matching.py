import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import scraper  # noqa: E402
from core.db import Database  # noqa: E402


class MatchingTests(unittest.TestCase):
    def test_same_title_different_years_confidence_and_ambiguity(self):
        cands = [
            {"source": "tvmaze", "id": "1", "title": "The Flash", "year": 2014, "media_type": "series"},
            {"source": "tvmaze", "id": "2", "title": "The Flash", "year": 1990, "media_type": "series"},
        ]
        # With year=1990 -> strong match on 1990
        status, best, _ = scraper.evaluate_candidates(cands, "The Flash", 1990, "show")
        self.assertEqual(status, "matched")
        self.assertEqual(best["id"], "2")

        # Without year -> ambiguous, must not auto-pick
        status2, best2, _ = scraper.evaluate_candidates(cands, "The Flash", None, "show")
        self.assertEqual(status2, "ambiguous")
        self.assertIsNone(best2)

    def test_unrelated_results_rejected(self):
        cands = [
            {"source": "tvmaze", "id": "99", "title": "Totally Different Show", "year": 2021, "media_type": "series"},
            {"source": "tvmaze", "id": "98", "title": "Random Documentary", "year": 2020, "media_type": "series"},
        ]
        status, best, _ = scraper.evaluate_candidates(cands, "Loki", 2021, "show")
        self.assertEqual(status, "not_found")
        self.assertIsNone(best)

    def test_bounded_fallback_and_cache(self):
        calls = []

        def fake_tvmaze(q):
            calls.append(("tvmaze", q))
            return []

        def fake_cinemeta(q):
            calls.append(("cinemeta", q))
            if q == "Loki":
                return [{"source": "cinemeta", "id": "tt9140554", "title": "Loki", "year": 2021, "media_type": "series"}]
            return []

        with patch("core.scraper.search_shows", side_effect=fake_tvmaze), \
             patch("core.scraper.search_cinemeta_shows", side_effect=fake_cinemeta), \
             patch("core.scraper.fetch_cinemeta_show", return_value=({"title": "Loki", "year": 2021, "ext_source": "cinemeta", "ext_id": "tt9140554"}, [])):
            cache = {}
            media = {
                "id": 1, "kind": "show", "parsed_title": "Loki Alt", "parsed_year": 2021,
                "title_candidates": ["Loki Alt", "Loki", "Extra1", "Extra2"],
                "numbering": "seasons", "owned": 6,
            }
            res = scraper.auto_match(media, cache=cache)
            self.assertEqual(res.status, "matched")
            self.assertEqual(res.provider, "cinemeta")
            self.assertLessEqual(len(calls), scraper.MAX_SEARCH_REQUESTS)

            # Second match with same title uses search cache (0 extra search calls)
            before = len(calls)
            res2 = scraper.auto_match(media, cache=cache)
            self.assertEqual(res2.status, "matched")
            self.assertEqual(len(calls), before)

    def test_reuse_confirmed_provider_id_without_searching(self):
        media = {
            "id": 1, "kind": "show", "parsed_title": "Loki", "parsed_year": 2021,
            "ext_source": "tvmaze", "ext_id": "41007", "numbering": "seasons",
        }
        with patch("core.scraper.search_shows", side_effect=AssertionError("should not search")), \
             patch("core.scraper.fetch_by_id", return_value=({"title": "Loki", "ext_source": "tvmaze", "ext_id": "41007"}, [])) as fbi:
            res = scraper.auto_match(media)
            self.assertEqual(res.status, "matched")
            fbi.assert_called_once_with("show", "tvmaze", "41007", "seasons", "")

    def test_timeout_and_rate_limit_backoff_and_no_key_leak(self):
        # 429 with Retry-After header -> ScrapeError with retry_after
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.headers = {"Retry-After": "12"}
        with patch.object(scraper._session, "get", return_value=resp_429), \
             patch("core.scraper.time.sleep"):
            with self.assertRaises(scraper.ScrapeError) as ctx:
                scraper._get("https://api.themoviedb.org/3/search/movie?api_key=SECRET123&query=Loki")
            self.assertEqual(ctx.exception.kind, "network_error")
            self.assertEqual(ctx.exception.retry_after, 12.0)
            self.assertNotIn("SECRET123", str(ctx.exception))

        # Timeout -> network_error result & retry scheduling in DB
        with patch.object(scraper._session, "get", side_effect=requests.Timeout("timed out")):
            with patch("core.scraper.time.sleep"):
                res = scraper.auto_match({"id": 1, "kind": "show", "parsed_title": "Loki", "parsed_year": 2021})
                self.assertEqual(res.status, "network_error")

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            try:
                mid = db.upsert_media("series:loki", "show", "Loki", 2021, "C:/Shows/Loki")
                db.record_meta_result(mid, "network_error", query="Loki", error="Timeout", retry_after=12.0, now=1000.0)
                self.assertEqual(db.pending_metadata(now=1005.0), [])
                self.assertEqual(len(db.pending_metadata(now=1015.0)), 1)

                db.record_meta_result(mid, "ambiguous", query="Loki", error="Ambiguous", now=1020.0)
                self.assertEqual(db.pending_metadata(now=9999999.0), [])

                db.record_meta_result(mid, "not_found", query="Loki", error="No match", now=1020.0)
                self.assertEqual(db.pending_metadata(now=1050.0), [])
                self.assertEqual(len(db.pending_metadata(now=1020.0 + 90000.0)), 1)
            finally:
                db.shutdown()


if __name__ == "__main__":
    unittest.main()
