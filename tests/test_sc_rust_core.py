"""Интеграционные тесты Rust-ядра SoundCloud (pixel_core).

Ядро опциональное: если расширение не собрано, тесты скипаются.
Чтобы потребовать его наличие (например, в CI с Rust), задайте
PIXEL_CORE_REQUIRE=1 — тогда отсутствие модуля будет ошибкой.

Запуск: python -m unittest discover -s tests -v
"""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    import pixel_core
except ImportError:
    pixel_core = None
    if os.environ.get("PIXEL_CORE_REQUIRE") == "1":
        raise

AUDIO_BYTES = bytes(range(256)) * 100          # 25 600 байт
ART_BYTES = b"\xff\xd8\xff\xe0" + b"x" * 600   # валидный JPEG по magic
HLS_BYTES = b"INIT" + b"AAAA" + b"BBBB"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _base(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def _send(self, code, body=b"", ctype="application/octet-stream", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        base = self._base()

        if path == "/search/tracks":
            qs = parse_qs(u.query)
            assert qs.get("client_id") == ["test"], qs
            body = json.dumps({"collection": [
                {
                    "id": 1,
                    "title": "Track One",
                    "duration": 123000,
                    "artwork_url": f"{base}/art.jpg",
                    "permalink_url": "https://soundcloud.com/a/one",
                    "user": {"username": "Artist One"},
                },
                {
                    "id": 9,
                    "title": "No Artwork",
                    "duration": 1000,
                    "user": {"username": "Artist Two",
                             "avatar_url": f"{base}/art.jpg"},
                },
            ]}).encode()
            return self._send(200, body, "application/json")

        if path == "/tracks/1":
            body = json.dumps({"id": 1, "media": {"transcodings": [
                {"url": f"{base}/media/1",
                 "format": {"protocol": "hls", "mime_type": "audio/mpeg"}},
            ]}}).encode()
            return self._send(200, body, "application/json")

        if path == "/tracks/2":
            body = json.dumps({"id": 2, "media": {"transcodings": [
                {"url": f"{base}/media/2",
                 "format": {"protocol": "progressive",
                            "mime_type": "audio/mpeg"}},
            ]}}).encode()
            return self._send(200, body, "application/json")

        if path == "/tracks/3":
            body = json.dumps({"id": 3, "media": {"transcodings": [
                {"url": f"{base}/media/1",
                 "format": {"protocol": "hls-encrypted",
                            "mime_type": "audio/mpeg"}},
            ]}}).encode()
            return self._send(200, body, "application/json")

        if path in ("/media/1", "/media/2"):
            target = "master.m3u8" if path.endswith("/1") else "audio.mp3"
            return self._send(200, json.dumps(
                {"url": f"{base}/{target}"}).encode(), "application/json")

        if path == "/master.m3u8":
            text = (
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=64000\n"
                "low.m3u8\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=128000\n"
                "media.m3u8\n"
            )
            return self._send(200, text.encode(), "application/vnd.apple.mpegurl")

        if path == "/media.m3u8":
            text = (
                "#EXTM3U\n"
                "#EXT-X-VERSION:6\n"
                '#EXT-X-MAP:URI="init.mp4"\n'
                "#EXTINF:1.0,\nseg0.m4s\n"
                "#EXTINF:1.0,\nseg1.m4s\n"
                "#EXT-X-ENDLIST\n"
            )
            return self._send(200, text.encode(), "application/vnd.apple.mpegurl")

        if path == "/init.mp4":
            return self._send(200, b"INIT")
        if path == "/seg0.m4s":
            return self._send(200, b"AAAA")
        if path == "/seg1.m4s":
            return self._send(200, b"BBBB")

        if path == "/audio.mp3":
            rng = self.headers.get("Range")
            if rng:
                a, b = rng.split("=", 1)[1].split("-")
                a, b = int(a), int(b)
                chunk = AUDIO_BYTES[a:b + 1]
                return self._send(206, chunk, "audio/mpeg", {
                    "Content-Range": f"bytes {a}-{a + len(chunk) - 1}/"
                                     f"{len(AUDIO_BYTES)}",
                })
            return self._send(200, AUDIO_BYTES, "audio/mpeg")

        if path == "/art.jpg":
            return self._send(200, ART_BYTES, "image/jpeg")

        return self._send(404)


@unittest.skipUnless(pixel_core is not None, "pixel_core не собран")
class RustCoreTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        self.audio_dir = os.path.join(self.data_dir, "audio")
        self.art_dir = os.path.join(self.data_dir, "art")
        os.makedirs(self.audio_dir)
        os.makedirs(self.art_dir)
        self.core = pixel_core.Core(
            self.data_dir, self.audio_dir, self.art_dir,
            700 * 1024 * 1024, self.base, "",
        )
        self.core.set_client_id("test")

    def tearDown(self):
        self.tmp.cleanup()

    def _offline_core(self):
        return pixel_core.Core(
            self.data_dir, self.audio_dir, self.art_dir,
            700 * 1024 * 1024, self.base, "",
        )

    def test_scan_client_id(self):
        text = 'foo client_id: "abc123456789012345" bar'
        self.assertEqual(pixel_core.scan_client_id(text),
                         "abc123456789012345")
        self.assertIsNone(pixel_core.scan_client_id("nothing here"))

    def test_search_returns_track_dicts(self):
        tracks = self.core.search("query")
        self.assertEqual(len(tracks), 2)
        self.assertEqual(tracks[0], {
            "id": 1,
            "title": "Track One",
            "artist": "Artist One",
            "duration": 123000,
            "artwork": f"{self.base}/art.jpg",
            "permalink": "https://soundcloud.com/a/one",
        })
        self.assertEqual(tracks[1]["title"], "No Artwork")
        self.assertEqual(tracks[1]["artist"], "Artist Two")

    def test_resolve_prefers_hls(self):
        url, kind, mime = self.core.resolve(1)
        self.assertEqual(url, f"{self.base}/master.m3u8")
        self.assertEqual(kind, "hls")
        self.assertEqual(mime, "audio/mpeg")

    def test_download_hls_concatenates_segments(self):
        calls = []
        path, ext = self.core.download(1, lambda d, t: calls.append((d, t)))
        self.assertEqual(ext, ".m4a")
        self.assertEqual(os.path.basename(path), "1.m4a")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), HLS_BYTES)
        self.assertTrue(calls)
        self.assertEqual(calls[-1], (3, 3))

    def test_download_direct_uses_range_and_writes_cache(self):
        path, ext = self.core.download(2)
        self.assertEqual(ext, ".mp3")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), AUDIO_BYTES)
        self.assertEqual(self.core.cached_path(1), None)
        self.assertEqual(self.core.cached_path(2), path)

    def test_drm_track_is_rejected(self):
        with self.assertRaises(RuntimeError):
            self.core.resolve(3)
        with self.assertRaises(RuntimeError):
            self.core.download(3)

    def test_artwork_is_cached_hi_res(self):
        path = self.core.artwork(1, f"{self.base}/art.jpg")
        self.assertIsNotNone(path)
        self.assertTrue(os.path.basename(path).endswith("1.hi.jpg"))
        with open(path, "rb") as f:
            self.assertTrue(f.read().startswith(b"\xff\xd8"))
        self.assertEqual(self.core.artwork_path(1), path)

    def test_cache_prune_drops_oldest(self):
        core = pixel_core.Core(
            self.data_dir, self.audio_dir, self.art_dir,
            len(AUDIO_BYTES) + 10, self.base, "",
        )
        core.set_client_id("test")
        first, _ = core.download(2)
        self.assertTrue(os.path.exists(first))
        # второй трек больше лимита — старый должен уехать
        core2 = pixel_core.Core(
            self.data_dir, self.audio_dir, self.art_dir,
            len(AUDIO_BYTES) + 10, self.base, "",
        )
        core2.set_client_id("test")
        second, _ = core2.download(1)
        self.assertFalse(os.path.exists(first))
        self.assertTrue(os.path.exists(second))


if __name__ == "__main__":
    unittest.main()
