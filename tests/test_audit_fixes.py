"""Regression tests for the 2026-12 audit fixes (1.1.6)."""
import datetime
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import keyring

from clipcompiler import batch, gemini, job, store
from clipcompiler.context import resolve
from clipcompiler.media import Cancelled
from clipcompiler.reel import dedupe, discover
from clipcompiler.render import frame_cuts
from clipcompiler.store import file_hash
from clipcompiler.ui.api import Api
from tests.fake_gemini import FakeGemini
from tests.helpers import clip
from tests.test_context import lead, moment
from tests.test_settings import MemoryKeyring


class BatchFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(); cls.root = Path(cls.temp.name)
        cls.source = cls.root/'clips'; cls.source.mkdir()
        for i in range(4):
            clip(cls.source/f'2026-10-0{i+1} 20-00-10.mp4', seconds=3, frequency=300+100*i)
        cls.clips = discover(cls.source)

    @classmethod
    def tearDownClass(cls): cls.temp.cleanup()

    def setUp(self):
        self.work = tempfile.TemporaryDirectory(); w = Path(self.work.name)
        self.cache, self.job_dir, self.gc = w/'cache', w/'job', FakeGemini()

    def tearDown(self): self.work.cleanup()

    def submit(self, **options):
        return batch.submit(self.clips, self.job_dir, self.cache, self.gc, model='m', workers=2, **options)

    def uploads(self):
        return sum(1 for c in self.gc.calls if c[0] == 'upload')

    def test_no_budget_left_uploads_nothing(self):
        # Stage 1 used the whole budget: 0.0 left must cap everything, not mean "no cap".
        state = self.submit(max_usd=0.)
        self.assertEqual((state['status'], state['clips'], self.uploads()), ('nothing', {}, 0))

    def test_resume_after_cancel_uploads_again_instead_of_dropping_every_clip(self):
        cancel = threading.Event()
        def stop_after_two(e):
            if e['type'] == 'batch_upload' and e['done'] >= 2: cancel.set()
        with self.assertRaises(Cancelled):
            self.submit(emit=stop_after_two, cancel=cancel)
        self.assertEqual(batch.load(self.job_dir)['clips'], {})   # Deleted at Google, so forgotten here.
        state = self.submit()
        self.assertEqual((len(state['clips']), state['failed']), (4, []))
        self.assertTrue(state['job'])

    def test_cancel_during_the_processing_check_stops_at_once(self):
        cancel = threading.Event(); gets = []
        real_get = self.gc.files.get
        def get(name):
            gets.append(name); cancel.set(); return real_get(name)
        self.gc.files.get = get
        with self.assertRaises(Cancelled):
            self.submit(cancel=cancel)
        self.assertEqual(len(gets), 1)   # Not one check per upload.
        self.assertEqual(self.gc.files.store, {})

    def test_uploads_past_googles_48_hours_are_uploaded_again(self):
        self.gc.batches.create = lambda **kw: (_ for _ in ()).throw(RuntimeError('refused'))
        with self.assertRaises(RuntimeError):
            self.submit()
        state = batch.load(self.job_dir)
        old = (datetime.datetime.now() - datetime.timedelta(hours=47)).isoformat(timespec='seconds')
        for c in state['clips'].values(): c['uploaded'] = old
        batch.save(self.job_dir, state)
        self.gc = FakeGemini()   # Google has deleted the old uploads.
        state = self.submit()
        self.assertEqual((len(state['clips']), state['failed']), (4, []))
        self.assertEqual(self.uploads(), 5)   # 4 clips again + the request file.

    def test_old_state_without_upload_times_uses_its_creation_time(self):
        state = {'created': (datetime.datetime.now() - datetime.timedelta(hours=50)).isoformat(), 'clips': {'a': {}}}
        self.assertEqual(batch.forget_expired(state)['clips'], {})
        state = {'created': datetime.datetime.now().isoformat(), 'clips': {'a': {}}}
        self.assertEqual(batch.forget_expired(state)['clips'], {'a': {}})


class ResolveTests(unittest.TestCase):
    def test_a_setup_never_replays_a_moment_from_two_moments_back(self):
        first = moment(source='a', clip_wall=100., start=2., end=7., recorded_at=130.)     # wall 102-107
        second = moment(source='a', clip_wall=100., start=10., end=15., recorded_at=130.)  # wall 110-115
        third = moment(source='a', clip_wall=100., start=22., end=28., recorded_at=130.,
                       lead=[lead('a', 100., 3., 6.)])                                     # setup inside `first`
        out = resolve([first, second, third])
        self.assertEqual(out[2]['lead'], [])


class ReelFixTests(unittest.TestCase):
    def test_replay_merge_keeps_the_better_lens_score(self):
        best = dict(id='a', score=9, funny_score=9, clip_wall=104., start=1., end=8., duration=30.)   # Wall 105-112.
        other = dict(id='b', score=7, funny_score=7, clip_wall=90., start=10., end=25., duration=30.)   # Holds the union.
        merged = dedupe([best, other])
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]['score'], merged[0]['funny_score']), (9, 9))

    def test_same_source_out_of_order_is_not_trimmed_away(self):
        common = dict(source='x', source_path='x.mp4', duration=30.)
        later = dict(common, id='l', start=20., end=28.)
        earlier = dict(common, id='e', start=2., end=8.)
        cuts = frame_cuts([later, earlier], 30)
        self.assertEqual([(c['start'], c['end']) for c in cuts], [(20., 28.), (2., 8.)])


class ScanFixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.cache = self.root/'cache'; self.cache.mkdir()

    def tearDown(self): self.temp.cleanup()

    def test_a_second_copy_of_one_video_is_left_out(self):
        a = self.root/'2026-10-01 20-00-10.mp4'; clip(a, seconds=2)
        b = self.root/'2026-10-02 20-00-10.mp4'; b.write_bytes(a.read_bytes())
        rows = job.scan([(1., None, a), (2., None, b)], self.cache)
        self.assertEqual([r['path'] for r in rows], [a])

    def test_a_clip_gone_mid_scan_is_marked_unreadable(self):
        gone = self.root/'gone.mp4'
        rows = job.scan([(1., None, gone)], self.cache)
        self.assertEqual((rows[0]['digest'], rows[0]['size']), (None, 0))

    def test_live_judging_judges_one_copy_only(self):
        a = self.root/'2026-10-01 20-00-10.mp4'; clip(a, seconds=2)
        b = self.root/'2026-10-02 20-00-10.mp4'; b.write_bytes(a.read_bytes())
        calls = []
        def fake(path, stop):
            calls.append(path.name)
            return {'summary': 's', 'moments': []}
        job.JudgeJob([(1., None, a), (2., None, b)], self.cache, self.root, judge_fn=fake, workers=2).run()
        self.assertEqual(len(calls), 1)


class StoreFixTests(unittest.TestCase):
    def test_atomic_json_retries_a_locked_file_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'run.json'; real = os.replace; fails = [2]
            def flaky(a, b):
                if fails[0]: fails[0] -= 1; raise PermissionError(5, 'Access is denied')
                return real(a, b)
            with patch('clipcompiler.store.os.replace', flaky):
                store.atomic_json(path, {'ok': 1})
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'ok': 1})
            self.assertEqual([p.name for p in Path(d).iterdir()], ['run.json'])

    def test_atomic_json_failure_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as d:
            def locked(a, b): raise PermissionError(5, 'Access is denied')
            with patch('clipcompiler.store.os.replace', locked), patch('clipcompiler.store.time.sleep'):
                with self.assertRaises(PermissionError):
                    store.atomic_json(Path(d)/'run.json', {})
            self.assertEqual(list(Path(d).iterdir()), [])


class AskRetryTests(unittest.TestCase):
    def test_a_dropped_connection_is_asked_again(self):
        from google.genai import errors
        class Models:
            calls = 0
            def generate_content(self, **kw):
                Models.calls += 1
                if Models.calls == 1: raise ConnectionResetError('reset by peer')
                class R: text = '{"summary": "s", "moments": []}'; usage_metadata = None; model_version = 'm'
                return R()
        class GC: models = Models()
        class Instant(threading.Event):
            def wait(self, timeout=None): return self.is_set()
        uploaded = type('U', (), {'uri': 'u', 'mime_type': 'video/mp4', 'name': 'files/1'})()
        ask = {'prompt': 'p', 'schema': {}, 'version': 'v'}
        try:
            gemini.ask_one(GC(), 'm', Path('c.mp4'), uploaded, Instant(), ask, errors)
        except (AttributeError, TypeError):
            pass   # Usage bookkeeping on the fake response; the retry is what is under test.
        self.assertEqual(Models.calls, 2)


class ApiFixTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'ACC_HOME': self.home.name}); self.env.start()
        self.previous = keyring.get_keyring(); keyring.set_keyring(MemoryKeyring())
        self.api = Api(judge_fn=lambda p, s: {'summary': 's', 'moments': []})
        root = Path(self.home.name)
        self.a, self.b = root/'Compilation A', root/'Compilation B'
        for folder in (self.a, self.b):
            folder.mkdir()
            (folder/'run.json').write_text(json.dumps({'status': 'batch_waiting', 'judge_mode': 'batch'}), encoding='utf-8')

    def tearDown(self):
        keyring.set_keyring(self.previous); self.env.stop(); self.home.cleanup()

    def test_a_background_save_goes_to_its_own_run(self):
        self.api._run_dir, self.api._run = self.b, {'status': 'review'}   # The user opened B meanwhile.
        self.api._save_run(self.a, {'status': 'rendered'})
        self.assertEqual(json.loads((self.a/'run.json').read_text(encoding='utf-8'))['status'], 'rendered')
        self.assertEqual(json.loads((self.b/'run.json').read_text(encoding='utf-8'))['status'], 'batch_waiting')

    def test_cancel_stops_the_uploading_run_only(self):
        self.api._job, self.api._job_dir, self.api._cancel = 'collect', self.a, threading.Event()
        self.api.cancel_batch(str(self.b))   # Another run: cancelled on its own, A keeps uploading.
        self.assertFalse(self.api._cancel.is_set())
        self.assertEqual(json.loads((self.b/'run.json').read_text(encoding='utf-8'))['status'], 'cancelled')
        self.api.cancel_batch(str(self.a))   # Stage 2 uploads run as 'collect': Cancel must stop them.
        self.assertTrue(self.api._cancel.is_set())

    def test_pending_batches_count_in_every_known_folder(self):
        (self.a/'batch').mkdir()
        batch.save(self.a/'batch', {'clips': {'abc': {}, 'def:triage1': {}}, 'status': 'JOB_STATE_PENDING'})
        self.api._remember(self.a)
        self.api._settings.output = str(Path(self.home.name)/'elsewhere')
        self.assertEqual(self.api._pending_batch_digests(), {'abc', 'def'})


if __name__ == '__main__':
    unittest.main()
