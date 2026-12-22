import io
import json
import urllib.parse
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from anime_watcher.database import LibraryDatabase
from anime_watcher.metadata import _download_poster, _fetch_jikan, _fetch_kitsu, _select_best_candidate, _title_match_score, fetch_metadata


class PosterResponse(io.BytesIO):
    def __init__(self, payload=b"image", url="https://cdn.myanimelist.net/images/poster.jpg", content_type="image/jpeg"):
        super().__init__(payload)
        self._url = url
        self.headers = type("Headers", (), {"get_content_type": lambda self: content_type})()

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class MetadataTitleMatchingTests(unittest.TestCase):
    def test_shared_short_alias_does_not_beat_exact_canonical_title(self):
        candidates = [dict(title='Fate/stay night: Unlimited Blade Works', aliases=['Fate - Stay Night']),
                      dict(title='Fate/stay night', aliases=['Fate - Stay Night'])]
        result = _select_best_candidate('Fate/stay night', candidates, lambda item: [item['title'], *item['aliases']], 'test')
        self.assertEqual(result['title'], 'Fate/stay night')

    def test_exact_anime_beyond_first_five_candidates_beats_popular_spinoffs(self):
        for fetch, parameter in ((_fetch_jikan, 'limit'), (_fetch_kitsu, 'page[limit]')):
            titles = ['Fate/stay night [Unlimited Blade Works]', 'Fate/stay night: Heaven\'s Feel I',
                      'Fate/stay night: Heaven\'s Feel II', 'Fate/stay night: Heaven\'s Feel III',
                      'Fate/stay night: Unlimited Blade Works Movie', 'Fate/stay night']
            if fetch is _fetch_jikan:
                items = [dict(mal_id=n, title=title, year=2006 if n == 5 else 2014) for n, title in enumerate(titles)]
            else:
                items = [dict(id=str(n), attributes=dict(canonicalTitle=title, startDate='2006-01-07' if n == 5 else '2014-10-04')) for n, title in enumerate(titles)]
            with self.subTest(provider=fetch.__name__), tempfile.TemporaryDirectory() as temp:
                response = PosterResponse(json.dumps(dict(data=items)).encode())
                with patch('urllib.request.urlopen', return_value=response) as request, patch('anime_watcher.metadata._download_poster', return_value=''):
                    result = fetch('Fate/stay night', temp)
                query = urllib.parse.parse_qs(urllib.parse.urlparse(request.call_args.args[0].full_url).query)
                self.assertEqual(query[parameter], ['20'])
                self.assertEqual(result['title'], 'Fate/stay night')
                self.assertEqual(result['year'], 2006)

    def test_redo_of_healer_beats_unrelated_re_zero_result(self):
        candidates = [
            {
                "title": "Re:Zero kara Hajimeru Isekai Seikatsu: Shin Henshuu-ban",
                "title_english": "Re:Zero Starting Life in Another World - Director's Cut",
                "title_synonyms": [],
            },
            {
                "title": "Kaifuku Jutsushi no Yarinaoshi",
                "title_english": "Redo of Healer",
                "title_synonyms": ["Kaiyari"],
            },
        ]

        selected = _select_best_candidate(
            "Redo of Healer",
            candidates,
            lambda item: [item["title"], item["title_english"], *item["title_synonyms"]],
            "test provider",
        )

        self.assertEqual(selected["title_english"], "Redo of Healer")

    def test_weak_kitsu_results_are_rejected_so_fallback_can_continue(self):
        candidates = [
            {"title": "Re:Zero Starting Life in Another World - Director's Cut"},
            {"title": "Evangelion: 3.0 You Can (Not) Redo"},
        ]

        with self.assertRaisesRegex(LookupError, "no confident title match"):
            _select_best_candidate(
                "Redo of Healer",
                candidates,
                lambda item: [item["title"]],
                "Kitsu",
            )

    def test_extended_official_title_still_matches_short_library_title(self):
        self.assertGreaterEqual(
            _title_match_score("Re:Zero", "Re:Zero - Starting Life in Another World"),
            0.72,
        )

    def test_punctuation_and_ampersand_variants_match(self):
        self.assertEqual(_title_match_score("Spice & Wolf", "Spice and Wolf"), 1.0)

    def test_poster_download_rejects_untrusted_hosts_and_redirects(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "unsupported poster"):
                _download_poster("https://example.com/poster.jpg", directory, "bad")
            response = PosterResponse(url="https://example.com/redirected.jpg")
            with patch("urllib.request.urlopen", return_value=response), self.assertRaisesRegex(ValueError, "redirected outside"):
                _download_poster("https://cdn.myanimelist.net/images/poster.jpg", directory, "redirect")
            self.assertFalse((Path(directory) / "redirect.jpg.download").exists())

    def test_poster_download_is_bounded_and_atomic(self):
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen", return_value=PosterResponse()):
            result = Path(_download_poster("https://cdn.myanimelist.net/images/poster.jpg", directory, "ok"))
            self.assertEqual(result.read_bytes(), b"image")


