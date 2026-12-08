"""Appfolio Emails renewal runs: Compose selection -> server-verified snapshot -> sequential AppFolio sends.

Reads the dashboard's private Supabase tables/storage ONLY with the calling staff member's own bearer
(RLS applies), never a service key, and never writes to the dashboard database. The frozen snapshot
(including the exact reviewed PDF bytes) lives in this worker's private SQLite disk."""
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote
import renewal_match as nm

SUBJECT = 'Lease Renewal Notice'
BODY = ('Dear Tenant(s),\n\n'
        'Please view the attached notice in regards to your apartment.\n\n'
        'We are pleased to offer you a lease renewal with First Western Properties, Inc. Please review the terms and let us know '
        'your decision by sending the signed form to alim@1stwesternproperties.com by the date mentioned in the letter. '
        'TIMELY SUBMISSION IS REQUIRED.\n\n'
        'Thank you,\nFirst Western Properties, Inc.')
MAX_ITEMS, MAX_PDF = 100, 10 * 1024 * 1024
ACTIVE = ('queued', 'running', 'awaiting_otp')
SUBMITTED = ('sending', 'sent', 'accepted_unverified', 'uncertain')


class Rejected(Exception):
    """Request refused; nothing was queued or sent."""


class Skip(Exception):
    """Safe per-recipient failure BEFORE the send click; the run continues."""


