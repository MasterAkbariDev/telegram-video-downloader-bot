"""Regression tests for Instagram CDN candidate fallbacks, retries, and YouTube opts."""

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from bot import cdn_media, downloader, instagram


def _jpeg_bytes(color="blue") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buf, format="JPEG")
    return buf.getvalue()


class InstagramFallbackCandidatesTest(unittest.TestCase):
    def test_carousel_media_preserves_ranked_fallback_urls(self):
        primary = "https://scontent.cdninstagram.com/primary.heic"
        secondary = "https://scontent.cdninstagram.com/secondary.jpg"
        small = "https://scontent.cdninstagram.com/small.jpg"
        slides = instagram._slides_from_media_object({
            "media_type": 8,
            "carousel_media": [
                {
                    "media_type": 1,
                    "image_versions2": {
                        "candidates": [
                            {"url": small, "width": 320, "height": 320},
                            {"url": primary, "width": 1440, "height": 1440},
                            {"url": secondary, "width": 1080, "height": 1080},
                        ]
                    },
                }
            ],
        })
        self.assertEqual(len(slides), 1)
        self.assertEqual(slides[0].url, primary)
        self.assertEqual(slides[0].fallback_urls, (secondary, small))

    def test_none_dimensions_preserve_candidate_order(self):
        first = "https://scontent.cdninstagram.com/first.heic"
        second = "https://scontent.cdninstagram.com/second.jpg"
        slides = instagram._slides_from_media_object({
            "media_type": 8,
            "carousel_media": [
                {
                    "media_type": 1,
                    "image_versions2": {
                        "candidates": [
                            {"url": first},
                            {"url": second},
                        ]
                    },
                }
            ],
        })
        self.assertEqual(slides[0].url, first)
        self.assertEqual(slides[0].fallback_urls, (second,))

    def test_download_slides_falls_back_on_500_and_timeout(self):
        bad_500 = "https://scontent.cdninstagram.com/bad500.heic"
        bad_timeout = "https://scontent.cdninstagram.com/timeout.heic"
        good_1 = "https://scontent.cdninstagram.com/good1.jpg"
        good_2 = "https://scontent.cdninstagram.com/good2.jpg"
        payload = _jpeg_bytes()
        seen_urls = []

        def handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            seen_urls.append(u)
            if u == bad_500:
                return httpx.Response(500, text="ErrTimeout")
            if u == bad_timeout:
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(200, content=payload)

        slides = [
            instagram.IgSlide("image", bad_500, fallback_urls=(good_1,)),
            instagram.IgSlide("image", bad_timeout, fallback_urls=(good_2,)),
        ]
        real_client = httpx.Client
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                cdn_media.httpx,
                "Client",
                side_effect=lambda **_: real_client(transport=httpx.MockTransport(handler)),
            ):
                album = cdn_media.download_slides(
                    slides,
                    Path(tmp),
                    None,
                    None,
                    provider="Instagram",
                    domains=("cdninstagram.com", "fbcdn.net"),
                    referer="https://www.instagram.com/",
                )
            self.assertEqual(len(album), 2)
            self.assertEqual(seen_urls, [bad_500, good_1, bad_timeout, good_2])
            self.assertTrue(all(item.path.exists() for item in album))

    def test_single_url_retries_once_on_500_not_on_403(self):
        url_500 = "https://scontent.cdninstagram.com/flaky.jpg"
        url_403 = "https://scontent.cdninstagram.com/forbidden.jpg"
        payload = _jpeg_bytes()
        calls_500 = 0
        calls_403 = 0

        def handler_500(request: httpx.Request) -> httpx.Response:
            nonlocal calls_500
            calls_500 += 1
            if calls_500 == 1:
                return httpx.Response(500)
            return httpx.Response(200, content=payload)

        def handler_403(request: httpx.Request) -> httpx.Response:
            nonlocal calls_403
            calls_403 += 1
            return httpx.Response(403)

        real_client = httpx.Client
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(cdn_media.time, "sleep"),
                patch.object(
                    cdn_media.httpx,
                    "Client",
                    side_effect=lambda **_: real_client(transport=httpx.MockTransport(handler_500)),
                ),
            ):
                album = cdn_media.download_slides(
                    [instagram.IgSlide("image", url_500)],
                    Path(tmp),
                    None,
                    None,
                    provider="Instagram",
                    domains=("cdninstagram.com",),
                    referer="https://www.instagram.com/",
                )
            self.assertEqual(calls_500, 2)
            self.assertEqual(len(album), 1)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(cdn_media.time, "sleep"),
                patch.object(
                    cdn_media.httpx,
                    "Client",
                    side_effect=lambda **_: real_client(transport=httpx.MockTransport(handler_403)),
                ),
            ):
                with self.assertRaises(httpx.HTTPStatusError):
                    cdn_media.download_slides(
                        [instagram.IgSlide("image", url_403)],
                        Path(tmp),
                        None,
                        None,
                        provider="Instagram",
                        domains=("cdninstagram.com",),
                        referer="https://www.instagram.com/",
                    )
            self.assertEqual(calls_403, 1)


