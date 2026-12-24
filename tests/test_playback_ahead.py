#!/usr/bin/env python3
"""Playback reads ahead onto local disk so a slow Drive file cannot stall the player."""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import video_server  # noqa: E402


class _Handler:
    def __init__(self, path, range_header=None):
        self.path = path
        self.headers = {'Range': range_header} if range_header else {}
        self.status = None
        self.headers_out = {}
        self.body = bytearray()
        self.wfile = self
        self.error = None

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.headers_out[key] = value

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)
        return len(data)

    def send_error(self, code, message=None):
        self.status = code
        self.error = message


class PlaybackAheadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='comfy-ahead-')
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / 'streams'
        self.cache.mkdir()
        self._old = {
            'cache': video_server.STREAM_CACHE_DIR,
            'slice': video_server.PLAYBACK_SLICE_BYTES,
            'wait': video_server.PLAYBACK_WAIT_SEC,
            'copies': video_server._ahead_copies,
            'preferred': video_server._ahead_preferred,
            'streams': video_server._active_streams,
        }
        video_server.STREAM_CACHE_DIR = self.cache
        video_server.PLAYBACK_SLICE_BYTES = 32 * 1024
        video_server.PLAYBACK_WAIT_SEC = 3
        video_server._ahead_copies = {}
        video_server._ahead_preferred = None

    def tearDown(self):
        for copy in list(video_server._ahead_copies.values()):
            copy._stop = True
            if copy.thread:
                copy.thread.join(timeout=3)
        video_server.STREAM_CACHE_DIR = self._old['cache']
        video_server.PLAYBACK_SLICE_BYTES = self._old['slice']
        video_server.PLAYBACK_WAIT_SEC = self._old['wait']
        video_server._ahead_copies = self._old['copies']
        video_server._ahead_preferred = self._old['preferred']
        video_server._active_streams = self._old['streams']

    def test_copy_keeps_reading_without_a_client(self):
        payload = b'abcdefghij' * 20000  # 200_000
        src = Path(self.tmp.name) / 'clip.mp4'
        src.write_bytes(payload)
        seen = []

        def read_at(offset, n):
            with open(src, 'rb') as fh:
                fh.seek(offset)
                data = fh.read(min(n, 50000))
            seen.append(offset + len(data))
            return data

        dest = self.cache / 'ahead.mp4'
        copy = video_server._ensure_ahead('k', len(payload), dest, read_at)
        copy.touch()
        end = time.time() + 3
        while time.time() < end and copy.ready_bytes() <= 50000 and not copy.done:
            time.sleep(0.02)
        self.assertGreater(copy.ready_bytes(), 50000, copy.error)
        copy.thread.join(timeout=3)
        self.assertTrue(copy.done)
        self.assertGreater(max(seen), 50000)
        self.assertEqual(dest.read_bytes(), payload)

    def test_open_range_stays_open_until_the_whole_file_is_sent(self):
        payload = bytes(i % 256 for i in range(400_000))
        src = Path(self.tmp.name) / 'movie.mp4'
        src.write_bytes(payload)
        gate = threading.Event()
        self.addCleanup(gate.set)

        def read_at(offset, n):
            # Let the first 280KB land so playback can start, then pause.
            if offset >= 280_000:
                gate.wait(5)
            with open(src, 'rb') as fh:
                fh.seek(offset)
                return fh.read(min(n, 40_000))

        real = video_server._file_read_at
        video_server._file_read_at = lambda _path: read_at
        self.addCleanup(lambda: setattr(video_server, '_file_read_at', real))

        handler = _Handler(f'/{src.name}?play=1', 'bytes=0-')
        box = {}

        def serve():
            video_server._serve_video_ahead(handler, src)
            box['done'] = True

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        # The copy is paused. The response must not finish early — a short
        # body makes the player think the clip ended.
        deadline = time.time() + 2
        while time.time() < deadline and len(handler.body) < 280_000:
            time.sleep(0.02)
        self.assertFalse(box.get('done'))
        self.assertGreaterEqual(len(handler.body), 280_000)
        self.assertLess(len(handler.body), len(payload))
        gate.set()
        thread.join(timeout=3)
        self.assertTrue(box.get('done'), handler.error)
        self.assertEqual(handler.status, 206)
        self.assertEqual(handler.headers_out.get('X-Playback'), 'ahead')
        self.assertEqual(
            handler.headers_out['Content-Range'],
            f'bytes 0-{len(payload) - 1}/{len(payload)}',
        )
        self.assertEqual(bytes(handler.body), payload)
        for copy in video_server._ahead_copies.values():
            if copy.thread:
                copy.thread.join(timeout=3)

    def test_finished_copy_is_readable_after_the_part_file_is_renamed(self):
        payload = b'xyz' * 40000
        dest = self.cache / 'clip.mp4'
        dest.write_bytes(payload)
        copy = video_server._AheadCopy('clip', len(payload), dest, lambda _o, _n: b'')
        # Rename happens before done is set. Readers must open the final file.
        copy.ready = len(payload)
        copy.done = False
        self.assertEqual(copy.local_file(), dest)
        handler = _Handler('/clip.mp4?play=1', 'bytes=100-')
        video_server._serve_from_ahead(
            handler, copy, 'video/mp4', len(payload), 100, len(payload) - 1, None, True,
        )
        self.assertEqual(handler.status, 206)
        self.assertEqual(bytes(handler.body), payload[100:])

    def test_prefetch_does_not_steal_the_playing_read(self):
        src = Path(self.tmp.name) / 'other.mp4'
        src.write_bytes(b'x' * 300_000)
        busy = video_server._AheadCopy('playing', 99999, self.cache / 'playing.mp4', lambda _o, _n: b'')
        busy.ready = 10
        video_server._ahead_copies['playing'] = busy
        video_server._ahead_preferred = 'playing'
        calls = {'n': 0}

        def read_at(offset, n):
            calls['n'] += 1
            return b''

        previous = video_server._file_read_at
        video_server._file_read_at = lambda _path: read_at
        self.addCleanup(lambda: setattr(video_server, '_file_read_at', previous))
        handler = _Handler(f'/{src.name}', 'bytes=0-')
        video_server._serve_video_ahead(handler, src)
        self.assertEqual(handler.status, 503)
        self.assertEqual(calls['n'], 0)

    def test_drive_playback_serves_the_prefix_then_the_rest_from_disk(self):
        payload = b'0123456789' * 12000  # 120_000
        calls = []
        blocked = threading.Event()
        release = threading.Event()

        class Resp:
            def __init__(self, data, hold):
                self.status_code = 206
                self._data = data
                self._hold = hold

            def iter_content(self, _n):
                if self._hold:
                    blocked.set()
                    release.wait(5)
                yield self._data

            def close(self):
                pass

        class Drive:
            def open_media(self, file_id, range_header=None, timeout=60):
                calls.append(range_header)
                start, end = 0, len(payload) - 1
                if range_header and range_header.startswith('bytes='):
                    spec = range_header.split('=', 1)[1]
                    a, b = spec.split('-')
                    start = int(a or 0)
                    end = int(b) if b else len(payload) - 1
                end = min(end, len(payload) - 1)
                # Hold only the read that continues past the seeded prefix.
                hold = start > 0
                return Resp(payload[start:end + 1], hold)

        prefix_dir = Path(self.tmp.name) / 'prefix'
        prefix_dir.mkdir()
        previous_dir = video_server.DRIVE_PREFIX_CACHE_DIR
        video_server.DRIVE_PREFIX_CACHE_DIR = prefix_dir
        self.addCleanup(lambda: setattr(video_server, 'DRIVE_PREFIX_CACHE_DIR', previous_dir))
        video_server.save_drive_prefix_cache('file1', len(payload), payload[:8000])
        self.addCleanup(lambda: video_server._prefer_key(None))
        old_get = video_server.get_drive_storage
        video_server.get_drive_storage = lambda: Drive()
        self.addCleanup(lambda: setattr(video_server, 'get_drive_storage', old_get))

        video_server.PLAYBACK_SLICE_BYTES = 4000
        handler = _Handler('/clip.mp4?play=1', 'bytes=0-')
        box = {}

        def serve():
            video_server._serve_drive_video_ahead(
                handler,
                {'id': 'file1', 'name': 'clip.mp4'},
                len(payload),
                'video/mp4',
            )
            box['done'] = True

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(release.set)
        self.assertTrue(blocked.wait(3))
        # Prefix bytes can go out, but the response stays open for the rest.
        self.assertFalse(box.get('done'))
        release.set()
        thread.join(timeout=3)
        self.assertTrue(box.get('done'), handler.error)
        self.assertEqual(handler.status, 206)
        self.assertEqual(handler.headers_out.get('X-Playback'), 'ahead')
        self.assertEqual(
            handler.headers_out['Content-Range'],
            f'bytes 0-{len(payload) - 1}/{len(payload)}',
        )
        self.assertEqual(bytes(handler.body), payload)
        for copy in list(video_server._ahead_copies.values()):
            if copy.thread:
                copy.thread.join(timeout=3)
        self.assertTrue(all(copy.done for copy in video_server._ahead_copies.values()), 
                        [copy.error for copy in video_server._ahead_copies.values()])
        reads_before = len(calls)

        rest = _Handler('/clip.mp4?play=1', f'bytes=4000-{len(payload) - 1}')
        video_server._serve_drive_video_ahead(
            rest,
            {'id': 'file1', 'name': 'clip.mp4'},
            len(payload),
            'video/mp4',
        )
        self.assertEqual(rest.status, 206)
        self.assertEqual(bytes(rest.body), payload[4000:])
        self.assertEqual(rest.headers_out.get('X-Playback'), 'ahead')
        # The rest was already on disk, so playback did not open Drive again.
        self.assertEqual(len(calls), reads_before)
