"""On-demand mount + Supabase ledger, against an in-memory PostgREST/Storage fake (httpx.MockTransport).
No network, no AppFolio, no email."""
import hashlib, json, threading, time, unittest
from urllib.parse import unquote
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from renewal_mount import mount_renewals
from renewal_supabase import SupabaseRenewalStore
from renewal_test_fixtures import Source, Browser, LIVE, JANE, ANN, sha

KEYS = {'appfolio_renewal_runs': [('id',), ('owner', 'request_id')], 'appfolio_renewal_items': [('run', 'ordinal')], 'appfolio_renewal_submissions': [('fingerprint',)]}
ACTIVE = {'queued', 'running', 'awaiting_otp'}

class FakeSupabase:
    def __init__(self, objects): self.t = {k: [] for k in KEYS}; self.objects = objects; self.lock = threading.Lock()
    def match(self, row, params):
        for k, v in params.items():
            if k in ('select', 'order', 'limit'): continue
            op, val = v.split('.', 1)
            if op == 'eq' and str(row.get(k)) != val: return False
            if op == 'in' and str(row.get(k)) not in val.strip('()').split(','): return False
        return True
    def __call__(self, req):
        with self.lock:
            path = unquote(req.url.path)
            if path.startswith('/storage/v1/object/appfolio-emails/'):
                b = self.objects.get(path.split('appfolio-emails/', 1)[1]); return httpx.Response(200 if b else 404, content=b or b'')
            table = path.rsplit('/', 1)[1]; rows = self.t[table]; params = dict(req.url.params)
            if req.method == 'GET':
                out = [r for r in rows if self.match(r, params)]
                if params.get('order') == 'created.desc': out.sort(key=lambda r: -r['created'])
                return httpx.Response(200, json=out[:int(params.get('limit', 1000))])
            body = json.loads(req.content)
            if req.method == 'POST':
                new = body if isinstance(body, list) else [body]
                for n in new:
                    for key in KEYS[table]:
                        if any(all(r.get(k) == n.get(k) for k in key) for r in rows): return httpx.Response(409, json={})
                    if table == 'appfolio_renewal_runs' and n['status'] in ACTIVE and any(r['status'] in ACTIVE for r in rows): return httpx.Response(409, json={})
                rows.extend(dict(n) for n in new); return httpx.Response(201, json=new)
            hit = [r for r in rows if self.match(r, params)]
            for r in hit: r.update(body)
            return httpx.Response(200, json=hit)

class Closing(Browser):
    def __init__(self, *a, **k): super().__init__(*a, **k); self.opened = self.closed = 0
    def __enter__(self): self.opened += 1; return self
    def __exit__(self, *_): self.closed += 1

