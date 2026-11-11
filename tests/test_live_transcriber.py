"""Live chunked transcription: cut-point search and chunk bookkeeping.

Uses real ffmpeg/ffprobe on small synthetic recordings; Whisper is replaced by
a fake that returns one segment spanning each chunk it is given.

Run: python -m unittest discover -s tests -v
"""
import asyncio
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import wave
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bot'))
import live_transcriber as live_mod  # noqa: E402

SR = live_mod.SAMPLE_RATE


def _speech(seconds: float, gaps: list[float], gap_len: float = 0.8, seed: int = 0) -> np.ndarray:
    """Noise standing in for speech, with silent gaps starting at `gaps`."""
    rng = np.random.default_rng(seed)
    x = (rng.standard_normal(int(seconds * SR)) * 6000).clip(-32000, 32000).astype(np.int16)
    for g in gaps:
        x[int(g * SR):int((g + gap_len) * SR)] = 0
    return x


def _make_mp4(path: Path, samples: np.ndarray) -> None:
    wav = path.with_suffix('.src.wav')
    with wave.open(str(wav), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(samples.tobytes())
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'error', '-i', str(wav), '-c:a', 'aac', '-b:a', '128k',
         '-movflags', '+frag_keyframe+empty_moov+default_base_moof', str(path)],
        check=True,
    )
    wav.unlink()


def _concat(parts: list[Path], out: Path) -> None:
    lst = out.with_suffix('.txt')
    lst.write_text(''.join(f"file '{p}'\n" for p in parts))
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
                    '-i', str(lst), '-c', 'copy', str(out)], check=True)


class FakeRecorder:
    def __init__(self, output_path: Path):
        self.output_path = output_path
        self.parts: list[Path] = [output_path]
        self.active: float | None = None
        self.finalizing = False

    def live_segments(self):
        if self.finalizing:
            return None
        return list(self.parts), self.active


class FindCutTests(unittest.TestCase):
    def test_cut_lands_in_the_pause_not_on_the_mark(self):
        x = _speech(60, gaps=[33.0])
        cut = live_mod.find_cut(x, target_s=30, window_s=6)
        self.assertGreater(cut, 33.0)
        self.assertLess(cut, 33.8)

    def test_prefers_the_pause_closest_to_the_mark(self):
        x = _speech(60, gaps=[26.0, 31.0])
        cut = live_mod.find_cut(x, target_s=30, window_s=6)
        self.assertGreater(cut, 31.0)
        self.assertLess(cut, 31.8)

    def test_no_pause_still_returns_a_point_in_the_window(self):
        x = _speech(60, gaps=[])
        cut = live_mod.find_cut(x, target_s=30, window_s=6)
        self.assertGreaterEqual(cut, 24)
        self.assertLessEqual(cut, 36)

    def test_short_audio_falls_back_to_the_end(self):
        x = _speech(0.2, gaps=[])
        self.assertAlmostEqual(live_mod.find_cut(x, target_s=30, window_s=6), 0.2, places=3)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'needs ffmpeg')
class LiveTranscriberTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.calls: list[tuple[str, float]] = []  # (model, chunk seconds)

        async def fake_transcribe(audio, model, language):
            if str(audio).endswith('.wav'):
                with wave.open(str(audio)) as w:
                    dur = w.getnframes() / w.getframerate()
            else:
                dur = await live_mod.probe_duration(audio)
            self.calls.append((model, dur))
            return [(0.0, dur, f'chunk{len(self.calls)}')]

        self.patches = [
            patch.object(live_mod, 'LIVE_CHUNK_SECS', 20),
            patch.object(live_mod, 'LIVE_CUT_WINDOW_SECS', 5),
            patch.object(live_mod, '_LIVE_LAG_SECS', 0),
            patch.object(live_mod.transcriber_mod, 'transcribe_segments', fake_transcribe),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _live(self, rec, **kw):
        return live_mod.LiveTranscriber(rec, default_model='medium', language='id', label='test', **kw)

    def _assert_contiguous(self, live, total):
        segs = live.segments
        self.assertAlmostEqual(segs[0][0], 0.0, places=2)
        for (_, e1, _), (s2, _, _) in zip(segs, segs[1:]):
            self.assertAlmostEqual(e1, s2, delta=0.05)
        self.assertAlmostEqual(segs[-1][1], total, delta=0.1)

    async def test_chunks_cut_at_pauses_and_finish_covers_the_rest(self):
        mp4 = self.dir / 'rec.mp4'
        _make_mp4(mp4, _speech(65, gaps=[22.0, 44.0]))
        rec = FakeRecorder(mp4)
        rec.active = 65.0
        locked = []

        async def on_locked(model, auto):
            locked.append((model, auto))

        live = self._live(rec, on_locked=on_locked)
        await live._poll()
        self.assertEqual(locked, [('medium', True)])
        self.assertEqual(len(self.calls), 2)          # 65s → two 20±5s chunks, tail waits
        starts = [s for s, _, _ in live.segments]
        self.assertGreater(starts[1], 22.0)
        self.assertLess(starts[1], 22.8)               # first cut inside the 22s pause
        self.assertGreater(live.done_until, 44.0)
        self.assertLess(live.done_until, 44.8)         # second cut inside the 44s pause
        # Partial transcript is on disk already.
        self.assertTrue((self.dir / 'rec.txt').exists())

        rec.finalizing = True
        txt, srt = await live.finish(str(mp4))
        self.assertEqual(len(self.calls), 3)
        self._assert_contiguous(live, 65.0)
        self.assertEqual(Path(txt).read_text().splitlines(), ['chunk1', 'chunk2', 'chunk3'])
        self.assertIn('00:00:22,', Path(srt).read_text())

    async def test_paused_segments_map_onto_the_merged_timeline(self):
        p1 = self.dir / 'rec.mp4'
        p2 = self.dir / 'rec.part2.mp4'
        _make_mp4(p1, _speech(30, gaps=[21.0], seed=1))
        _make_mp4(p2, _speech(40, gaps=[19.0], seed=2))
        rec = FakeRecorder(p1)
        rec.parts = [p1, p2]
        rec.active = 40.0
        live = self._live(rec)
        live.choose('large-v3')
        await live._poll()
        # part1: chunk to the 21s pause, then its 9s tail; part2: one chunk.
        self.assertEqual([m for m, _ in self.calls], ['large-v3'] * 3)
        starts = [s for s, _, _ in live.segments]
        self.assertAlmostEqual(starts[2], 30.0, delta=0.1)   # part2 starts at 30s
        self.assertGreater(live.done_until, 30 + 19.0)
        self.assertLess(live.done_until, 30 + 19.8)

        merged = self.dir / 'merged.mp4'
        _concat([p1, p2], merged)
        rec.finalizing = True
        await live.finish(str(merged))
        self._assert_contiguous(live, await live_mod.probe_duration(merged))

    async def test_mode_is_changeable_until_the_first_chunk_then_locked(self):
        mp4 = self.dir / 'rec.mp4'
        _make_mp4(mp4, _speech(30, gaps=[]))
        rec = FakeRecorder(mp4)
        rec.active = 10.0
        live = self._live(rec)
        self.assertEqual(live.end_action(), 'prompt')
        self.assertTrue(live.choose('end'))
        await live._poll()
        self.assertEqual(self.calls, [])               # "wait till end": nothing live
        self.assertTrue(live.choose('large-v3'))
        await live._poll()
        self.assertFalse(live.locked)                  # 10s < one chunk: still open
        rec.active = 30.0
        await live._poll()
        self.assertTrue(live.locked)
        self.assertFalse(live.choose('skip'))
        self.assertEqual(live.end_action(), 'live')
        self.assertEqual(live.model, 'large-v3')

    async def test_short_meeting_in_live_mode_transcribes_the_whole_file(self):
        mp4 = self.dir / 'rec.mp4'
        _make_mp4(mp4, _speech(12, gaps=[]))
        rec = FakeRecorder(mp4)
        rec.active = 12.0
        live = self._live(rec)
        live.choose('medium')
        await live._poll()
        self.assertEqual(self.calls, [])
        rec.finalizing = True
        await live.finish(str(mp4))
        self.assertEqual(len(self.calls), 1)
        self._assert_contiguous(live, 12.0)

    async def test_skip_and_end_do_not_go_live(self):
        live = self._live(FakeRecorder(self.dir / 'x.mp4'))
        live.choose('skip')
        self.assertEqual(live.end_action(), 'skip')
        live.choose('end')
        self.assertEqual(live.end_action(), 'prompt')


if __name__ == '__main__':
    unittest.main()