class DownloaderYoutubeOptsTest(unittest.TestCase):
    def test_youtube_uses_default_player_client_and_node_runtime(self):
        def fake_which(name):
            return "/usr/bin/node" if name == "node" else None

        with patch.object(downloader.shutil, "which", side_effect=fake_which):
            opts = downloader._build_ydl_opts(
                audio_preferred=True,
                output_dir=Path("/tmp"),
                progress_callback=None,
                url="https://www.youtube.com/watch?v=abc",
            )
        self.assertEqual(opts["extractor_args"]["youtube"]["player_client"], ["default"])
        self.assertEqual(opts["js_runtimes"], {"node": {}})


class SpotifyAndConfigFixesTest(unittest.TestCase):
    def test_empty_cookies_file_does_not_warn(self):
        from bot import config

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "cookies.txt").write_bytes(b"")
            with (
                patch.object(config, "COOKIES_FILE", ""),
                patch.object(config, "DATA_DIR", data_dir),
                self.assertNoLogs(config.logger, level="WARNING"),
            ):
                self.assertIsNone(config.get_cookies_file())

    def test_age_gate_is_not_classified_as_bot_check(self):
        self.assertFalse(
            downloader.is_youtube_bot_check(
                "ERROR: [youtube] xyz: Sign in to confirm your age. This video may be inappropriate for some users."
            )
        )
        self.assertTrue(
            downloader.is_youtube_bot_check(
                "ERROR: [youtube] xyz: Sign in to confirm you’re not a bot."
            )
        )

    def test_ytsearch_sets_ignoreerrors(self):
        opts = downloader._build_ydl_opts(
            audio_preferred=True,
            output_dir=Path("/tmp"),
            progress_callback=None,
            url="ytsearch5:test song",
        )
        self.assertTrue(opts.get("ignoreerrors"))

    def test_spotify_flat_ytsearch_skips_age_gated_hit_and_uses_next(self):
        from bot import spotify

        fake_result = downloader.MediaResult(
            title="Test Song", is_audio=True, file_size=1234, file_path=Path("/tmp/song.mp3")
        )
        calls = []

        def fake_resolve(url, **kwargs):
            calls.append(url)
            if url.endswith("bad1"):
                raise RuntimeError("Sign in to confirm your age")
            return fake_result

        with (
            patch.object(spotify, "_parallel_music_search", return_value=[]),
            patch.object(
                spotify,
                "_flat_ytsearch_urls",
                return_value=[
                    "https://www.youtube.com/watch?v=bad1",
                    "https://www.youtube.com/watch?v=good2",
                ],
            ),
            patch.object(downloader, "resolve_media", side_effect=fake_resolve),
        ):
            res = spotify._resolve_music_by_query(
                "artist - song",
                meta={"title": "song", "artist": "artist"},
                display_title="artist - song",
                label="artist — song",
                progress_callback=None,
                cancel_check=None,
            )
        self.assertIs(res, fake_result)
        self.assertEqual(
            calls,
            [
                "https://www.youtube.com/watch?v=bad1",
                "https://www.youtube.com/watch?v=good2",
            ],
        )


