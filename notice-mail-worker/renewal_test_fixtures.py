"""Deterministic renewal-run tests: fake dashboard source + fake AppFolio browser. No network, no real mail."""
import hashlib, os, tempfile, threading, time, unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
import renewal
from renewal import Skip, SessionExpired, BODY, SUBJECT

def pdf_bytes(tag): return b'%PDF-1.4\n% ' + tag.encode() + b'\n%%EOF'
def sha(b): return hashlib.sha256(b).hexdigest()
JANE, ANN, BOB = pdf_bytes('jane'), pdf_bytes('ann'), pdf_bytes('bob')

class Source:
    def __init__(self):
        self.rows = [
            {'id': 'r1', 'file_id': 'rep', 'tenant_name': 'Doe, Jane', 'address_line': '10 Elm St - Unit #Garden Rear', 'city_line': 'Town, IL 60000', 'unit': 'Garden Rear', 'issues': []},
            {'id': 'r2', 'file_id': 'rep', 'tenant_name': 'Poe, Ann', 'address_line': '5 Oak Ave - Unit #1B', 'city_line': 'Town, IL 60000', 'unit': '1B', 'issues': []},
            {'id': 'r3', 'file_id': 'rep', 'tenant_name': 'Roe, Bob', 'address_line': '7 Pine Rd - Unit #3', 'city_line': 'Town, IL 60000', 'unit': '3', 'issues': []},
        ]
        L = lambda i, n, b, name, street, unit: {'id': i, 'kind': 'letter', 'file_name': n, 'sha256': sha(b), 'size_bytes': len(b), 'storage_path': f'letters/{sha(b)}.pdf', 'status': 'processed', 'extraction': {'name': name, 'street': street, 'unit': unit, 'problems': []}}
        self.letters = [L('l1', 'jane.pdf', JANE, 'Jane Doe', '10 Elm Street', 'GR'), L('l2', 'ann.pdf', ANN, 'ANN POE', '5 Oak Avenue', '1-B'), L('l3', 'bob.pdf', BOB, 'Bob Roe', '7 Pine Road', '3')]
        self.blobs = {f'letters/{sha(b)}.pdf': b for b in (JANE, ANN, BOB)}
        self.mappings = []
        self.bearers = []
    def fetch(self, bearer, report_id):
        self.bearers.append(bearer)
        return {'report': {'id': 'rep', 'kind': 'report', 'status': 'processed'} if report_id == 'rep' else None, 'rows': self.rows, 'letters': self.letters, 'mappings': self.mappings}
    def download(self, bearer, path): return self.blobs[path]

class Browser:
    """Fake AppFolio: directory of live tenants keyed by name; records every send click."""
    def __init__(self, directory, challenge=True):
        self.directory, self.challenge, self.sent, self.logins, self.alive = directory, challenge, [], 0, True
        self.expire_before = set(); self.unconfirmed = set(); self.unrecorded = set()
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def login(self, otp):
        self.logins += 1
        if self.challenge: self.code = otp()
        self.alive = True
    def session_alive(self): return self.alive
    def reset(self): pass
    def prepare(self, it, subject, body, filename, data):
        if it['tenantName'] in self.expire_before:
            self.expire_before.discard(it['tenantName']); self.alive = False; raise SessionExpired()
        hits = self.directory.get(it['tenantName'], [])
        if not hits: raise Skip('No AppFolio Tenant result matched this name, street and unit.')
        if len(hits) > 1: raise Skip('More than one AppFolio Tenant result matched; skipped to avoid the wrong tenant.')
        assert subject == SUBJECT and body == BODY
        self.pending = (hits[0], filename, sha(data)); return hits[0]
    def send(self):
        self.sent.append(self.pending)
        return self.pending[0] not in self.unconfirmed
    def verify_record(self, it, email): return email not in self.unrecorded

LIVE = {'Doe, Jane': ['jane@example.test'], 'Poe, Ann': ['ann@example.test'], 'Roe, Bob': []}

