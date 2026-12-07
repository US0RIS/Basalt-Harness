"""Live Basalt tests: start/crash/restart/shutdown, vision, cancellation, snapshot. GPU required.

Run with BASALT_LIVE=1 (port 8080 must be free and nothing of the harness's may be running there):
    BASALT_LIVE=1 python -m unittest tests.test_basalt_live -v
Uses a temporary data dir; stops its own server at the end. Never signals a process it did not start.
"""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from harness import basalt_lifecycle as lc
from harness.adapters import request_session
from harness.basalt_backend import BasaltAdapter, make_test_png, timings_summary
from harness.config import Config

LIVE = os.environ.get('BASALT_LIVE') == '1'
EXAMPLE = Path(__file__).resolve().parent.parent / 'examples' / 'basalt-local.json'


@unittest.skipUnless(LIVE, 'set BASALT_LIVE=1 to run GPU tests')
class BasaltLive(unittest.TestCase):
    def test_full_lifecycle_and_features(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Config.load(EXAMPLE)
            cfg.data_dir = d
            cfg.basalt.update(auto_start=True, health_interval_s=1.0, max_restarts=2, restart_backoff_s=[1], startup_timeout_s=300)
            cfg.basalt['engine_options'] = {'max-context': 65536, 'max-running': 2, 'vision': 'dynamic'}
            cfg.num_ctx = 131072     # deliberately above the engine's --max-context: must be clamped
            ad = BasaltAdapter(cfg)
            # --- start (authorised by auto_start); managed ownership recorded
            self.assertEqual(ad._make_managed(['x']).ownership()['owner'], 'free', 'port 8080 must be free for the live test')
            caps = ad.probe()
            try:
                self.assertTrue(caps.reachable and caps.model_present, caps.notes)
                self.assertEqual(cfg.num_ctx, 65536)                      # clamped from /props n_ctx
                self.assertIn('num_ctx_clamped_from', caps.features)
                ms = ad._managed
                self.assertEqual(ms.ownership()['owner'], 'managed')
                rec = ms.read_record()
                self.assertTrue(lc.process_matches(rec['server_pid'], rec['server_create_time']))
                # --- features
                self.assertTrue(caps.exact_tokenizer and caps.tools and caps.features.get('advertised_vision'))
                snap = ad.resource_snapshot(0)
                for k in ('kv_total_tokens', 'kv_free_tokens', 'slots_total', 'slots_busy', 'max_context', 'vram_used_mb', 'vram_total_mb', 'source', 'ts'):
                    self.assertIn(k, snap)
                self.assertEqual(snap['slots_total'], 2)
                self.assertEqual(snap['max_context'], 65536)
                self.assertGreater(snap['kv_total_tokens'], 0)
                # image
                res = ad.describe_image(make_test_png(), 'Name the two colours in this image, left and right.')
                low = res.content.lower()
                self.assertTrue('red' in low and 'blue' in low, res.content)
                # prefix cache + telemetry
                # Engine reuse is measured, not assumed: an identical resent prompt on the same session should be served
                # from the slot's cache (observed on most, not all, attempts), so allow a few distinct prompts.
                hits = []
                for attempt in range(4):
                    tok = request_session.set(f'live-cache-{attempt}')
                    m = [{'role': 'user', 'content': f'Context {attempt}: ' + 'The quick brown fox jumps over the lazy dog. ' * 120 + 'How many times does fox appear? One number.'}]
                    ad.chat(m, think=False, max_tokens=16)
                    r2 = ad.chat(m, think=False, max_tokens=16)
                    request_session.reset(tok)
                    hits.append(timings_summary(r2.native_metrics)['cache_n']['value'])
                self.assertTrue(any(h > 1000 for h in hits), hits)
                # cancellation frees the slot
                cancel, seen = threading.Event(), []
                def on_tok(ch, t):
                    seen.append(t)
                    if len(seen) == 10:
                        cancel.set()
                r = ad.chat([{'role': 'user', 'content': 'Write a 3000 word story about a dragon.'}], think=False, max_tokens=3000, on_token=on_tok, cancel=cancel)
                self.assertEqual(r.finish_reason, 'cancelled')
                self.assertIsNotNone(ad.wait_slots_idle(15))
                # --- crash: kill the managed process tree, supervisor restarts it
                old = ms.pid
                lc.kill_tree(old)
                end = time.time() + 240
                while time.time() < end and not (ms.restarts == 1 and ms.state == 'running' and ms.ready()):
                    time.sleep(1)
                self.assertEqual(ms.restarts, 1, ms.status())
                self.assertNotEqual(ms.pid, old)
                kinds = [e['kind'] for e in ms.events]
                self.assertIn('crash_detected', kinds)
                self.assertIn('restarted', kinds)
                self.assertTrue(ad.probe().reachable)
                # --- graceful shutdown
                pid = ms.pid
                ad.close()
                self.assertFalse(lc.process_matches(pid, rec['server_create_time']))
                time.sleep(1)
                self.assertTrue(lc.port_free('127.0.0.1', 8080))
                self.assertFalse((Path(d) / 'basalt-managed.json').exists())
            finally:
                ad.close()

    def test_external_listener_is_never_touched(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Config.load(EXAMPLE)
            cfg.data_dir = d
            cfg.basalt['auto_start'] = True
            s = socket.socket()
            s.bind(('127.0.0.1', 8080))
            s.listen(1)
            try:
                ad = BasaltAdapter(cfg)
                own = ad._make_managed(['x']).ownership()
                self.assertEqual(own['owner'], 'external')
                with self.assertRaises(lc.LaunchConfigError):
                    ad._start()
                self.assertEqual(lc.stop_recorded(d)['stopped'], False)
            finally:
                s.close()


if __name__ == '__main__':
    unittest.main()