class AudioMetadataAndUploaderTest(unittest.TestCase):
    def test_performer_and_duration_extraction(self):
        self.assertEqual(
            downloader._performer_from_info({"artist": "Octave", "uploader": "Other"}),
            "Octave",
        )
        self.assertEqual(
            downloader._performer_from_info({"artists": ["A", "B"]}),
            "A, B",
        )
        self.assertEqual(
            downloader._performer_from_info({}, display_title="Enzi - First time"),
            "Enzi",
        )
        self.assertEqual(downloader._duration_from_info({"duration": 192.6}), 193)
        self.assertIsNone(downloader._duration_from_info({"duration": None}))

    def test_embed_mp3_tags_and_prepare_thumbnail(self):
        from mutagen.id3 import ID3

        img_buf = io.BytesIO()
        Image.new("RGB", (800, 800), "purple").save(img_buf, format="JPEG")
        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, content=img_buf.getvalue())
        )
        real_client = httpx.Client

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            mp3 = out / "track.mp3"
            mp3.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 128)
            info = {
                "title": "Jimmy Jump",
                "artist": "Octave",
                "album": "Single",
                "genre": "Hip-hop & Rap",
                "upload_date": "20240820",
                "duration": 192.5,
                "thumbnail": "https://i1.sndcdn.com/artworks-test-original.jpg",
            }
            with patch.object(
                downloader,
                "make_client",
                side_effect=lambda: real_client(transport=transport),
            ):
                performer, duration, thumb_path = downloader._finalize_audio_metadata(
                    mp3, info, out, title="Jimmy Jump"
                )

            self.assertEqual(performer, "Octave")
            self.assertEqual(duration, 192)
            self.assertIsNotNone(thumb_path)
            self.assertTrue(thumb_path.is_file())
            with Image.open(thumb_path) as im:
                self.assertLessEqual(im.width, 320)
                self.assertLessEqual(im.height, 320)
            tags = ID3(str(mp3))
            self.assertEqual(str(tags["TIT2"]), "Jimmy Jump")
            self.assertEqual(str(tags["TPE1"]), "Octave")
            self.assertEqual(str(tags["TALB"]), "Single")
            self.assertEqual(str(tags["TCON"]), "Hip-hop & Rap")
            self.assertIn("APIC:Cover", tags)

    def test_uploader_audio_meta_kwargs_includes_performer_and_duration(self):
        from bot import uploader

        res = downloader.MediaResult(
            title="Jimmy Jump",
            is_audio=True,
            file_size=1000,
            performer="Octave",
            duration=193,
        )
        kw = uploader._audio_meta_kwargs(res)
        self.assertEqual(kw, {"title": "Jimmy Jump", "performer": "Octave", "duration": 193})


class AudioPassthroughTest(unittest.TestCase):
    def test_audio_format_prefers_native_mp3_and_m4a(self):
        fmt = downloader._audio_format()
        self.assertTrue(fmt.startswith("bestaudio[ext=mp3]/bestaudio[ext=m4a]/"))

    def test_ensure_telegram_audio_skips_reencode_for_mp3_and_m4a(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in ("track.mp3", "track.m4a"):
                f = out / name
                f.write_bytes(b"audio-bytes")
                with patch.object(downloader.subprocess, "run") as mock_run:
                    got = downloader._ensure_telegram_audio(f, out)
                self.assertEqual(got, f)
                mock_run.assert_not_called()

    def test_ensure_telegram_audio_converts_webm_to_320k_mp3(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            webm = out / "track.webm"
            webm.write_bytes(b"webm-bytes")

            def fake_run(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"mp3-bytes")
                return type("Proc", (), {"returncode": 0})()

            with (
                patch.object(downloader.shutil, "which", return_value="/usr/bin/ffmpeg"),
                patch.object(downloader.subprocess, "run", side_effect=fake_run) as mock_run,
            ):
                got = downloader._ensure_telegram_audio(webm, out)
            self.assertEqual(got, out / "track.mp3")
            self.assertFalse(webm.exists())
            self.assertIn("320k", mock_run.call_args[0][0])
