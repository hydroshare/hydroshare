import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory

from hs_core.views import resource_folder_hierarchy as views


class SameFolderMoveTest(SimpleTestCase):
    def setUp(self):
        resource = MagicMock(root_path='res')
        self.storage = resource.get_s3_storage.return_value
        self.storage.exists.return_value = True
        self.actions = {}
        for name in ('authorize', 'ResourceFile', 's3_path_is_directory', 'delete_resource_file',
                     'remove_folder', 'move_to_folder'):
            patcher = patch.object(views, name)
            self.actions[name] = patcher.start()
            self.addCleanup(patcher.stop)
        self.actions['authorize'].return_value = resource, None, MagicMock()
        self.actions['ResourceFile'].resource_path_is_acceptable.return_value = 'folder', 'file'
        self.actions['s3_path_is_directory'].side_effect = lambda store, path: not path.endswith('.csv')

    def move(self, sources, target, override):
        request = APIRequestFactory().post('/', {
            'source_paths': json.dumps(sources), 'target_path': target, 'file_override': str(override),
        })
        return views.data_store_move_to_folder(request, pk='res')

    def test_same_folder_rejects_entire_request_before_overwrite(self):
        for sources, target in [(['a.csv'], ''), (['sub/a.csv'], 'sub/'), (['sub'], ''),
                                (['other/b.csv', 'sub/a.csv'], 'sub')]:
            for override in (False, True):
                with self.subTest(sources=sources, target=target, override=override):
                    response = self.move(sources, target, override)
                    self.assertEqual(response.status_code, 400)
                    for action in ('delete_resource_file', 'remove_folder', 'move_to_folder'):
                        self.actions[action].assert_not_called()

    def test_different_folder_still_prompts_before_overwrite(self):
        self.assertEqual(self.move(['sub/a.csv'], 'other', False).status_code, 300)
        self.actions['delete_resource_file'].assert_not_called()
        self.assertEqual(self.move(['sub/a.csv'], 'other', True).status_code, 200)
        self.actions['delete_resource_file'].assert_called_once()
        self.actions['move_to_folder'].assert_called_once()
