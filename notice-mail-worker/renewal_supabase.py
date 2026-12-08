"""Durable renewal ledger in the dashboard's Supabase project (tables from
supabase/migrations/20261207200000_appfolio_renewal_runs.sql). Server-side only: writes use the
worker's SUPABASE_SERVICE_ROLE_KEY secret, which never reaches a browser. PDF bytes are not copied:
the snapshot pins storage path + SHA-256 and every send re-downloads and re-checks the hash."""
import hashlib
import json
import os
import time
import uuid
from urllib.parse import quote
import httpx
from renewal import ACTIVE, Rejected, fingerprint

RUNS, ITEMS, SUBS = 'appfolio_renewal_runs', 'appfolio_renewal_items', 'appfolio_renewal_submissions'


class SupabaseRenewalStore:
    def __init__(self, url, service_key, transport=None):
        if not url or not service_key:
            raise Rejected('Renewal ledger is not configured on the server.')
        h = {'apikey': service_key, 'Authorization': f'Bearer {service_key}', 'Content-Type': 'application/json'}
        self.http = httpx.Client(base_url=url.rstrip('/'), headers=h, timeout=30, follow_redirects=False, transport=transport)

    @classmethod
    def from_env(cls):
        return cls(os.environ.get('SUPABASE_URL'), os.environ.get('SUPABASE_SERVICE_ROLE_KEY'))

    # ------------------------------------------------------------ tiny PostgREST helpers
    def _q(self, method, table, params=None, body=None, prefer='return=representation'):
        r = self.http.request(method, f'/rest/v1/{table}', params=params, content=None if body is None else json.dumps(body), headers={'Prefer': prefer})
        if r.status_code == 409:
            return None
        if r.status_code >= 300:
            raise Rejected('Renewal ledger request failed.')  # never echo the response (may contain data)
        return r.json() if r.content else []

    def _get(self, table, **filters):
        return self._q('GET', table, filters)

    # ------------------------------------------------------------ store interface (same as RenewalStore)
    def create(self, owner, request_id, snapshot, snapshot_hash, blobs=None):
        for _ in range(2):
            same = self._get(RUNS, select='id', owner=f'eq.{owner}', request_id=f'eq.{request_id}')
            if same:
                return same[0]['id']  # double click / network retry
            active = self._get(RUNS, select='id,snapshot_hash', status=f'in.({",".join(ACTIVE)})')
            if active:
                if active[0]['snapshot_hash'] == snapshot_hash:
                    return active[0]['id']
                raise Rejected('Another renewal run is still in progress. Wait for it to finish.')
            rid, now = str(uuid.uuid4()), time.time()
            fps = [fingerprint(it) for it in snapshot['items']]
            prior = {r['fingerprint'] for r in self._get(SUBS, select='fingerprint', fingerprint=f'in.({",".join(fps)})')}
            # Unique (owner,request_id) and the single-active-run index make concurrent clicks collide → retry the lookup.
            if self._q('POST', RUNS, body={'id': rid, 'owner': owner, 'request_id': request_id, 'report_id': snapshot['reportId'],
                                           'snapshot_hash': snapshot_hash, 'snapshot': snapshot, 'status': 'queued', 'created': now, 'updated': now}) is None:
                continue
            self._q('POST', ITEMS, body=[{'run': rid, 'ordinal': it['ordinal'], 'updated': now,
                                          'status': 'blocked' if fp in prior else 'pending',
                                          'detail': 'This letter was already submitted to this tenant in an earlier run; it is never resent automatically.' if fp in prior else None}
                                         for it, fp in zip(snapshot['items'], fps)])
            return rid
        raise Rejected('Another renewal run started at the same time. Refresh and try again.')

    def _public(self, r):
        items = {i['ordinal']: i for i in self._get(ITEMS, select='*', run=f'eq.{r["id"]}')}
        snap = r['snapshot']
        out = [{k: it[k] for k in ('ordinal', 'rowId', 'letterId', 'tenantName', 'addressLine', 'cityLine', 'fileName', 'source')}
               | {'status': items[it['ordinal']]['status'], 'detail': items[it['ordinal']].get('detail'), 'email': items[it['ordinal']].get('email')}
               for it in snap['items']]
        challenge = {'id': r['challenge'], 'expiresAt': r['expires']} if r['status'] == 'awaiting_otp' and r.get('challenge') else None
        return {'id': r['id'], 'reportId': r['report_id'], 'status': r['status'], 'message': r.get('message'), 'createdAt': r['created'],
                'updatedAt': r['updated'], 'snapshotHash': r['snapshot_hash'], 'subject': snap['subject'], 'challenge': challenge, 'items': out}

    def run(self, rid, owner=None):
        rows = self._get(RUNS, select='*', id=f'eq.{rid}')
        if not rows or (owner is not None and rows[0]['owner'] != owner):
            raise Rejected('Renewal run not found.')
        return self._public(rows[0])

    def runs(self, owner, report_id=None):
        f = {'select': '*', 'owner': f'eq.{owner}', 'order': 'created.desc', 'limit': '20'}
        if report_id:
            f['report_id'] = f'eq.{report_id}'
        return [self._public(r) for r in self._q('GET', RUNS, f)]

    def set_run(self, rid, status, message=None, **extra):
        body = {'status': status, 'updated': time.time(), 'challenge': extra.get('challenge'), 'expires': extra.get('expires')}
        if message is not None:
            body['message'] = message
        self._q('PATCH', RUNS, {'id': f'eq.{rid}'}, body)

    def item(self, rid, ordinal, status, detail=None, email=None):
        body = {'status': status, 'detail': detail, 'updated': time.time()}
        if email is not None:
            body['email'] = email
        self._q('PATCH', ITEMS, {'run': f'eq.{rid}', 'ordinal': f'eq.{ordinal}'}, body)

    def begin_send(self, rid, it, email):
        """Durable boundary BEFORE the click. The primary key makes a second submission impossible."""
        if self._q('POST', SUBS, body={'fingerprint': fingerprint(it), 'run': rid, 'ordinal': it['ordinal']}) is None:
            return False
        self.item(rid, it['ordinal'], 'sending', None, email)
        return True

    def claim(self, rid):
        rows = self._q('PATCH', RUNS, {'id': f'eq.{rid}', 'status': 'eq.queued'}, {'status': 'running', 'updated': time.time()})
        if not rows:
            return None
        r = rows[0]
        pending = {i['ordinal'] for i in self._get(ITEMS, select='ordinal', run=f'eq.{rid}', status='in.(pending,working)')}
        blobs = {}
        for it in r['snapshot']['items']:
            if it['ordinal'] in pending:
                blobs[it['sha256']] = self.letter(it)
        return {'id': r['id'], 'owner': r['owner']}, r['snapshot'], pending, blobs

    def letter(self, it):
        res = self.http.get(f'/storage/v1/object/appfolio-emails/{quote(it["storagePath"])}')
        if res.status_code != 200 or hashlib.sha256(res.content).hexdigest() != it['sha256']:
            raise Rejected('A reviewed letter changed or is missing in storage; the run was stopped before sending.')
        return res.content

    def finish(self, rid, status, message=None):
        self._q('PATCH', ITEMS, {'run': f'eq.{rid}', 'status': 'in.(pending,working)'},
                {'status': 'not_attempted', 'detail': 'Not attempted because the run stopped. Nothing was sent to this tenant.', 'updated': time.time()})
        self.set_run(rid, status, message)

    def reconcile(self, alive):
        """No daemon: runs left active by a process that died (free instance sleep/restart) are closed honestly."""
        for r in self._get(RUNS, select='id', status=f'in.({",".join(ACTIVE)})'):
            if r['id'] in alive:
                continue
            self._q('PATCH', ITEMS, {'run': f'eq.{r["id"]}', 'status': 'eq.sending'},
                    {'status': 'uncertain', 'detail': 'The server restarted during sending; outcome unknown. Check AppFolio; it is never resent automatically.', 'updated': time.time()})
            self.finish(r['id'], 'stopped', 'The server restarted, so this run stopped. Start a new run for tenants not yet sent.')