class SessionExpired(Exception):
    """AppFolio signed out before the send click; re-login once and retry this recipient."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def fingerprint(item):
    """Same tenant identity + same letter bytes = same message, across runs and reports."""
    key = '|'.join([' '.join(nm.name(item['tenantName'])), item['street'], item['unit'], item['sha256']])
    return hashlib.sha256(key.encode()).hexdigest()


# ---------------------------------------------------------------- source (dashboard Supabase, caller's RLS)
class SupabaseSource:
    def __init__(self, url, key):
        self.url, self.key = (url or '').rstrip('/'), key or ''

    def _get(self, client, bearer, path):
        r = client.get(self.url + path, headers={'Authorization': bearer, 'apikey': self.key})
        if r.status_code != 200:
            raise Rejected('Saved Appfolio Emails files could not be read with your sign-in.')
        return r

    def fetch(self, bearer, report_id):
        import httpx
        q = quote(report_id)
        with httpx.Client(timeout=30, follow_redirects=False) as c:
            report = self._get(c, bearer, f'/rest/v1/appfolio_email_files?select=id,kind,status&id=eq.{q}').json()
            rows = self._get(c, bearer, f'/rest/v1/appfolio_email_report_rows?select=id,file_id,tenant_name,address_line,city_line,unit,issues&file_id=eq.{q}').json()
            letters = self._get(c, bearer, '/rest/v1/appfolio_email_files?select=id,kind,file_name,sha256,size_bytes,storage_path,status,extraction&kind=eq.letter').json()
            mappings = self._get(c, bearer, f'/rest/v1/appfolio_email_mappings?select=letter_file_id,report_row_id&report_file_id=eq.{q}').json()
        return {'report': report[0] if len(report) == 1 else None, 'rows': rows, 'letters': letters, 'mappings': mappings}

    def download(self, bearer, storage_path):
        import httpx
        with httpx.Client(timeout=60, follow_redirects=False) as c:
            r = c.get(f'{self.url}/storage/v1/object/authenticated/appfolio-emails/{quote(storage_path)}', headers={'Authorization': bearer, 'apikey': self.key})
        if r.status_code != 200:
            raise Rejected('A reviewed letter could not be downloaded from private storage.')
        return r.content


def resolve_snapshot(source, bearer, report_id, pairs):
    """Re-derives every pairing on the server with the dashboard's rules; never trusts the client's pairing."""
    if not pairs or len(pairs) > MAX_ITEMS:
        raise Rejected(f'Select between 1 and {MAX_ITEMS} recipients.')
    if len({p['rowId'] for p in pairs}) != len(pairs) or len({p['letterId'] for p in pairs}) != len(pairs):
        raise Rejected('Each recipient and each letter may appear only once.')
    data = source.fetch(bearer, report_id)
    if not data['report'] or data['report']['kind'] != 'report' or data['report']['status'] != 'processed':
        raise Rejected('The selected tenant report was not found.')
    rows = {r['id']: r for r in data['rows'] if r['file_id'] == report_id}
    complete = {i: r for i, r in rows.items() if not r.get('issues')}
    letters = {l['id']: l for l in data['letters'] if l['kind'] == 'letter'}
    # Automatic matches: name+street+unit agree with exactly one complete row.
    auto = {}
    for lid, l in letters.items():
        hits = [rid for rid, r in complete.items() if nm.letter_agrees(l.get('extraction'), r)] if l['status'] == 'processed' else []
        if len(hits) == 1:
            auto[lid] = hits[0]
    claims = {}
    for rid in auto.values():
        claims[rid] = claims.get(rid, 0) + 1
    auto = {lid: rid for lid, rid in auto.items() if claims[rid] == 1}
    # Staff overrides; stale ones (row gone/incomplete) are ignored, as in the dashboard.
    live = {}
    for m in data['mappings']:
        rid = m.get('report_row_id')
        if m['letter_file_id'] in letters and (rid is None or rid in complete):
            live[m['letter_file_id']] = rid
    by_row = {}
    for lid in letters:
        rid = live[lid] if lid in live else auto.get(lid)
        if rid:
            by_row.setdefault(rid, []).append(lid)
    items, blobs = [], {}
    for n, p in enumerate(pairs):
        row, letter = complete.get(p['rowId']), letters.get(p['letterId'])
        if not row or not letter or by_row.get(p['rowId']) != [p['letterId']]:
            raise Rejected('A selected recipient no longer has exactly this one reviewed letter. Refresh Compose and review again.')
        data_bytes = source.download(bearer, letter['storage_path'])
        sha = hashlib.sha256(data_bytes).hexdigest()
        if sha != letter['sha256'] or not data_bytes.startswith(b'%PDF-') or len(data_bytes) > MAX_PDF:
            raise Rejected(f'{letter["file_name"]} changed or is not a valid PDF; nothing was queued.')
        street_raw, unit_raw = nm.split_street_unit(row['address_line'])
        street, unit = nm.row_address(row)
        blobs[sha] = data_bytes
        items.append({'ordinal': n, 'rowId': row['id'], 'letterId': letter['id'], 'tenantName': row['tenant_name'],
                      'addressLine': row['address_line'], 'cityLine': row['city_line'], 'streetText': street_raw,
                      'unitText': row.get('unit') or unit_raw or '', 'street': street, 'unit': unit,
                      'fileName': letter['file_name'], 'sha256': sha, 'storagePath': letter['storage_path'], 'source': 'manual' if letter['id'] in live else 'auto'})
    snapshot = {'reportId': report_id, 'subject': SUBJECT, 'body': BODY, 'items': items}
    return snapshot, hashlib.sha256(canonical(snapshot).encode()).hexdigest(), blobs


# ---------------------------------------------------------------- private durable state
class RenewalStore:
    def __init__(self, root):
        self.db = Path(root) / 'appfolio-renewals.sqlite'
        with self.tx() as c:
            c.executescript('''
              CREATE TABLE IF NOT EXISTS renewal_runs(id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
                report_id TEXT NOT NULL, snapshot_hash TEXT NOT NULL, snapshot TEXT NOT NULL, status TEXT NOT NULL,
                message TEXT, created REAL NOT NULL, updated REAL NOT NULL, challenge TEXT, expires REAL, UNIQUE(owner, request_id));
              CREATE TABLE IF NOT EXISTS renewal_items(run TEXT NOT NULL, ordinal INTEGER NOT NULL, status TEXT NOT NULL,
                detail TEXT, email TEXT, updated REAL NOT NULL, PRIMARY KEY(run, ordinal));
              CREATE TABLE IF NOT EXISTS renewal_letters(sha TEXT PRIMARY KEY, bytes BLOB NOT NULL);
              CREATE TABLE IF NOT EXISTS renewal_submissions(fingerprint TEXT PRIMARY KEY, run TEXT NOT NULL, ordinal INTEGER NOT NULL);
            ''')

    @contextmanager
    def tx(self):
        c = sqlite3.connect(self.db, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def create(self, owner, request_id, snapshot, snapshot_hash, blobs):
        now = time.time()
        with self.tx() as c:
            same = c.execute('SELECT id FROM renewal_runs WHERE owner=? AND request_id=?', (owner, request_id)).fetchone()
            if same:
                return same['id']  # double click / network retry: the same run, never a second one
            active = c.execute(f'SELECT id, snapshot_hash FROM renewal_runs WHERE status IN {ACTIVE}').fetchone()
            if active:
                if active['snapshot_hash'] == snapshot_hash:
                    return active['id']
                raise Rejected('Another renewal run is still in progress. Wait for it to finish.')
            rid = str(uuid.uuid4())
            c.execute('INSERT INTO renewal_runs(id,owner,request_id,report_id,snapshot_hash,snapshot,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?)',
                      (rid, owner, request_id, snapshot['reportId'], snapshot_hash, canonical(snapshot), 'queued', now, now))
            for sha, data in blobs.items():
                c.execute('INSERT OR IGNORE INTO renewal_letters(sha,bytes) VALUES(?,?)', (sha, data))
            for it in snapshot['items']:
                prior = c.execute('SELECT 1 FROM renewal_submissions WHERE fingerprint=?', (fingerprint(it),)).fetchone()
                status, detail = ('blocked', 'This letter was already submitted to this tenant in an earlier run; it is never resent automatically.') if prior else ('pending', None)
                c.execute('INSERT INTO renewal_items(run,ordinal,status,detail,updated) VALUES(?,?,?,?,?)', (rid, it['ordinal'], status, detail, now))
            return rid

    def run(self, rid, owner=None):
        with self.tx() as c:
            r = c.execute('SELECT * FROM renewal_runs WHERE id=?', (rid,)).fetchone()
            if not r or (owner is not None and r['owner'] != owner):
                raise Rejected('Renewal run not found.')
            items = {i['ordinal']: i for i in c.execute('SELECT * FROM renewal_items WHERE run=?', (rid,))}
        snap = json.loads(r['snapshot'])
        out = []
        for it in snap['items']:
            st = items[it['ordinal']]
            out.append({k: it[k] for k in ('ordinal', 'rowId', 'letterId', 'tenantName', 'addressLine', 'cityLine', 'fileName', 'source')}
                       | {'status': st['status'], 'detail': st['detail'], 'email': st['email']})
        challenge = {'id': r['challenge'], 'expiresAt': r['expires']} if r['status'] == 'awaiting_otp' and r['challenge'] else None
        return {'id': r['id'], 'reportId': r['report_id'], 'status': r['status'], 'message': r['message'], 'createdAt': r['created'],
                'updatedAt': r['updated'], 'snapshotHash': r['snapshot_hash'], 'subject': snap['subject'], 'challenge': challenge, 'items': out}

    def runs(self, owner, report_id=None):
        with self.tx() as c:
            q, args = 'SELECT id FROM renewal_runs WHERE owner=?', [owner]
            if report_id:
                q, args = q + ' AND report_id=?', args + [report_id]
            ids = [r['id'] for r in c.execute(q + ' ORDER BY created DESC LIMIT 20', args)]
        return [self.run(i) for i in ids]

    def set_run(self, rid, status, message=None, **extra):
        with self.tx() as c:
            c.execute('UPDATE renewal_runs SET status=?, message=COALESCE(?, message), updated=?, challenge=?, expires=? WHERE id=?',
                      (status, message, time.time(), extra.get('challenge'), extra.get('expires'), rid))

    def item(self, rid, ordinal, status, detail=None, email=None):
        with self.tx() as c:
            c.execute('UPDATE renewal_items SET status=?, detail=?, email=COALESCE(?, email), updated=? WHERE run=? AND ordinal=?',
                      (status, detail, email, time.time(), rid, ordinal))
            c.execute('UPDATE renewal_runs SET updated=? WHERE id=?', (time.time(), rid))

    def begin_send(self, rid, it, email):
        """Durable boundary written BEFORE the irreversible click. False = already submitted elsewhere."""
        with self.tx() as c:
            try:
                c.execute('INSERT INTO renewal_submissions(fingerprint,run,ordinal) VALUES(?,?,?)', (fingerprint(it), rid, it['ordinal']))
            except sqlite3.IntegrityError:
                return False
            c.execute("UPDATE renewal_items SET status='sending', detail=NULL, email=?, updated=? WHERE run=? AND ordinal=?", (email, time.time(), rid, it['ordinal']))
            return True

    def claim(self, rid=None):
        with self.tx() as c:
            r = (c.execute("SELECT id FROM renewal_runs WHERE status='queued' AND id=?", (rid,)) if rid else
                 c.execute("SELECT id FROM renewal_runs WHERE status='queued' ORDER BY created LIMIT 1")).fetchone()
            if not r:
                return None
            c.execute("UPDATE renewal_runs SET status='running', updated=? WHERE id=?", (time.time(), r['id']))
            row = c.execute('SELECT * FROM renewal_runs WHERE id=?', (r['id'],)).fetchone()
            pending = {i['ordinal'] for i in c.execute("SELECT ordinal FROM renewal_items WHERE run=? AND status IN ('pending','working')", (r['id'],))}
            snap = json.loads(row['snapshot'])
            blobs = {it['sha256']: c.execute('SELECT bytes FROM renewal_letters WHERE sha=?', (it['sha256'],)).fetchone()['bytes']
                     for it in snap['items'] if it['ordinal'] in pending}
        return {'id': row['id'], 'owner': row['owner']}, snap, pending, blobs

    def finish(self, rid, status, message=None):
        with self.tx() as c:
            c.execute("UPDATE renewal_items SET status='not_attempted', detail=?, updated=? WHERE run=? AND status IN ('pending','working')",
                      ('Not attempted because the run stopped. Nothing was sent to this tenant.', time.time(), rid))
            c.execute('UPDATE renewal_runs SET status=?, message=COALESCE(?, message), challenge=NULL, expires=NULL, updated=? WHERE id=?', (status, message, time.time(), rid))

    def recover(self):
        """Worker restart: an in-flight click is uncertain forever; unsent work resumes in the same run."""
        with self.tx() as c:
            c.execute("UPDATE renewal_items SET status='uncertain', detail=? WHERE status='sending'",
                      ('The worker restarted during sending; outcome unknown. Check AppFolio before any resend; it is never resent automatically.',))
            c.execute("UPDATE renewal_items SET status='pending', detail=NULL WHERE status='working'")
            c.execute("UPDATE renewal_runs SET status='queued', challenge=NULL, expires=NULL, message=? WHERE status IN ('running','awaiting_otp')",
                      ('Resumed after a worker restart; AppFolio sign-in is repeated.',))


class RenewalOtp:
    """One live challenge, memory only; codes are never written to SQLite or logs."""
    def __init__(self, store, ttl=300):
        self.store, self.cond, self.waiting, self.code, self.cancelled, self.ttl = store, threading.Condition(), None, None, False, ttl

    def cancel(self):
        with self.cond:
            self.cancelled, self.code = True, ''
            self.cond.notify_all()

    def abort(self):
        """Ends the current wait only (staff cancelled the run); later runs can still ask for codes."""
        with self.cond:
            if self.waiting:
                self.code = ''
                self.cond.notify_all()

    def wait(self, run, ttl=None):
        ttl = ttl or self.ttl
        challenge, expires = str(uuid.uuid4()), time.time() + ttl
        with self.cond:
            if self.cancelled:
                raise Rejected('Worker is stopping.')
            self.waiting, self.code = (run['id'], run['owner'], challenge, expires), None
            self.store.set_run(run['id'], 'awaiting_otp', challenge=challenge, expires=expires)
            self.cond.wait_for(lambda: self.code is not None, timeout=ttl)
            code, self.code, self.waiting = self.code, None, None
        self.store.set_run(run['id'], 'running')
        if not code or time.time() > expires:
            raise Rejected('The AppFolio verification code was not entered in time.')
        return code

    def submit(self, owner, rid, challenge, code):
        with self.cond:
            if not self.waiting or self.waiting[:3] != (rid, owner, challenge) or time.time() > self.waiting[3] or self.code is not None:
                raise Rejected('This verification request expired or was already used.')
            if not re.fullmatch(r'\d{4,8}', code):
                raise Rejected('Enter the numeric verification code AppFolio sent.')
            self.code = code
            self.cond.notify_all()


# ---------------------------------------------------------------- sequential processor
class RenewalProcessor:
    def __init__(self, store, otp, browser_factory, authorized=None, stopping=None):
        self.store, self.otp, self.factory = store, otp, browser_factory
        self.authorized = authorized or (lambda owner: True)
        self.stopping = stopping or (lambda: False)

    def once(self, rid=None):
        claimed = self.store.claim(rid) if rid else self.store.claim()
        if not claimed:
            return False
        run, snap, pending, blobs = claimed
        rid = run['id']
        halt = lambda: self.stopping() or not self.authorized(run['owner'])
        try:
            if halt():
                raise Rejected('Staff authorization was removed.')
            with self.factory() as b:
                sign_in = lambda: b.login(lambda: self.otp.wait(run))
                sign_in()  # once per run; the same browser session serves every recipient
                for it in snap['items']:
                    if it['ordinal'] not in pending:
                        continue
                    if halt():
                        self.store.finish(rid, 'stopped', 'Stopped: worker shutting down or staff access removed.')
                        return True
                    email = self._prepare(b, rid, it, blobs[it['sha256']], sign_in)
                    if email is None:
                        continue
                    if halt():
                        self.store.item(rid, it['ordinal'], 'not_attempted', 'Stopped before sending; nothing was sent.')
                        self.store.finish(rid, 'stopped', 'Stopped: worker shutting down or staff access removed.')
                        return True
                    if not self.store.begin_send(rid, it, email):
                        self.store.item(rid, it['ordinal'], 'blocked', 'Already submitted in another run; never resent automatically.')
                        continue
                    try:
                        accepted = b.send()  # exactly one click; never retried
                    except Exception:
                        accepted = False
                    if not accepted:
                        self.store.item(rid, it['ordinal'], 'uncertain', 'Send was clicked but AppFolio did not confirm it. Check the tenant in AppFolio; this is never resent automatically.')
                        self.store.finish(rid, 'stopped', 'Stopped after an unconfirmed send so nothing else goes out until staff check AppFolio.')
                        return True
                    try:
                        verified = b.verify_record(it, email)
                    except Exception:
                        verified = False
                    if verified:
                        self.store.item(rid, it['ordinal'], 'sent', 'Sent; the email appears on the tenant record.')
                    else:
                        self.store.item(rid, it['ordinal'], 'accepted_unverified', 'AppFolio accepted the email, but it could not be found on the tenant record. Check before any resend.')
            self.store.finish(rid, 'completed')
        except Exception as e:
            msg = str(e) if isinstance(e, Rejected) else 'AppFolio sign-in or the browser failed.'
            self.store.finish(rid, 'stopped', msg + ' Unsent recipients were not attempted.')
        return True

    def _prepare(self, b, rid, it, data, sign_in):
        for attempt in (1, 2):
            self.store.item(rid, it['ordinal'], 'working')
            try:
                if not b.session_alive():
                    raise SessionExpired()
                return b.prepare(it, SUBJECT, BODY, it['fileName'], data)
            except SessionExpired:
                if attempt == 2:
                    self.store.item(rid, it['ordinal'], 'skipped', 'AppFolio signed out twice while preparing this email; nothing was sent.')
                    return None
                sign_in()  # may ask for a new code; failure stops the run (outer handler)
            except Skip as e:
                self.store.item(rid, it['ordinal'], 'skipped', f'{e} Nothing was sent.')
                return None
            except Exception:
                self.store.item(rid, it['ordinal'], 'skipped', 'Unexpected AppFolio page state before sending; nothing was sent.')
                try:
                    b.reset()
                except Exception:
                    pass
                return None
        return None

