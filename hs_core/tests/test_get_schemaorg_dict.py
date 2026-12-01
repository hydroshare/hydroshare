"""Tests for the schema.org/JSON-LD in the resource landing page's ``<script id="schemaorg">`` tag.

The tag (AbstractResource.get_schemaorg_dict) is generated from the same source as the
``user_metadata.json``/``system_metadata.json`` files that hs_extract merges into
``dataset_metadata.json`` (HydroshareMetadataAdapter for user metadata, plus the schema.org compliant
system metadata: dates and distribution). The mapping of individual metadata elements is unit tested in
test_hydroshare_schemaorg_adapter.py; these tests cover the tag as a whole.
"""

import hashlib
import json
import tempfile
import time
import uuid
from unittest import mock

from celery import current_app
from django.contrib.auth.models import Group
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase

from hs_cloudnative_schemas.schema.base import DataDownload
from hs_core import hydroshare
from hs_core import page_processors
from hs_core.hydroshare.utils import current_site_url
from hs_core.models import (SPDX_ALGORITHM, SPDX_ALGORITHM_MD5, SPDX_CHECKSUM, SPDX_CHECKSUM_TYPE, BaseResource,
                            NON_SCHEMAORG_USER_METADATA_FIELDS,
                            SPDX_CHECKSUM_VALUE)
from hs_core.testing import MockS3TestCaseMixin

# keys of system_metadata.json that are not schema.org compliant and therefore not in the tag
NON_SCHEMAORG_SYSTEM_KEYS = ("resource_id", "doi", "viewCount", "status")
DATE_KEYS = ("dateCreated", "dateModified", "datePublished")

# ----------------------------------------------------------------------------------------------
# Allow-list of the schema.org properties our metadata models produce, per @type, used to guard against
# non schema.org properties (such as 'relation') creeping into the tag. It lists only properties the models
# can emit, not the whole schema.org vocabulary: when a model gains a field that ends up in the tag, check
# that it is a schema.org property of that @type (https://schema.org/<Type>) and add it here.
# https://validator.schema.org/ remains the authoritative check.
# ----------------------------------------------------------------------------------------------
_CREATIVE_WORK = {
    "additionalType", "associatedMedia", "citation", "contributor", "creativeWorkStatus", "creator",
    "dateCreated", "dateModified", "datePublished", "description", "funding", "hasPart", "identifier",
    "inLanguage", "isAccessibleForFree", "isPartOf", "keywords", "license", "name", "provider", "publisher",
    "sameAs", "spatialCoverage", "subjectOf", "temporalCoverage", "url", "version",
}
_MEDIA_OBJECT = {"contentSize", "contentUrl", "encodingFormat", "isPartOf", "name", "sha256"}
SCHEMAORG_PROPERTIES = {
    # additionalProperty is accepted by validator.schema.org on a Dataset
    "Dataset": _CREATIVE_WORK | {"additionalProperty", "distribution", "includedInDataCatalog",
                                 "sourceOrganization", "variableMeasured"},
    "CreativeWork": _CREATIVE_WORK,
    "DataCatalog": {"description", "name", "url"},
    "MediaObject": _MEDIA_OBJECT,
    "DataDownload": _MEDIA_OBJECT | {"associatedMedia", "description", "measurementMethod",
                                     "measurementTechnique", "url"},
    "Person": {"affiliation", "email", "identifier", "name", "url"},
    "Organization": {"address", "name", "url"},
    "Place": {"geo", "name"},
    "GeoCoordinates": {"latitude", "longitude"},
    "GeoShape": {"box"},
    "Grant": {"description", "funder", "identifier", "name"},
    "DefinedTerm": {"description", "name"},
    "PropertyValue": {"description", "maxValue", "minValue", "name", "propertyID", "unitCode", "url", "value"},
}
# science-on-schema.org checksum: spdx terms used as full IRIs
SPDX_PROPERTIES = {SPDX_CHECKSUM_TYPE: {SPDX_CHECKSUM_VALUE, SPDX_ALGORITHM}}


