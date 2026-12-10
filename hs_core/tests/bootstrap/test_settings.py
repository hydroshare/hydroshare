# run with: python manage.py test hs_core.tests.serialization.test_generic_resource_meta
import unittest

from django.conf import settings

from hydroshare.settings import robots_index_enabled


class TestGenericResourceMeta(unittest.TestCase):
    def setUp(self):
        pass

    def tearDown(self):
        pass

    def test_read_yaml_into_settings(self):
        typeof = type(settings.EXTERNAL_CONFIG)
        return self.assertEqual(typeof, dict)

    def test_robots_index_defaults_to_false(self):
        self.assertFalse(robots_index_enabled(None))

    def test_robots_index_can_be_explicitly_enabled_for_production(self):
        self.assertTrue(robots_index_enabled("true"))

    def test_robots_index_fails_safe_for_unrecognized_values(self):
        self.assertFalse(robots_index_enabled("unexpected"))

    def test_robots_excluded_paths_defaults_to_api_paths(self):
        expected = ("/hsapi/", "/hsapi2/", "/django_s3/")
        self.assertEqual(settings.ROBOTS_EXCLUDED_PATHS, expected)

    def test_read_yaml_into_settings_select_values(self):
        # Testing local configuration and
        self.assertEqual(type(settings.EXTERNAL_CONFIG["HS_PATH"]), str)
        self.assertEqual(type(settings.EXTERNAL_CONFIG["HS_DATABASE"]), str)
        self.assertEqual(type(settings.EXTERNAL_CONFIG["HS_LOG_FILES"]), str)
        self.assertEqual(type(settings.EXTERNAL_CONFIG["HS_SERVICE_UID"]), int)
        self.assertEqual(type(settings.EXTERNAL_CONFIG["HS_SERVICE_GID"]), int)

        # Testing deployment options
        self.assertEqual(type(settings.EXTERNAL_CONFIG["USE_SECURITY"]), bool)
        self.assertEqual(type(settings.EXTERNAL_CONFIG["USE_HTTP_AUTH"]), bool)

        # Testing one that doesnt exist
        self.assertEqual(type(settings.EXTERNAL_CONFIG.get("NONEXISTANT")), type(None))
