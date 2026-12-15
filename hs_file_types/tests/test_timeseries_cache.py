import math
import os
import shutil
import sqlite3
import tempfile
import time

from django.test import SimpleTestCase, override_settings

FIXTURE = 'hs_file_types/tests/data/ODM2_Multi_Site_One_Variable.sqlite'
SERIES_1 = '182d8fa3-1ebc-11e6-ad49-f45c8999816f'
# 2008-01-01 00:00:00 at UTC-7 is 2008-01-01 07:00:00 UTC
SERIES_1_FIRST_UTC_MS = 1199170800000
HALF_HOUR_MS = 30 * 60 * 1000


class TimeseriesCacheTest(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cache_root = os.path.join(self.tmp, 'cache')
        self.override = override_settings(TIMESERIES_CACHE_DIR=self.cache_root)
        self.override.enable()
        self.stages = []

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _copy_fixture(self, name='src.sqlite'):
        path = os.path.join(self.tmp, name)
        shutil.copy(FIXTURE, path)
        return path

    def _on_stage(self, stage, **fields):
        self.stages.append((stage, fields))

    def _install(self, key='k1', src=None):
        from hs_file_types import timeseries_cache as tc
        tc.install(src or self._copy_fixture(), key, self._on_stage)
        return tc

    def test_install_creates_index_and_series_json(self):
        tc = self._install()
        db = os.path.join(tc.cache_dir('k1'), 'data.sqlite')
        con = sqlite3.connect(db)
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")]
        self.assertIn('ix_tsrv_result_time', names)
        uuids = {r[0] for r in con.execute('SELECT ResultUUID FROM Results')}
        series = tc.read_series('k1')
        self.assertEqual({s['series_id'] for s in series}, uuids)
        for s in series:
            (count,) = con.execute(
                'SELECT COUNT(*) FROM TimeSeriesResultValues v JOIN Results r ON r.ResultID = v.ResultID '
                'WHERE r.ResultUUID = ?', (s['series_id'],)).fetchone()
            self.assertEqual(s['count'], count)
        con.close()
        first = next(s for s in series if s['series_id'] == SERIES_1)
        self.assertEqual(first['begin'], SERIES_1_FIRST_UTC_MS)
        self.assertEqual([s for s, _ in self.stages], ['indexing', 'reading'])
        self.assertEqual(self.stages[0][1]['value_count'], 9973)

    def test_install_leaves_source_schema_untouched(self):
        self._install()
        con = sqlite3.connect(FIXTURE)
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")]
        con.close()
        self.assertNotIn('ix_tsrv_result_time', names)

    def test_read_series_not_ready(self):
        from hs_file_types import timeseries_cache as tc
        self.assertIsNone(tc.read_series('missing'))

    def test_to_utc_ms_formats(self):
        from hs_file_types.timeseries_cache import to_utc_ms
        self.assertEqual(to_utc_ms('2015-01-01 12:00:00', -7), 1420138800000)
        self.assertEqual(to_utc_ms('2015-01-01T12:00:00', -7), 1420138800000)
        self.assertEqual(to_utc_ms('2015-01-01 12:00:00.000', -7), 1420138800000)
        self.assertEqual(to_utc_ms('2015-01-01', 0), 1420070400000)

    def test_query_values_window_and_order(self):
        tc = self._install()
        begin = SERIES_1_FIRST_UTC_MS + 10 * HALF_HOUR_MS
        end = begin + 9 * HALF_HOUR_MS
        t, v = tc.query_values('k1', SERIES_1, begin, end)
        self.assertEqual(len(t), 10)
        self.assertEqual(t[0], begin)
        self.assertEqual(t[-1], end)
        self.assertTrue((t[1:] > t[:-1]).all())

    def test_query_values_whole_series(self):
        tc = self._install()
        t, v = tc.query_values('k1', SERIES_1, None, None)
        self.assertEqual(len(t), 1440)

    def test_query_values_t_separator(self):
        src = self._copy_fixture()
        con = sqlite3.connect(src)
        con.execute("UPDATE TimeSeriesResultValues SET ValueDateTime = REPLACE(ValueDateTime, ' ', 'T') "
                    "WHERE ResultID = 1")
        con.commit()
        con.close()
        tc = self._install(src=src)
        begin = SERIES_1_FIRST_UTC_MS + 10 * HALF_HOUR_MS
        t, _ = tc.query_values('k1', SERIES_1, begin, begin + 9 * HALF_HOUR_MS)
        self.assertEqual(len(t), 10)
        self.assertEqual(t[0], begin)

    def test_query_values_nodata_becomes_nan(self):
        src = self._copy_fixture()
        con = sqlite3.connect(src)
        con.execute("UPDATE TimeSeriesResultValues SET DataValue = -9999 "
                    "WHERE ResultID = 1 AND ValueDateTime = '2008-01-01 00:30:00'")
        con.commit()
        con.close()
        tc = self._install(src=src)
        t, v = tc.query_values('k1', SERIES_1, SERIES_1_FIRST_UTC_MS, SERIES_1_FIRST_UTC_MS + 2 * HALF_HOUR_MS)
        self.assertEqual(len(v), 3)
        self.assertTrue(math.isnan(v[1]))
        self.assertFalse(math.isnan(v[0]))

    def test_query_values_empty_window(self):
        tc = self._install()
        t, v = tc.query_values('k1', SERIES_1, 0, 1000)
        self.assertEqual(len(t), 0)
        self.assertEqual(len(v), 0)

    def test_query_values_unknown_series(self):
        tc = self._install()
        with self.assertRaises(tc.SeriesNotFound):
            tc.query_values('k1', 'not-a-series', None, None)

    def test_cache_key_varies_with_checksum(self):
        from hs_file_types.timeseries_cache import cache_key
        self.assertNotEqual(cache_key('r', 'p', 'a'), cache_key('r', 'p', 'b'))
        self.assertEqual(cache_key('r', 'p', 'a'), cache_key('r', 'p', 'a'))

    def test_evict_lru(self):
        from hs_file_types import timeseries_cache as tc
        for i, key in enumerate(['old', 'mid', 'new']):
            tc.install(self._copy_fixture(f'{key}.sqlite'), key, self._on_stage)
            stamp = time.time() - (3 - i) * 100
            os.utime(os.path.join(tc.cache_dir(key), 'ready'), (stamp, stamp))
        one = tc.entry_size('new')
        tc.evict(max_bytes=int(one * 2.5), keep='old')
        self.assertTrue(os.path.isdir(tc.cache_dir('old')))
        self.assertFalse(os.path.isdir(tc.cache_dir('mid')))
        self.assertTrue(os.path.isdir(tc.cache_dir('new')))
