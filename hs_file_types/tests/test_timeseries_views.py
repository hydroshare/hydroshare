import math
import shutil
import tempfile
from unittest import mock
from urllib.parse import quote

import numpy as np
from django.contrib.auth.models import Group
from django.test import Client, TransactionTestCase, override_settings

from hs_core import hydroshare
from hs_core.testing import MockS3TestCaseMixin
from hs_file_types import tasks, timeseries_cache, timeseries_status
from hs_file_types.models.timeseries import TimeSeriesLogicalFile
from .utils import CompositeResourceTestMixin

FIXTURE = 'hs_file_types/tests/data/ODM2_Multi_Site_One_Variable.sqlite'
SERIES_1 = '182d8fa3-1ebc-11e6-ad49-f45c8999816f'


def run_now(args):
    tasks.build_timeseries_cache(*args)


class TimeseriesViewsTest(MockS3TestCaseMixin, TransactionTestCase, CompositeResourceTestMixin):

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.override = override_settings(TIMESERIES_CACHE_DIR=self.tmp)
        self.override.enable()
        group, _ = Group.objects.get_or_create(name='Hydroshare Author')
        self.user = hydroshare.create_account('ts-views@nowhere.com', username='tsviews', first_name='Ts',
                                              last_name='Views', superuser=False, groups=[group])
        self.res_title = 'Timeseries views'
        self.keys = []
        self.client = Client()

    def tearDown(self):
        for key in self.keys:
            timeseries_status.clear_status(key)
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.composite_resource.delete()
        super().tearDown()

    def _make(self, public=True, folder=''):
        self.create_composite_resource()
        res_file = self.add_file_to_resource(file_to_add=FIXTURE, upload_folder=folder)
        TimeSeriesLogicalFile.set_file_type(self.composite_resource, self.user, res_file.id)
        if public:
            self.composite_resource.raccess.public = True
            self.composite_resource.raccess.discoverable = True
            self.composite_resource.raccess.save()
        aggr = TimeSeriesLogicalFile.objects.first()
        sqlite_file = aggr.get_main_file
        self.keys.append(tasks.key_for(self.composite_resource, sqlite_file))
        timeseries_status.clear_status(self.keys[-1])
        return aggr.aggregation_name

    def _url(self, kind, agg_path, **params):
        query = '&'.join([f'agg_path={quote(agg_path)}'] + [f'{k}={v}' for k, v in params.items()])
        return f'/hsapi/_internal/{self.composite_resource.short_id}/timeseries/{kind}/?{query}'

    def _ready(self, agg_path):
        with mock.patch.object(tasks.build_timeseries_cache, 'apply_async', side_effect=run_now):
            return self.client.get(self._url('series', agg_path))

    def test_series_anonymous_public_ok(self):
        agg_path = self._make()
        with mock.patch.object(tasks.build_timeseries_cache, 'apply_async'):
            response = self.client.get(self._url('series', agg_path))
        self.assertIn(response.status_code, (200, 202))

    def test_series_anonymous_private_forbidden(self):
        agg_path = self._make(public=False)
        response = self.client.get(self._url('series', agg_path))
        self.assertEqual(response.status_code, 403)

    def test_series_building_returns_202_with_stage(self):
        agg_path = self._make()
        with mock.patch.object(tasks.build_timeseries_cache, 'apply_async'):
            response = self.client.get(self._url('series', agg_path))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['stage'], 'queued')

    def test_series_ready_returns_extents(self):
        agg_path = self._make()
        self._ready(agg_path)
        response = self.client.get(self._url('series', agg_path))
        self.assertEqual(response.status_code, 200)
        series = response.json()['series']
        self.assertEqual(len(series), 7)
        self.assertIn(SERIES_1, {s['series_id'] for s in series})

    def test_values_binary_layout(self):
        agg_path = self._make()
        self._ready(agg_path)
        response = self.client.get(self._url('values', agg_path, series_id=SERIES_1))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/octet-stream')
        n = int(response['X-Point-Count'])
        body = b''.join(response.streaming_content) if response.streaming else response.content
        self.assertEqual(n, 1440)
        self.assertEqual(len(body), 16 * n)
        data = np.frombuffer(body, '<f8')
        self.assertTrue((np.diff(data[:n]) > 0).all())
        _, expected = timeseries_cache.query_values(self.keys[-1], SERIES_1, None, None)
        self.assertTrue(np.allclose(data[n:], expected, equal_nan=True))
        self.assertFalse(math.isnan(data[n]))

    def test_values_window(self):
        agg_path = self._make()
        self._ready(agg_path)
        begin = 1199170800000
        response = self.client.get(self._url('values', agg_path, series_id=SERIES_1, begin=begin,
                                             end=begin + 3600000))
        self.assertEqual(int(response['X-Point-Count']), 3)

    def test_values_not_ready_409(self):
        agg_path = self._make()
        response = self.client.get(self._url('values', agg_path, series_id=SERIES_1))
        self.assertEqual(response.status_code, 409)

    def test_values_unknown_series_404(self):
        agg_path = self._make()
        self._ready(agg_path)
        response = self.client.get(self._url('values', agg_path, series_id='nope'))
        self.assertEqual(response.status_code, 404)

    def test_unknown_aggregation_404(self):
        self._make()
        response = self.client.get(self._url('series', 'no/such.sqlite'))
        self.assertEqual(response.status_code, 404)

    def test_values_bad_range_400(self):
        agg_path = self._make()
        self._ready(agg_path)
        response = self.client.get(self._url('values', agg_path, series_id=SERIES_1, begin='abc'))
        self.assertEqual(response.status_code, 400)

    def test_agg_path_with_space_and_unicode(self):
        agg_path = self._make(folder='my data/río')
        self.assertIn('my data/río', agg_path)
        with mock.patch.object(tasks.build_timeseries_cache, 'apply_async'):
            response = self.client.get(self._url('series', agg_path))
        self.assertIn(response.status_code, (200, 202))

    def test_retry_clears_failed(self):
        agg_path = self._make()
        timeseries_status.set_status(self.keys[-1], stage='failed', error='boom')
        with mock.patch.object(tasks.build_timeseries_cache, 'apply_async'):
            response = self.client.get(self._url('series', agg_path, retry=1))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['stage'], 'queued')