def _schemaorg_violations(node, path="$"):
    """Return the properties in a JSON-LD tree that are not allowed for the @type of their object."""
    violations = []
    if isinstance(node, list):
        for index, item in enumerate(node):
            violations.extend(_schemaorg_violations(item, f"{path}[{index}]"))
    elif isinstance(node, dict):
        node_type = node.get("@type")
        allowed = SCHEMAORG_PROPERTIES.get(node_type) or SPDX_PROPERTIES.get(node_type)
        for key, value in node.items():
            if key.startswith("@"):
                continue
            if allowed is None:
                violations.append(f"{path}.{key} (object has no known @type: {node_type!r})")
            elif key not in allowed and not (key == SPDX_CHECKSUM and node_type == "DataDownload"):
                violations.append(f"{path}.{key} (not a property of {node_type})")
            violations.extend(_schemaorg_violations(value, f"{path}.{key}"))
    return violations


def _strip_none(value):
    """Recursively drop None values from dicts (the tag is dumped with exclude_none)."""
    if isinstance(value, dict):
        return {k: _strip_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_none(v) for v in value]
    return value


def _import_hs_event_s3_tasks():
    """Import hs_event_s3.tasks, keeping the test run's Celery app current.

    Importing it creates the hs_event_s3 Celery app, which makes itself the current app. hs_core's shared
    tasks follow the current app, so they would then no longer run eagerly in the rest of the test run.
    """
    previous_app = current_app._get_current_object()
    from hs_event_s3 import tasks
    previous_app.set_current()
    return tasks


