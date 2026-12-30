from datetime import date
from functools import partial
from unittest import TestCase
from unittest.mock import Mock

from hs_core.hydroshare import resource
from django.contrib.auth.models import Group, User
from django.db import connection
from django.db.models import prefetch_related_objects
from django.test.utils import CaptureQueriesContext
from hs_core.models import BaseResource, Creator
from hs_core import hydroshare
from hs_core.templatetags.hydroshare_tags import resource_first_author
from hs_core.testing import MockS3TestCaseMixin


class TestGetCitation(MockS3TestCaseMixin, TestCase):
    def setUp(self):
        super(TestGetCitation, self).setUp()
        self.group, _ = Group.objects.get_or_create(name='Hydroshare Author')
        self.user = hydroshare.create_account(
            'user1@nowhere.com',
            username='user1',
            first_name='Creator_FirstName',
            last_name='Creator_LastName',
            superuser=False,
            groups=[]
        )

        self.res = hydroshare.create_resource(
            resource_type='CompositeResource',
            owner=self.user,
            title='A resource',
            keywords=['kw1', 'kw2']
        )

    def tearDown(self):
        super(TestGetCitation, self).tearDown()
        User.objects.all().delete()
        Group.objects.all().delete()
        self.res.delete()
        BaseResource.objects.all().delete()
        Creator.objects.all().delete()

    def test_first_creator_without_order_one(self):
        creator = self.res.metadata.creators.first()
        self.res.metadata.creators.filter(pk=creator.pk).update(order=4)
        self.assertEqual(self.res.first_creator, creator)
        prefetch_related_objects([self.res.metadata], 'creators')
        with CaptureQueriesContext(connection) as queries:
            self.assertIn(creator.name, resource_first_author(self.res))
        self.assertEqual(len(queries), 0)

    def test_one_author(self):
        citation = self.res.get_citation()
        hs_identifier = self.res.metadata.identifiers.all().filter(name="hydroShareIdentifier")[0]
        hs_url = hs_identifier.url
        hs_date = str(date.today().year)
        correct_citation = 'Creator_LastName, C. ({}). A resource, HydroShare, {}'\
            .format(hs_date, hs_url)
        self.assertEqual(citation, correct_citation)

    def test_two_authors_no_comma(self):
        # add a creator element
        resource.create_metadata_element(self.res.short_id, 'creator', name='John Smith')

        citation = self.res.get_citation()
        hs_identifier = self.res.metadata.identifiers.all().filter(name="hydroShareIdentifier")[0]
        hs_url = hs_identifier.url
        hs_date = str(date.today().year)
        correct_citation = 'Creator_LastName, C., ' \
                           'Smith, J. ({}). A resource, HydroShare, {}'.format(hs_date, hs_url)
        self.assertEqual(citation, correct_citation)

    def test_two_authors_comma(self):
        # add a creator element
        resource.create_metadata_element(self.res.short_id, 'creator', name='Smith, John')

        citation = self.res.get_citation()
        hs_identifier = self.res.metadata.identifiers.all().filter(name="hydroShareIdentifier")[0]
        hs_url = hs_identifier.url
        hs_date = str(date.today().year)
        correct_citation = 'Creator_LastName, C., ' \
                           'John, S. ({}). A resource, HydroShare, {}'.format(hs_date, hs_url)
        self.assertEqual(citation, correct_citation)

    def test_two_authors_multiple_first_and_last_names_comma(self):
        # add a creator element
        resource.create_metadata_element(self.res.short_id, 'creator',
                                         name='Smith William, John Mason Jingle')

        citation = self.res.get_citation()
        hs_identifier = self.res.metadata.identifiers.all().filter(name="hydroShareIdentifier")[0]
        hs_url = hs_identifier.url
        hs_date = str(date.today().year)
        correct_citation = 'Creator_LastName, C., ' \
                           'Jingle, S. J. M. ' \
                           '({}). A resource, HydroShare, {}'.format(hs_date, hs_url)
        self.assertEqual(citation, correct_citation)

    def test_two_authors_multiple_first_and_last_names_no_comma(self):
        # add a creator element
        resource.create_metadata_element(self.res.short_id, 'creator',
                                         name='John Mason Jingle Smith William')

        citation = self.res.get_citation()
        hs_identifier = self.res.metadata.identifiers.all().filter(name="hydroShareIdentifier")[0]
        hs_url = hs_identifier.url
        hs_date = str(date.today().year)
        correct_citation = 'Creator_LastName, C., ' \
                           'William, J. M. J. S. ' \
                           '({}). A resource, HydroShare, {}'.format(hs_date, hs_url)
        self.assertEqual(citation, correct_citation)

    def test_two_authors_and_organization(self):
        # add a creator element
        resource.create_metadata_element(self.res.short_id, 'creator',
                                         name='Smith William, John Mason Jingle')
        resource.create_metadata_element(self.res.short_id, 'creator',
                                         organization='U.S. Geological Survey')

        citation = self.res.get_citation()
        hs_identifier = self.res.metadata.identifiers.all().filter(name="hydroShareIdentifier")[0]
        hs_url = hs_identifier.url
        hs_date = str(date.today().year)
        correct_citation = 'Creator_LastName, C., ' \
                           'Jingle, S. J. M., ' \
                           'U.S. Geological Survey ' \
                           '({}). A resource, HydroShare, {}'.format(hs_date, hs_url)
        self.assertEqual(citation, correct_citation)

    def test_parse_citation_name(self):
        name = "Smith Tanner, John Morley"
        parsed_name = self.res.parse_citation_name(name)
        self.assertEqual(parsed_name, 'Smith Tanner, J. M., ')

        name = "Smith Tanner, John Morley"
        parsed_name = self.res.parse_citation_name(name)
        self.assertEqual(parsed_name, 'Smith Tanner, J. M., ')

        name = "Smith, John Morley"
        parsed_name = self.res.parse_citation_name(name, is_non_hs_user=True)
        self.assertEqual(parsed_name, 'Morley, S. J., ')

        name = "John Morley Smith"
        parsed_name = self.res.parse_citation_name(name, is_non_hs_user=True)
        self.assertEqual(parsed_name, 'Smith, J. M., ')

        name = "Smith, John Morley Tanner"
        parsed_name = self.res.parse_citation_name(name, is_non_hs_user=True)
        self.assertEqual(parsed_name, 'Tanner, S. J. M., ')

        name = "John Morley Tanner Smith"
        parsed_name = self.res.parse_citation_name(name, is_non_hs_user=True)
        self.assertEqual(parsed_name, 'Smith, J. M. T., ')

        name = "Smith"
        parsed_name = self.res.parse_citation_name(name, is_non_hs_user=True)
        self.assertEqual(parsed_name, 'Smith, ')

        name = ""
        parsed_name = self.res.parse_citation_name(name, is_non_hs_user=True)
        self.assertEqual(parsed_name, "Failed to generate citation - invalid creator name.")

        name = "  John   Morley   Smith  "
        parsed_name = self.res.parse_citation_name(name.strip(), is_non_hs_user=True)
        self.assertEqual(parsed_name, 'Smith, J. M., ')


