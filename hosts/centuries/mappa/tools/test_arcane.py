"""Arcane v3 source regression tests (stdlib only)."""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sync import Norm, from_arcane, from_netbox

GOOD = 'f353df6e-20fe-4c0f-b194-71e742f15fc3'
OFFLINE = '30e4bec7-ae5f-4e68-80c8-334933498d8e'
BAD_PAGES = 'a8c6693d-feb2-4a7b-94fe-3795e4d87dee'


class ArcaneSourceTest(unittest.TestCase):
    def setUp(self):
        self.requests = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                u = urlsplit(self.path)
                requests.append(u.path)
                agent = u.path.split('/')[3]
                start = int(parse_qs(u.query).get('start', [0])[0])
                if agent == OFFLINE:
                    self.send_error(503, 'Agent is not connected')
                    return
                if agent == '0':
                    rows = []
                    total = 0
                else:
                    # The server caps page size at one. BAD_PAGES repeats the first ID.
                    cid = start if agent != BAD_PAGES else 0
                    rows = [{'id': str(cid), 'state': 'running', 'names': ['/fixture-' + str(cid)]}]
                    total = 2
                body = json.dumps({'success': True, 'data': rows,
                                   'pagination': {'totalItems': total, 'hasNextPage': start + len(rows) < total}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.env = patch.dict(os.environ, {'ARCANE_URL': f'http://127.0.0.1:{self.server.server_port}', 'ARCANE_API_KEY': 'fixture'})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_pages_and_unavailable_agents_preserve_fallback(self):
        hosts = [{'id': name, 'services': ['git-fallback']} for name in ('good', 'offline', 'bad', 'local')]
        drift = []
        self.assertTrue(from_arcane(hosts, Norm({}), drift, agents={'good': GOOD, 'offline': OFFLINE, 'bad': BAD_PAGES, 'local': '0'}))
        self.assertEqual([x['services'] for x in hosts], [['fixture-0', 'fixture-1'], ['git-fallback'], ['git-fallback'], []])
        self.assertEqual({e['object'] for e in drift}, {'offline', 'bad'})
        self.assertEqual(self.requests.count(f'/api/agents/{GOOD}/containers'), 2)
        self.assertNotIn('/api/agents', self.requests)
        self.assertNotIn('/api/environments', self.requests)

    def test_no_mapping_and_duplicate_ids_do_not_fetch(self):
        hosts = [{'id': 'one'}, {'id': 'two'}, {'id': 'bad'}]
        drift = []
        self.assertFalse(from_arcane(hosts, Norm({}), drift, agents={}))
        self.assertFalse(from_arcane(hosts, Norm({}), drift, agents={'one': GOOD, 'two': GOOD, 'bad': 'bad/id'}))
        self.assertEqual(self.requests, [])
        self.assertTrue(drift)

    def test_netbox_mapping_keeps_ids_out_of_published_hosts(self):
        fixture = [{'id': 1, 'name': 'nastradamus.sqrd.link', 'custom_fields': {'arcane_environment_id': 0}},
                   {'id': 2, 'name': 'centuries.sqrd.link', 'custom_fields': {'arcane_environment_id': GOOD}},
                   {'id': 3, 'name': 'unmapped.sqrd.link', 'custom_fields': {'arcane_environment_id': None}}]
        agents = {}
        with patch.dict(os.environ, {'NETBOX_URL': 'http://example.invalid', 'NETBOX_TOKEN': 'fixture'}):
            with patch('sync.netbox_all', side_effect=[fixture[:1], fixture[1:], [], []]):
                hosts, _ = from_netbox(Norm({}), [], agents=agents)
        self.assertEqual(agents, {'nastradamus': '0', 'centuries': GOOD})
        self.assertTrue(all('arcane_environment_id' not in h for h in hosts))


if __name__ == '__main__':
    unittest.main()
