"""/api/instance/shutdown: только локальный клиент с заголовком, без межсайтовых запросов из браузера."""

import os
import sys
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask

import instance_routes

LOCAL = {'X-Requested-With': instance_routes.SHUTDOWN_CLIENT}


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.before_request(instance_routes.access_check)
        app.add_url_rule('/api/instance/shutdown', 'shutdown', instance_routes.shutdown, methods=['POST'])
        self.client = app.test_client()
        patcher = patch.object(instance_routes.manager, 'stop_own', return_value=4321)
        self.stop_own = patcher.start()
        self.addCleanup(patcher.stop)
        managed = patch.object(instance_routes.paths, 'IS_MANAGED', False)
        managed.start()
        self.addCleanup(managed.stop)

    def test_cross_site_form_post_is_rejected(self):
        response = self.client.post('/api/instance/shutdown', data={},
                                    headers={'Origin': 'http://evil.example'})
        self.assertEqual(response.status_code, 403)
        self.stop_own.assert_not_called()

    def test_request_without_client_header_is_rejected(self):
        response = self.client.post('/api/instance/shutdown', json={})
        self.assertEqual(response.status_code, 403)
        self.stop_own.assert_not_called()

    def test_foreign_origin_is_rejected_even_with_header(self):
        response = self.client.post('/api/instance/shutdown', json={},
                                    headers={**LOCAL, 'Origin': 'http://evil.example'})
        self.assertEqual(response.status_code, 403)
        self.stop_own.assert_not_called()

    def test_local_client_stops_the_instance(self):
        response = self.client.post('/api/instance/shutdown', json={}, headers=LOCAL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'status': 'success', 'pid': 4321})
        self.stop_own.assert_called_once()


if __name__ == '__main__':
    unittest.main()