class KitsuMetadataTests(unittest.TestCase):
    title = "Even the Student Council Has Its Holes!"
    poster_url = "https://kitsu-production-media.s3.us-west-002.backblazeb2.com/anime/49877/poster_image/cover.png?signature=test"
    synopsis = "Ume joins the student council to improve his academic standing."

    def kitsu_response(self):
        return PosterResponse(json.dumps({"data": [{"id": "49877", "attributes": {
            "canonicalTitle": "Seitokai ni mo Ana wa Aru!",
            "titles": {"en": self.title},
            "posterImage": {"original": self.poster_url},
            "synopsis": self.synopsis, "startDate": "2026-10-04", "episodeCount": 12,
        }}]}).encode())

    def test_exact_title_fetches_and_caches_kitsu_bucket_artwork(self):
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen", side_effect=[
            PosterResponse(b'{"data":[]}'),
            self.kitsu_response(),
            PosterResponse(b"poster data", url=self.poster_url, content_type="image/png"),
        ]) as request:
            result = fetch_metadata(self.title, directory)
            self.assertEqual((result["id"], result["title"], result["year"]), (49877, self.title, 2026))
            self.assertEqual(result["synopsis"], self.synopsis)
            self.assertEqual(Path(result["poster_path"]).read_bytes(), b"poster data")
            self.assertEqual(request.call_args.args[0].full_url, self.poster_url)

    def test_other_backblaze_bucket_and_host_lookalike_are_blocked(self):
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen") as request:
            for host in ("other-bucket.s3.us-west-002.backblazeb2.com",
                         "kitsu-production-media.s3.us-west-002.backblazeb2.com.example.org"):
                with self.subTest(host=host), self.assertRaisesRegex(ValueError, "unsupported poster"):
                    _download_poster(f"https://{host}/poster.png", directory, "blocked")
            request.assert_not_called()

    def test_poster_failure_saves_details_without_removing_existing_artwork(self):
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen", side_effect=[
            PosterResponse(b'{"data":[]}'),
            self.kitsu_response(),
            TimeoutError("poster timed out"),
        ]):
            root = Path(directory)
            episode = root / "videos" / self.title / "Season 01" / "S01E01.mp4"
            episode.parent.mkdir(parents=True)
            episode.touch()
            existing_poster = root / "existing-poster.png"
            existing_poster.write_bytes(b"existing artwork")
            with closing(LibraryDatabase(root / "library.db")) as db:
                episode_row, _ = db.index_download(episode, root / "videos")
                series_id = episode_row["series_id"]
                db.update_metadata(series_id, self.title, "", str(existing_poster), 49877)
                result = fetch_metadata(self.title, root / "posters")
                self.assertEqual(result["poster_path"], "")
                db.update_metadata(series_id, result["title"], result["synopsis"], result["poster_path"],
                                   result["id"], result["year"])
                row = db.get_series(series_id)
                self.assertEqual((row["synopsis"], row["release_year"]), (self.synopsis, 2026))
                self.assertEqual(row["poster_path"], str(existing_poster))
                self.assertFalse(list((root / "posters").glob("*.download")))


class AnimeEditionMatchingTests(unittest.TestCase):
    title = "Saga of Tanya the Evil"
    main = {"id": "11794", "attributes": {
        "canonicalTitle": "Youjo Senki", "titles": {"en": title}, "startDate": "2017-01-06",
        "synopsis": "Main television series synopsis.",
    }}
    shorts = {"id": "13215", "attributes": {
        "canonicalTitle": "Youjo Shenki", "titles": {"en": title + " Shorts"},
        "abbreviatedTitles": [title, "Youjo Senki Specials"], "synopsis": "Shorts synopsis.",
    }}
    sequel = {"id": "44778", "attributes": {
        "canonicalTitle": "Youjo Senki II", "titles": {"en": title + " II"},
        "abbreviatedTitles": [title + " Season 2"], "startDate": "2026-07-08",
    }}

    def test_main_series_beats_shared_alias_and_sequel(self):
        response = PosterResponse(json.dumps({"data": [self.shorts, self.sequel, self.main]}).encode())
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen", return_value=response):
            result = _fetch_kitsu(self.title, directory)
        self.assertEqual((result["id"], result["title"], result["year"]), (11794, self.title, 2017))
        self.assertEqual(result["synopsis"], self.main["attributes"]["synopsis"])

    def test_explicit_shorts_query_can_still_select_the_shorts(self):
        response = PosterResponse(json.dumps({"data": [self.main, self.shorts]}).encode())
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen", return_value=response):
            result = _fetch_kitsu(self.title + " Shorts", directory)
        self.assertEqual((result["id"], result["title"]), (13215, self.title + " Shorts"))

    def test_provider_with_only_shorts_cannot_preempt_main_series_from_fallback(self):
        jikan = {"data": [{"mal_id": 34748, "title": "Youjo Shenki",
                           "titles": [{"type": "English", "title": self.title + " Shorts"},
                                      {"type": "Synonym", "title": self.title}]}]}
        kitsu = {"data": [self.main]}
        responses = [PosterResponse(json.dumps(payload).encode()) for payload in (jikan, kitsu)]
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen", side_effect=responses):
            result = fetch_metadata(self.title, directory)
        self.assertEqual((result["id"], result["title"]), (11794, self.title))


if __name__ == "__main__":
    unittest.main()
