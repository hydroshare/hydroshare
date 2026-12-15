import shutil
import tempfile
import time
from unittest import mock

from django.contrib.auth.models import Group
from django.test import TransactionTestCase, override_settings

from hs_core import hydroshare
from hs_core.testing import MockS3TestCaseMixin
from hs_file_types import tasks, timeseries_cache, timeseries_status
from hs_file_types.models.timeseries import TimeSeriesLogicalFile
from .utils import CompositeResourceTestMixin

FIXTURE = 'hs_file_types/tests/data/ODM2_Multi_Site_One_Variable.sqlite'


class TimeseriesBuildTest(MockS3TestCaseMixin, TransactionTestCase, CompositeResourceTestMixin):

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.override = override_settings(TIMESERIES_CACHE_DIR=self.tmp)
        self.override.enable()
        group, _ = Group.objects.get_or_create(name='Hydroshare Author')
        self.user = hydroshare.create_account('ts-build@nowhere.com', username='tsbuild', first_name='Ts',
                                              last_name='Build', superuser=False, groups=[group])
        self.res_title = 'Timeseries build'
        self.create_composite_resource()
        res_file = self.add_file_to_resource(file_to_add=FIXTURE)
        TimeSeriesLogicalFile.set_file_type(self.composite_resource, self.user, res_file.id)
        self.sqlite_file = next(f for f in self.composite_resource.files.all() if f.extension == '.sqlite')
        self.key = tasks.key_for(self.composite_resource, self.sqlite_file)
        timeseries_status.clear_status(self.key)

    def tearDown(self):
        timeseries_status.clear_status(self.key)
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.composite_resource.delete()
        super().tearDown()

    def test_ensure_build_queues_once(self):
        with mock.patch.object(tasks.build_timeseries_cache, 'apply_async') as queued:
            _, first = tasks.ensure_build(self.composite_resource, self.sqlite_file)
            _, second = tasks.ensure_build(self.composite_resource, self.sqlite_file)
        self.assertEqual(queued.call_count, 1)
        self.assertEqual(first['stage'], 'queued')
        self.assertEqual(second['stage'], 'queued')

    def test_build_reports_stages_in_order(self):
        seen = []
        real = timeseries_status.set_status

        def record(key, **fields):
            if 'stage' in fields:
                seen.append(fields['stage'])
            real(key, **fields)

        with mock.patch.object(tasks, 'set_status', side_effect=record):
            tasks.build_timeseries_cache(self.composite_resource.short_id, self.sqlite_file.storage_path,
                                         self.key, self.sqlite_file.size)
        self.assertEqual([s for i, s in enumerate(seen) if i == 0 or seen[i - 1] != s],
                         ['copying', 'indexing', 'reading'])
        self.assertIsNone(timeseries_status.get_status(self.key))
        self.assertIsNotNone(timeseries_cache.read_series(self.key))
        _, status = tasks.ensure_build(self.composite_resource, self.sqlite_file)
        self.assertIsNone(status)

    def test_build_failure_sets_failed(self):
        with mock.patch.object(tasks, 'install', side_effect=RuntimeError('disk full')):
            tasks.build_timeseries_cache(self.composite_resource.short_id, self.sqlite_file.storage_path,
                                         self.key, self.sqlite_file.size)
        status = timeseries_status.get_status(self.key)
        self.assertEqual(status['stage'], 'failed')
        self.assertIn('disk full', status['error'])

    def test_failed_build_restarts_only_on_retry(self):
        timeseries_status.set_status(self.key, stage='failed', error='boom')
        with mock.patch.object(tasks.build_timeseries_cache, 'apply_async') as queued:
            _, status = tasks.ensure_build(self.composite_resource, self.sqlite_file)
            self.assertEqual(status['stage'], 'failed')
            self.assertEqual(queued.call_count, 0)
            _, status = tasks.ensure_build(self.composite_resource, self.sqlite_file, retry=True)
        self.assertEqual(status['stage'], 'queued')
        self.assertEqual(queued.call_count, 1)

    def test_stale_status_is_rebuilt(self):
        timeseries_status.set_status(self.key, stage='indexing')
        status = timeseries_status.get_status(self.key)
        self.assertTrue(timeseries_status.is_stale(status, time.time() + 120))
        self.assertFalse(timeseries_status.is_stale(status, time.time()))
        with mock.patch.object(timeseries_status.time, 'time', return_value=time.time() + 120), \
                mock.patch.object(tasks.build_timeseries_cache, 'apply_async') as queued:
            tasks.ensure_build(self.composite_resource, self.sqlite_file)
        self.assertEqual(queued.call_count, 1)

    def test_checksum_change_new_key(self):
        self.assertNotEqual(timeseries_cache.cache_key('r', 'p', 'a'), timeseries_cache.cache_key('r', 'p', 'b'))
