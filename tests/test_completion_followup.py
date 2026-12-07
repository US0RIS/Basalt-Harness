"""Regression tests for v0.3.0 continuation (no live model claims)."""
import base64
import importlib.util
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from harness.adapters import StreamIntervals
from harness.imgcore import decode_png_pure, encode_png
from harness.streaming import Subscriber
from harness.vision import hydrate, screenshot_ref, png_info


class StreamTests(unittest.TestCase):
    def test_stream_intervals_are_transport_not_token_measurements(self):
        s = StreamIntervals()
        self.assertIsNone(s.metrics()["mean_ms"])
        for t in (1.0, 1.01, 1.05):
            s.observe(t)
        m = s.metrics()
        self.assertEqual(m["interval_count"], 2)
        self.assertAlmostEqual(m["mean_ms"], 25)
        self.assertAlmostEqual(m["max_ms"], 40)
        self.assertEqual(m["source"], "client_stream_chunks")

    def test_slow_subscriber_preserves_contiguous_state_prefix(self):
        s = Subscriber(None, 2)
        for i in (1, 2, 3):
            s.push_state({"id": i, "task": "t", "kind": "k"})
        self.assertTrue(s.slow)
        self.assertEqual(s.get(0)[1]["id"], 1)
        s.push_state({"id": 4, "task": "t", "kind": "k"})
        self.assertEqual(s.get(0)[1]["id"], 2)
        self.assertEqual(s.get(0), ("slow", None))

    def test_coalesced_delta_storage_is_bounded(self):
        s = Subscriber(None, 2, max_delta_chars=4)
        for _ in range(10):
            s.push_delta({"task": "t", "kind": "token", "text": "xx", "chunks": 1})
        self.assertLessEqual(len(s.q), 2)
        self.assertTrue(all(len(r["text"]) <= 4 for k, r in s.q))
        self.assertGreater(s.dropped_deltas, 0)


class VisionTests(unittest.TestCase):
    def test_duplicate_image_is_not_transmitted_twice_but_is_validated(self):
        from harness.store import Store
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d))
            try:
                tid = store.create_task(store.new_session(), "t", "t", {})
                root = store.dir / "artifacts"
                root.mkdir(exist_ok=True)
                png = encode_png(2, 2, bytes(range(12)))
                refs = []
                for name in ("shot-a.png", "shot-b.png"):
                    path = root / name
                    path.write_bytes(png)
                    refs.append(screenshot_ref(store, tid, path))
                msgs = [{"role": "user", "content": "first", "image_refs": [refs[0]]},
                        {"role": "user", "content": "second", "image_refs": [refs[1]]}]
                out = hydrate(store, tid, msgs)
                self.assertEqual(out[0]["images"], [base64.b64encode(png).decode()])
                self.assertNotIn("images", out[1])
                self.assertIn(refs[0]["id"], out[1]["content"])
                self.assertIn("identical", out[1]["content"])
                self.assertEqual(msgs[1]["content"], "second")
                invalid = dict(refs[1], id="not-an-artifact")
                with self.assertRaises(ValueError):
                    hydrate(store, tid, [msgs[0], {"role": "user", "content": "", "image_refs": [invalid]}])
            finally:
                store.close()

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow not installed")
    def test_tiles_cover_original_odd_dimensions_without_resampling(self):
        from harness.visual import tile_png
        w, h = 5, 3
        rgb = bytes(range(w * h * 3))
        tiles = tile_png(encode_png(w, h, rgb))
        self.assertEqual([b for b, _ in tiles], [(0, 0, 2, 1), (2, 0, 5, 1),
                                                 (0, 1, 2, 3), (2, 1, 5, 3)])
        for (x1, y1, x2, y2), data in tiles:
            tw, th, pixels = decode_png_pure(data)
            self.assertEqual((tw, th), (x2-x1, y2-y1))
            self.assertEqual(pixels, b"".join(rgb[(y*w+x1)*3:(y*w+x2)*3] for y in range(y1,y2)))
        with self.assertRaises(ValueError):
            tile_png(encode_png(w, h, rgb), columns=3, rows=2)

    def test_pure_decoder_rejects_decompression_bomb(self):
        def chunk(kind, body):
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        data = (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(b"\x00" * 1000000))
                + chunk(b"IEND", b""))
        self.assertEqual(png_info(data), (1, 1))
        with self.assertRaises(ValueError):
            decode_png_pure(data)
        self.assertEqual(decode_png_pure(encode_png(1, 1, b"abc")), (1, 1, b"abc"))


if __name__ == "__main__":
    unittest.main()