class TestGetSchemaorgDict(MockS3TestCaseMixin, TestCase):
    """Test AbstractResource.get_schemaorg_dict() and the landing page tag built from it."""

    def setUp(self):
        super().setUp()
        self.group, _ = Group.objects.get_or_create(name='Hydroshare Author')
        self.user = hydroshare.create_account(
            'test_user@email.com',
            username='testuser' + uuid.uuid4().hex,
            first_name='Test',
            last_name='User',
            password='testpassword1',
            superuser=False,
            groups=[self.group],
        )
        self.resource = hydroshare.create_resource(
            resource_type='CompositeResource',
            owner=self.user,
            title='Test Resource',
        )

    def tearDown(self):
        self.resource.delete()
        self.user.delete()
        self.group.delete()
        super().tearDown()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _read_json(self, file_name):
        istorage = self.resource.get_s3_storage()
        with istorage.download(f"{self.resource.short_id}/.hsmetadata/{file_name}") as json_file:
            return json.loads(json_file.read())

    def _publish(self, bag_checksum=None):
        if bag_checksum:
            self.resource.bag_checksum = bag_checksum
            self.resource.save()
        self.resource.set_published(True)
        self.resource.metadata.create_element('date', type='published', start_date=self.resource.updated)

    def _set_sharing_status(self, sharing_status):
        if sharing_status == 'published':
            self._publish(bag_checksum='65d3616852dbf7b1a6d4b53b00626032')
        elif sharing_status in ('public', 'discoverable'):
            setattr(self.resource.raccess, sharing_status, True)
            self.resource.raccess.save()

    def _add_rich_metadata(self):
        """Populate the resource with every kind of metadata element that ends up in the tag."""
        md = self.resource.metadata
        md.create_element('description', abstract='An abstract with <b>markup</b> & "quotes"')
        md.create_element('subject', value='hydrology')
        md.create_element(
            'creator', name='Doe, Jane', organization='Utah State University', email='jane@example.com',
            address='123 Main St', phone='555-1234', homepage='https://example.com/jane',
            identifiers={'ORCID': 'https://orcid.org/0000-0002-1825-0097'})
        md.create_element('creator', organization='Utah Water Research Laboratory')
        md.create_element(
            'contributor', name='Smith, John', organization='Utah State University',
            identifiers={'ORCID': 'https://orcid.org/0000-0002-1825-0097',
                         'ResearchGateID': 'https://www.researchgate.net/profile/John_Smith'})
        md.create_element('coverage', type='period', value={'name': 'Period', 'start': '2020-01-01',
                                                            'end': '2020-12-31'})
        md.create_element('coverage', type='box', value={'name': 'Box', 'northlimit': 41.5, 'eastlimit': -110.0,
                                                         'southlimit': 40.0, 'westlimit': -112.0,
                                                         'units': 'Decimal degrees'})
        md.create_element('fundingagency', agency_name='National Science Foundation', award_title='Award',
                          award_number='NSF-12345', agency_url='https://nsf.gov')
        md.create_element('relation', type='isPartOf', value='https://www.hydroshare.org/resource/abc/')
        md.create_element('relation', type='hasPart', value='https://www.hydroshare.org/resource/def/')
        md.create_element('relation', type='references', value='Some referenced paper')
        md.create_element('identifier', name='ISBN', url='https://example.com/isbn/1234')
        self.resource.extra_metadata = {'project': 'Test project'}
        self.resource.save()

    def _build_request(self):
        request = RequestFactory().get('/')
        SessionMiddleware(lambda r: None).process_request(request)
        request.session.save()
        request.user = self.user
        return request

    # ------------------------------------------------------------------
    # single source of truth: the tag is the schema.org subset of dataset_metadata.json
    # ------------------------------------------------------------------

    def test_tag_matches_merged_metadata_files(self):
        """The tag equals user_metadata.json merged with system_metadata.json (the same way hs_extract
        builds dataset_metadata.json), minus the non schema.org user and system keys."""
        self._add_rich_metadata()
        for sharing_status in ('private', 'discoverable', 'public', 'published'):
            with self.subTest(sharing_status=sharing_status):
                self._set_sharing_status(sharing_status)
                self.resource.write_django_metadata_json_files()
                user_metadata = self._read_json("user_metadata.json")
                # the non schema.org user metadata stays in the file, but not in the tag
                self.assertTrue(user_metadata['relation'])
                for key in NON_SCHEMAORG_USER_METADATA_FIELDS:
                    user_metadata.pop(key)
                system_metadata = self._read_json("system_metadata.json")
                for key in NON_SCHEMAORG_SYSTEM_KEYS:
                    system_metadata.pop(key)

                tag = self.resource.get_schemaorg_dict()
                self.assertEqual(tag, _strip_none({**user_metadata, **system_metadata}))
                self.assertEqual(tag['creativeWorkStatus']['name'], sharing_status.capitalize())

    def test_tag_reflects_metadata_edits_immediately(self):
        """The tag is generated from the database, not from the (asynchronously generated) S3 files."""
        self.assertNotIn('temporalCoverage', self.resource.get_schemaorg_dict())
        self.resource.metadata.create_element(
            'coverage', type='period', value={'name': 'Period', 'start': '2020-01-01', 'end': '2020-12-31'})
        self.resource.metadata.update_element('title', self.resource.metadata.title.id, value='New Title')

        tag = self.resource.get_schemaorg_dict()
        self.assertEqual(tag['name'], 'New Title')
        self.assertIn('temporalCoverage', tag)
        self.assertEqual(tag['distribution'][0]['name'], 'New Title (BagIt Archive)')

    def test_basic_fields(self):
        tag = self.resource.get_schemaorg_dict()
        resource_url = f"{current_site_url()}/resource/{self.resource.short_id}"
        self.assertEqual(tag['@context'], 'https://schema.org/')
        self.assertEqual(tag['@type'], 'Dataset')
        self.assertEqual(tag['@id'], f"{resource_url}#schemaorg")
        self.assertEqual(tag['url'], resource_url)
        self.assertEqual(tag['name'], 'Test Resource')
        self.assertIn(self.resource.short_id, tag['subjectOf'][0]['url'])
        self.assertEqual(tag['provider']['name'], 'HydroShare')
        self.assertEqual(tag['creator'][0]['name'], self.resource.metadata.creators.first().name)

    def test_published_resource_ids(self):
        self._publish()
        tag = self.resource.get_schemaorg_dict()
        doi_url = f"https://doi.org/10.4211/hs.{self.resource.short_id}"
        self.assertEqual(tag['@id'], f"{doi_url}#schemaorg")
        self.assertEqual(tag['url'], doi_url)
        self.assertIn(f"{current_site_url()}/resource/{self.resource.short_id}", tag['sameAs'])
        self.assertEqual(tag['creativeWorkStatus']['name'], 'Published')
        self.assertIn('publisher', tag)

    # ------------------------------------------------------------------
    # dates (system metadata)
    # ------------------------------------------------------------------

    def test_dates_in_tag_and_system_metadata_but_not_user_metadata(self):
        self.resource.write_django_metadata_json_files()
        user_metadata = self._read_json("user_metadata.json")
        system_metadata = self._read_json("system_metadata.json")
        tag = self.resource.get_schemaorg_dict()

        for key in DATE_KEYS:
            self.assertNotIn(key, user_metadata)
        for metadata in (tag, system_metadata):
            self.assertEqual(metadata['dateCreated'], self.resource.created.isoformat())
            self.assertEqual(metadata['dateModified'], self.resource.updated.isoformat())
        # unpublished resource: datePublished is null in system metadata and left out of the tag
        self.assertIsNone(system_metadata['datePublished'])
        self.assertNotIn('datePublished', tag)

    def test_date_published_for_published_resource(self):
        self._publish()
        self.resource.write_django_metadata_json_files()
        published = self.resource.metadata.dates.get(type='published').start_date
        self.assertEqual(self.resource.get_schemaorg_dict()['datePublished'], published.isoformat())
        self.assertEqual(self._read_json("system_metadata.json")['datePublished'], published.isoformat())
        self.assertNotIn('datePublished', self._read_json("user_metadata.json"))

    # ------------------------------------------------------------------
    # distribution (system metadata)
    # ------------------------------------------------------------------

    def test_distribution_unpublished(self):
        self.resource.write_django_metadata_json_files()
        tag = self.resource.get_schemaorg_dict()
        self.assertEqual(tag['distribution'], self._read_json("system_metadata.json")['distribution'])
        self.assertNotIn('distribution', self._read_json("user_metadata.json"))

        self.assertEqual(len(tag['distribution']), 1)
        distribution = tag['distribution'][0]
        DataDownload.model_validate(distribution)
        self.assertEqual(distribution['@type'], 'DataDownload')
        self.assertEqual(distribution['name'], 'Test Resource (BagIt Archive)')
        self.assertEqual(distribution['contentUrl'],
                         f"{current_site_url()}/hsapi/resource/{self.resource.short_id}/")
        self.assertEqual(distribution['encodingFormat'], 'application/zip')
        self.assertEqual(distribution['contentSize'], '0.000 KB')
        self.assertNotIn(SPDX_CHECKSUM, distribution)

    def test_distribution_published_has_spdx_md5_checksum(self):
        self._publish(bag_checksum='65d3616852dbf7b1a6d4b53b00626032')
        self.resource.write_django_metadata_json_files()
        distribution = self.resource.get_schemaorg_dict()['distribution']
        self.assertEqual(distribution, self._read_json("system_metadata.json")['distribution'])
        self.assertEqual(distribution[0][SPDX_CHECKSUM], [{
            "@type": SPDX_CHECKSUM_TYPE,
            SPDX_CHECKSUM_VALUE: '65d3616852dbf7b1a6d4b53b00626032',
            SPDX_ALGORITHM: {"@id": SPDX_ALGORITHM_MD5},
        }])

    def test_bag_creation_for_published_resource_writes_checksum_to_system_metadata(self):
        """The bag checksum is only known once the bag is built (after publication); building it must
        refresh system_metadata.json so dataset_metadata.json carries the same checksum as the tag."""
        from hs_core.tasks import create_bag_by_s3

        self._publish()
        self.resource.write_django_metadata_json_files()
        self.assertNotIn(SPDX_CHECKSUM, self._read_json("system_metadata.json")['distribution'][0])

        create_bag_by_s3(self.resource.short_id)
        self.resource.refresh_from_db()
        # the checksum is the real MD5 of the stored bag (not the multipart S3 ETag)
        with self.resource.get_s3_storage().download(self.resource.bag_path) as bag_file:
            self.assertEqual(self.resource.bag_checksum, hashlib.md5(bag_file.read()).hexdigest())
        distribution = self._read_json("system_metadata.json")['distribution']
        self.assertEqual(distribution[0][SPDX_CHECKSUM][0][SPDX_CHECKSUM_VALUE], self.resource.bag_checksum)
        self.assertEqual(distribution, self.resource.get_schemaorg_dict()['distribution'])

    def test_bag_creation_for_unpublished_resource_skips_checksum(self):
        """The bag MD5 is only computed (and stored) for published resources."""
        from hs_core.tasks import create_bag_by_s3

        create_bag_by_s3(self.resource.short_id)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.bag_checksum, '')
        self.assertNotIn(SPDX_CHECKSUM, self.resource.get_schemaorg_dict()['distribution'][0])

    def test_distribution_omits_multipart_etag_checksum(self):
        """Bags created before the MD5 was computed while zipping stored the S3 ETag as bag_checksum; for a
        multipart upload that is not an MD5 and must not be published."""
        self._publish(bag_checksum='d41d8cd98f00b204e9800998ecf8427e-3')
        self.assertNotIn(SPDX_CHECKSUM, self.resource.get_schemaorg_dict()['distribution'][0])

    def test_distribution_content_size_follows_file_changes(self):
        """Adding/deleting files rewrites system_metadata.json, so distribution stays current."""
        upload = SimpleUploadedFile('test.txt', b'x' * 2500)
        hydroshare.add_resource_files(self.resource.short_id, upload)
        self.resource.refresh_from_db()
        system_metadata = self._read_json("system_metadata.json")
        self.assertEqual(system_metadata['distribution'][0]['contentSize'], '2.500 KB')
        self.assertEqual(system_metadata['distribution'], self.resource.get_schemaorg_dict()['distribution'])
        modified_after_add = system_metadata['dateModified']

        hydroshare.delete_resource_file(self.resource.short_id, 'test.txt', self.user)
        system_metadata = self._read_json("system_metadata.json")
        self.assertEqual(system_metadata['distribution'][0]['contentSize'], '0.000 KB')
        self.assertGreaterEqual(system_metadata['dateModified'], modified_after_add)

    def test_distribution_updated_by_s3_proxy_bulk_upload_events(self):
        """Files uploaded through hs-s3-proxy bypass Django; the hs_event_s3 task that links them to the
        resource must also rewrite system_metadata.json -- once per batch of uploads, not once per file."""
        tasks = _import_hs_event_s3_tasks()

        # pre-existing format, so linking the files doesn't create a format element (whose save signal
        # would rewrite the metadata files anyway)
        self.resource.metadata.create_element('format', value='text/plain')
        self.resource.write_django_metadata_json_files()
        pending_key = tasks._system_metadata_write_pending_key(self.resource.short_id)
        self.addCleanup(cache.delete, pending_key)
        self.addCleanup(cache.delete, tasks._system_metadata_last_upload_key(self.resource.short_id))

        with mock.patch.object(tasks.write_system_metadata, 'apply_async') as apply_async:
            for index in range(3):
                object_path = f"{self.resource.file_path}/s3_upload_{index}.txt"
                with tempfile.NamedTemporaryFile(mode='w') as temp_file:
                    temp_file.write('x' * 1500)
                    temp_file.flush()
                    self.resource.get_s3_storage().saveFile(temp_file.name, object_path)
                tasks.process_s3_event("s3:PutObject", "bucket", object_path, self.user.username, self.user.id)

        self.assertEqual(self.resource.files.count(), 3)
        apply_async.assert_called_once_with(
            args=[self.resource.short_id], countdown=tasks.SYSTEM_METADATA_WRITE_DELAY)
        # nothing written yet
        self.assertEqual(self._read_json("system_metadata.json")['distribution'][0]['contentSize'], '0.000 KB')

        # once uploads have been quiet for the delay, the scheduled write covers all three files and clears
        # the pending flag
        quiet_time = time.time() + tasks.SYSTEM_METADATA_WRITE_DELAY + 1
        with mock.patch.object(tasks.time, 'time', return_value=quiet_time):
            tasks.write_system_metadata(self.resource.short_id)
        self.assertEqual(self._read_json("system_metadata.json")['distribution'][0]['contentSize'], '4.500 KB')
        self.assertIsNone(cache.get(pending_key))

    def _schedule_system_metadata_write_at(self, tasks, upload_time):
        """Record an upload to the resource at upload_time, with the write task's queueing mocked out."""
        with mock.patch.object(tasks.time, 'time', return_value=upload_time), \
                mock.patch.object(tasks.write_system_metadata, 'apply_async'):
            tasks.schedule_system_metadata_write(self.resource.short_id)

    def test_system_metadata_write_postponed_by_recent_upload(self):
        """Each upload resets the wait: a write task that fires within the delay of an upload reschedules."""
        tasks = _import_hs_event_s3_tasks()
        resource_id = self.resource.short_id
        pending_key = tasks._system_metadata_write_pending_key(resource_id)
        self.addCleanup(cache.delete, pending_key)
        self.addCleanup(cache.delete, tasks._system_metadata_last_upload_key(resource_id))

        start = time.time()
        self._schedule_system_metadata_write_at(tasks, start)
        # a second upload just before the scheduled write fires
        self._schedule_system_metadata_write_at(tasks, start + tasks.SYSTEM_METADATA_WRITE_DELAY - 1)

        with mock.patch.object(tasks.time, 'time', return_value=start + tasks.SYSTEM_METADATA_WRITE_DELAY), \
                mock.patch.object(tasks.write_system_metadata, 'apply_async') as apply_async, \
                mock.patch.object(BaseResource, 'write_system_metadata_json_file') as write_file:
            tasks.write_system_metadata(resource_id)
        write_file.assert_not_called()
        # rescheduled for the delay after the second upload
        apply_async.assert_called_once_with(args=[resource_id], countdown=tasks.SYSTEM_METADATA_WRITE_DELAY - 1)
        self.assertIsNotNone(cache.get(pending_key))

        # once the delay after the last upload has passed, it writes and clears the pending flag
        with mock.patch.object(tasks.time, 'time',
                               return_value=start + 2 * tasks.SYSTEM_METADATA_WRITE_DELAY - 1), \
                mock.patch.object(tasks.write_system_metadata, 'apply_async') as apply_async, \
                mock.patch.object(BaseResource, 'write_system_metadata_json_file') as write_file:
            tasks.write_system_metadata(resource_id)
        write_file.assert_called_once_with()
        apply_async.assert_not_called()
        self.assertIsNone(cache.get(pending_key))

    def test_system_metadata_write_not_postponed_past_max_delay(self):
        """Continuous uploads can't postpone the write beyond the max delay after the batch's first upload."""
        tasks = _import_hs_event_s3_tasks()
        resource_id = self.resource.short_id
        pending_key = tasks._system_metadata_write_pending_key(resource_id)
        self.addCleanup(cache.delete, pending_key)
        self.addCleanup(cache.delete, tasks._system_metadata_last_upload_key(resource_id))

        start = time.time()
        self._schedule_system_metadata_write_at(tasks, start)
        # still uploading right at the max delay
        max_time = start + tasks.SYSTEM_METADATA_WRITE_MAX_DELAY
        self._schedule_system_metadata_write_at(tasks, max_time)

        with mock.patch.object(tasks.time, 'time', return_value=max_time), \
                mock.patch.object(tasks.write_system_metadata, 'apply_async') as apply_async, \
                mock.patch.object(BaseResource, 'write_system_metadata_json_file') as write_file:
            tasks.write_system_metadata(resource_id)
        write_file.assert_called_once_with()
        apply_async.assert_not_called()
        self.assertIsNone(cache.get(pending_key))

    def test_failed_system_metadata_scheduling_clears_pending_flag(self):
        """If the write can't be queued, the pending flag is cleared so the retried event schedules it again."""
        tasks = _import_hs_event_s3_tasks()

        pending_key = tasks._system_metadata_write_pending_key(self.resource.short_id)
        self.addCleanup(cache.delete, pending_key)
        self.addCleanup(cache.delete, tasks._system_metadata_last_upload_key(self.resource.short_id))
        with mock.patch.object(tasks.write_system_metadata, 'apply_async', side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                tasks.schedule_system_metadata_write(self.resource.short_id)
        self.assertIsNone(cache.get(pending_key))

    # ------------------------------------------------------------------
    # schema.org compliance
    # ------------------------------------------------------------------

    def test_tag_uses_only_schemaorg_properties(self):
        self._add_rich_metadata()
        for sharing_status in ('private', 'published'):
            with self.subTest(sharing_status=sharing_status):
                self._set_sharing_status(sharing_status)
                tag = self.resource.get_schemaorg_dict()
                self.assertEqual(_schemaorg_violations(tag), [], json.dumps(tag, indent=2))

    # ------------------------------------------------------------------
    # query cost (the tag is generated on every landing page load)
    # ------------------------------------------------------------------

    def test_rdf_graph_looks_up_resource_once(self):
        from hs_core.models import BaseResource
        metadata = self.resource.metadata
        with mock.patch.object(BaseResource.objects, 'filter', wraps=BaseResource.objects.filter) as mock_filter:
            graph = metadata.get_rdf_graph()
            self.assertEqual(mock_filter.call_count, 1)
            # the lookup is only reused while building the graph
            self.assertEqual(metadata.resource.short_id, self.resource.short_id)
            self.assertEqual(mock_filter.call_count, 2)
        self.assertIn(f"/resource/{self.resource.short_id}", graph.serialize(format='turtle').decode())

    # ------------------------------------------------------------------
    # landing page
    # ------------------------------------------------------------------

    def test_page_context_includes_schemaorg_json(self):
        # get_page_context is the single dispatcher used by every resource type's page
        # processor; both edit and readonly branches should get the schemaorg_json key.
        for resource_edit in (False, True):
            with self.subTest(resource_edit=resource_edit):
                context = page_processors.get_page_context(
                    self.resource, self.user, resource_edit=resource_edit,
                    request=self._build_request(), content_model=self.resource)
                self.assertEqual(context['schemaorg_json'], self.resource.get_schemaorg_dict())

    def test_page_context_tolerates_schemaorg_failure(self):
        with mock.patch.object(type(self.resource), 'get_schemaorg_dict', side_effect=ValueError('bad metadata')):
            context = page_processors.get_page_context(
                self.resource, self.user, request=self._build_request(), content_model=self.resource)
        self.assertIsNone(context['schemaorg_json'])

    def _get_landing_page_tag(self, response):
        html = response.content.decode()
        start_marker = '<script id="schemaorg" type="application/ld+json">'
        if start_marker not in html:
            return None
        start = html.index(start_marker) + len(start_marker)
        return html[start:html.index('</script>', start)]

    def test_landing_page_renders_tag(self):
        self.resource.metadata.update_element(
            'title', self.resource.metadata.title.id, value='Title </script><b>&')
        self.client.login(username=self.user.username, password='testpassword1')
        response = self.client.get(self.resource.get_absolute_url())
        self.assertEqual(response.status_code, 200)

        tag_content = self._get_landing_page_tag(response)
        self.assertIsNotNone(tag_content)
        # characters that could break out of the script element are escaped
        self.assertNotIn('</script><b>', tag_content)
        self.assertIn('\\u003c/script\\u003e\\u003cb\\u003e\\u0026', tag_content)
        self.resource.refresh_from_db()
        self.assertEqual(json.loads(tag_content), self.resource.get_schemaorg_dict())

    def test_landing_page_renders_without_tag_on_failure(self):
        self.client.login(username=self.user.username, password='testpassword1')
        with mock.patch('hs_core.models.AbstractResource.get_schemaorg_dict', side_effect=ValueError('bad')):
            response = self.client.get(self.resource.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self._get_landing_page_tag(response))