class MountTests(unittest.TestCase):
    def make(self, browser, otp_ttl=5):
        self.source = Source(); self.browser = browser
        self.db = FakeSupabase(dict(self.source.blobs))
        ledger = SupabaseRenewalStore('https://db.test', 'server-only-key', transport=httpx.MockTransport(self.db))
        self.app = FastAPI()
        @self.app.get('/legacy/notices')
        def legacy(): return {'ok': True}
        mount_renewals(self.app, config={}, staff=lambda: ('staff', 'Bearer staff-token'), ledger=ledger, source=self.source,
                       browser_factory=lambda: self.browser, enabled=True, otp_ttl=otp_ttl)
        self.c = TestClient(self.app); self.addCleanup(self.c.close)
    def start(self, items, key='request-key-000000001'):
        return self.c.post('/v1/appfolio-renewals/runs', json={'reportId': 'rep', 'requestId': key, 'items': [{'rowId': r, 'letterId': l} for r, l in items]})
    def wait(self, rid, pred):
        for _ in range(500):
            run = self.c.get(f'/v1/appfolio-renewals/runs/{rid}').json()
            if pred(run): return run
            time.sleep(0.01)
        self.fail(f'timed out: {run}')
    def idle(self):
        for _ in range(500):
            if not self.app.state.renewal_mount['alive']: return
            time.sleep(0.01)

    def test_click_starts_one_browser_otp_two_pdfs_and_closes(self):
        self.make(Closing(dict(LIVE)))
        self.assertEqual(self.c.get('/legacy/notices').json(), {'ok': True})
        self.assertEqual(self.browser.opened, 0)  # nothing runs until a staff click
        rid = self.start([('r1', 'l1'), ('r2', 'l2'), ('r3', 'l3')]).json()['id']
        run = self.wait(rid, lambda r: r['challenge'])
        self.assertEqual(self.c.post(f'/v1/appfolio-renewals/runs/{rid}/otp', json={'challengeId': run['challenge']['id'], 'code': '582914'}).status_code, 204)
        run = self.wait(rid, lambda r: r['status'] == 'completed'); self.idle()
        self.assertEqual([i['status'] for i in run['items']], ['sent', 'sent', 'skipped'])
        self.assertEqual(self.browser.sent, [('jane@example.test', 'jane.pdf', sha(JANE)), ('ann@example.test', 'ann.pdf', sha(ANN))])
        self.assertEqual((self.browser.opened, self.browser.closed, self.browser.logins), (1, 1, 1))
        self.assertNotIn('582914', json.dumps(self.db.t))
        self.assertEqual(len(self.db.t['appfolio_renewal_submissions']), 2)

    def test_otp_timeout_closes_browser_and_sends_nothing(self):
        self.make(Closing(dict(LIVE)), otp_ttl=0.2)
        rid = self.start([('r1', 'l1')]).json()['id']
        run = self.wait(rid, lambda r: r['status'] == 'stopped'); self.idle()
        self.assertIn('not entered in time', run['message']); self.assertEqual(run['items'][0]['status'], 'not_attempted')
        self.assertEqual((self.browser.opened, self.browser.closed, self.browser.sent), (1, 1, []))

    def test_cancel_during_code_wait_closes_browser(self):
        self.make(Closing(dict(LIVE)))
        rid = self.start([('r1', 'l1')]).json()['id']
        self.wait(rid, lambda r: r['challenge'])
        self.assertEqual(self.c.post(f'/v1/appfolio-renewals/runs/{rid}/cancel').status_code, 204)
        run = self.wait(rid, lambda r: r['status'] == 'stopped'); self.idle()
        self.assertIn('Cancelled by staff', run['message'])
        self.assertEqual((self.browser.closed, self.browser.sent), (1, []))

    def test_double_click_repeat_and_never_resend_via_supabase_ledger(self):
        self.make(Closing(dict(LIVE), challenge=False))
        a = self.start([('r1', 'l1')]).json(); b = self.start([('r1', 'l1')]).json()
        self.assertEqual(a['id'], b['id'])
        self.wait(a['id'], lambda r: r['status'] == 'completed'); self.idle()
        again = self.start([('r1', 'l1')], 'request-key-000000002').json()
        self.wait(again['id'], lambda r: r['status'] == 'completed'); self.idle()
        self.assertEqual(again['items'][0]['status'], 'blocked'); self.assertEqual(len(self.browser.sent), 1)
        self.assertEqual(self.browser.opened, 2)

    def test_dead_process_run_is_reconciled_without_a_daemon(self):
        self.make(Closing(dict(LIVE), challenge=False))
        ledger = self.app.state.renewal_mount['ledger']
        snap = {'reportId': 'rep', 'subject': 'Lease Renewal Notice', 'body': '', 'items': [dict(ordinal=0, rowId='r1', letterId='l1', tenantName='Doe, Jane', addressLine='', cityLine='', fileName='jane.pdf', source='auto', street='10 elm st', unit='gr', sha256=sha(JANE), storagePath='x')]}
        rid = ledger.create('staff', 'request-key-dead00001', snap, 'f' * 64)
        self.db.t['appfolio_renewal_runs'][0]['status'] = 'running'; self.db.t['appfolio_renewal_items'][0]['status'] = 'sending'
        run = self.c.get('/v1/appfolio-renewals/runs').json()['runs'][0]
        self.assertEqual(run['status'], 'stopped'); self.assertEqual(run['items'][0]['status'], 'uncertain')

    def test_changed_letter_in_storage_stops_before_any_send(self):
        self.make(Closing(dict(LIVE), challenge=False))
        rid = self.start([('r1', 'l1')]).json()['id']
        # (resolve already verified bytes; tamper only for a second run's claim)
        self.wait(rid, lambda r: r['status'] == 'completed'); self.idle()
        self.db.objects[self.source.letters[1]['storage_path']] = b'%PDF-tampered'
        self.source.blobs[self.source.letters[1]['storage_path']] = ANN  # dashboard read still sees the reviewed bytes
        rid2 = self.start([('r2', 'l2')], 'request-key-000000003').json()['id']
        run = self.wait(rid2, lambda r: r['status'] == 'stopped'); self.idle()
        self.assertIn('changed', run['message']); self.assertEqual(len(self.browser.sent), 1)

    def test_disabled_mount_refuses_and_reports_disabled(self):
        app = FastAPI(); mount_renewals(app, config={}, staff=lambda: ('staff', 'Bearer t'), enabled=False)
        c = TestClient(app)
        self.assertEqual(c.get('/v1/appfolio-renewals/runs').json(), {'enabled': False, 'runs': []})
        r = c.post('/v1/appfolio-renewals/runs', json={'reportId': 'rep', 'requestId': 'request-key-000000001', 'items': [{'rowId': 'r1', 'letterId': 'l1'}]})
        self.assertEqual(r.status_code, 409)

if __name__ == '__main__': unittest.main()