class TestCachedCreatorOrder(TestCase):
    def setUp(self):
        self.resource = Mock(short_id='example')
        self.resource.parse_citation_name = partial(BaseResource.parse_citation_name, self.resource)
        self.resource.cached_metadata = {
            'title': 'Streamflow',
            'modified': '2025-01-01',
            'identifiers': [{'name': 'hydroShareIdentifier', 'url': 'https://example.org/data'}],
            'creators': [],
        }

    def test_no_creators(self):
        self.assertEqual(BaseResource.get_citation(self.resource), 'Failed to generate citation.')
        self.assertEqual(resource_first_author([]), '')

    def test_creator_order(self):
        for first, last in [(1, 2), (1, 7), (3, 8)]:
            with self.subTest(first=first, last=last):
                creators = [{'order': last, 'organization': 'Water Lab'}, {'order': first, 'name': 'Jane Doe'}]
                self.resource.cached_metadata['creators'] = creators
                self.assertEqual(BaseResource.get_citation(self.resource),
                                 'Doe, J., Water Lab (2025). Streamflow, HydroShare, https://example.org/data')
                self.assertEqual(resource_first_author(creators), '<span>Jane Doe</span>')
                self.assertEqual([c['order'] for c in creators], [last, first])

    def test_ties_and_unordered_creators_keep_input_order(self):
        creators = [
            {'name': 'Lake'},
            {'order': 4, 'name': 'Brook'},
            {'order': None, 'name': 'River'},
            {'order': 4, 'name': 'Creek'},
        ]
        self.resource.cached_metadata['creators'] = creators
        self.assertEqual(resource_first_author(creators), '<span>Brook</span>')
        self.assertEqual(BaseResource.get_citation(self.resource),
                         'Brook, Creek, Lake, River (2025). Streamflow, HydroShare, https://example.org/data')

    def test_empty_name(self):
        creators = [{'order': 2, 'name': ''}]
        self.resource.cached_metadata['creators'] = creators
        self.assertEqual(resource_first_author(creators), '')
        self.assertEqual(BaseResource.get_citation(self.resource), 'Failed to generate citation.')
        creators[0]['organization'] = 'Water Lab'
        self.assertEqual(resource_first_author(creators), '<span>Water Lab</span>')
        self.assertEqual(BaseResource.get_citation(self.resource),
                         'Water Lab (2025). Streamflow, HydroShare, https://example.org/data')

    def test_active_creator_link(self):
        creators = [{'order': 4, 'name': 'Jane Doe', 'relative_uri': '/user/2/', 'is_active_user': True}]
        self.assertEqual(resource_first_author(creators), '<a href="/user/2/">Jane Doe</a>')

    def test_single_creator_and_custom_citation(self):
        creators = [{'order': 5, 'organization': 'Water Lab'}]
        self.resource.cached_metadata['creators'] = creators
        for custom in ['Preferred citation', 'Failed to generate citation.']:
            self.resource.metadata.citation.first.return_value = custom
            self.assertEqual(BaseResource.get_citation(self.resource),
                             'Water Lab (2025). Streamflow, HydroShare, https://example.org/data')
            self.assertEqual(BaseResource.get_custom_citation(self.resource), custom)
        self.assertEqual(resource_first_author(creators), '<span>Water Lab</span>')
