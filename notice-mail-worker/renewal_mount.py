"""Self-contained, additive mount of Appfolio Emails renewal endpoints into an existing FastAPI app
(e.g. first-western-notice-mail). Strictly on demand: a staff click starts one thread that launches
Playwright once, processes the frozen run and always closes the browser. No loop, cron or keepalive.

    from renewal_mount import mount_renewals
    mount_renewals(app, config=PRIVATE_CONFIG)       # adds /v1/appfolio-renewals/* only
"""
import os
import threading
import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
import renewal
from renewal import RenewalOtp, RenewalProcessor, SupabaseSource, resolve_snapshot
from renewal_credentials import saved_login
from fastapi import Request
from renewal_browser import RenewalBrowser, renewal_configured

PREFIX = '/v1/appfolio-renewals'


class _P(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

class Pair(_P):
    rowId: str = Field(min_length=1, max_length=64)
    letterId: str = Field(min_length=1, max_length=64)

class Start(_P):
    reportId: str = Field(min_length=1, max_length=64)
    requestId: str = Field(min_length=16, max_length=64)
    items: list[Pair] = Field(min_length=1, max_length=100)

class Code(_P):
    challengeId: str = Field(max_length=64)
    code: str = Field(min_length=4, max_length=8)


async def supabase_staff(request: Request, authorization: str = Header(default='')):
    """Verifies the dashboard session and membership in appfolio_email_staff (read with the caller's own RLS)."""
    url, key = os.environ.get('SUPABASE_URL', '').rstrip('/'), os.environ.get('SUPABASE_PUBLISHABLE_KEY', '')
    if not authorization.startswith('Bearer ') or not url or not key:
        raise HTTPException(401, 'Sign in required.')
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as c:
            u = await c.get(url + '/auth/v1/user', headers={'Authorization': authorization, 'apikey': key})
            uid = u.json()['id'] if u.status_code == 200 else None
            staff = False
            if uid:
                membership = await c.get(url + '/rest/v1/appfolio_email_staff', params={'select': 'user_id', 'user_id': 'eq.' + uid}, headers={'Authorization': authorization, 'apikey': key})
                membership.raise_for_status()
                staff = membership.json() == [{'user_id': uid}]
                if staff:
                    pages = ['/appfolio-emails', '/settings'] if request.url.path.endswith('/credentials') else ['/appfolio-emails']
                    permit = await c.post(url + '/rest/v1/rpc/dashboard_has_any_page', json={'p_pages': pages}, headers={'Authorization': authorization, 'apikey': key})
                    staff = permit.status_code == 200 and permit.json() is True
    except Exception:
        raise HTTPException(401, 'Session could not be verified.') from None
    if not uid:
        raise HTTPException(401, 'Session could not be verified.')
    if not staff:
        raise HTTPException(403, 'Appfolio Emails staff access required.')
    return uid, authorization


def mount_renewals(app, *, config, staff=supabase_staff, ledger=None, source=None, browser_factory=None, enabled=None, otp_ttl=300):
    if enabled is None:
        enabled = config.get('renewalSendEnabled') is True and renewal_configured(config) and bool(os.environ.get('SUPABASE_SERVICE_ROLE_KEY'))
    if ledger is None and enabled:
        from renewal_supabase import SupabaseRenewalStore
        ledger = SupabaseRenewalStore.from_env()
    source = source or SupabaseSource(os.environ.get('SUPABASE_URL'), os.environ.get('SUPABASE_PUBLISHABLE_KEY'))

    otp = RenewalOtp(ledger, ttl=otp_ttl) if ledger else None
    lock, alive, cancels = threading.Lock(), {}, {}

    def execute(rid, owner, login):
        factory = browser_factory or (lambda: RenewalBrowser(config, login))
        ev = cancels[rid]
        try:
            # The with-block inside once() opens Playwright once and closes it on success, failure, OTP timeout or cancel.
            RenewalProcessor(ledger, otp, factory, stopping=ev.is_set).once(rid)
            if ev.is_set():
                ledger.set_run(rid, 'stopped', 'Cancelled by staff. Tenants not yet sent were not attempted.')
        except Exception as e:
            msg = str(e) if isinstance(e, renewal.Rejected) else 'The run failed before finishing.'
            try:
                ledger.finish(rid, 'stopped', msg + ' Unsent tenants were not attempted.')
            except Exception:
                pass
        finally:
            with lock:
                alive.pop(rid, None); cancels.pop(rid, None)

    def launch(rid, owner, login=None):
        with lock:
            if rid in alive or alive:  # one browser at a time
                return
            cancels[rid] = threading.Event()
            alive[rid] = t = threading.Thread(target=execute, args=(rid, owner, login), daemon=True, name='appfolio-renewal-run')
        t.start()

    def ready():
        if not enabled or not ledger:
            raise renewal.Rejected('Renewal sending is not enabled on the server; nothing was queued.')
        with lock:
            live = set(alive)
        ledger.reconcile(live)

    router = APIRouter(prefix=PREFIX)

    @router.get('/credentials')
    def credential_status(response: Response, who=Depends(staff)):
        response.headers['Cache-Control'] = 'no-store'
        login = saved_login(who)
        return {'configured': bool(login), 'username': login[0] if login else None}

    @router.put('/credentials')
    async def save_login(request: Request, response: Response, who=Depends(staff)):
        from starlette.concurrency import run_in_threadpool
        try:
            data = await request.json()
            name, secret = data['username'].strip(), data['password']
            if not name or len(name)>320 or not isinstance(secret,str) or not 1<=len(secret)<=4096: raise ValueError()
        except (TypeError, KeyError, ValueError, AttributeError):
            raise HTTPException(400,'Enter your AppFolio username and password.') from None
        await run_in_threadpool(saved_login,who,'PUT',name,secret)
        response.headers['Cache-Control'] = 'no-store'
        return {'configured': True,'username': name}

    @router.delete('/credentials')
    def remove_login(who=Depends(staff)):
        saved_login(who,'DELETE')
        return Response(status_code=204)

    @router.post('/runs')
    def start(r: Start, who=Depends(staff)):
        owner, bearer = who
        ready()
        login = None if browser_factory else saved_login(who)
        if not browser_factory and not login:
            raise HTTPException(409, "Save your AppFolio login in Settings → AppFolio first.")
        snapshot, digest, blobs = resolve_snapshot(source, bearer, r.reportId, [p.model_dump() for p in r.items])
        rid = ledger.create(owner, r.requestId, snapshot, digest, blobs)
        run = ledger.run(rid, owner)
        if run['status'] == 'queued':
            launch(rid, owner, login)
        return ledger.run(rid, owner)

    @router.get('/runs')
    def runs(reportId: str | None = None, who=Depends(staff)):
        if not enabled or not ledger:
            return {'enabled': False, 'runs': []}
        with lock:
            live = set(alive)
        ledger.reconcile(live)
        return {'enabled': True, 'runs': ledger.runs(who[0], reportId)}

    @router.get('/runs/{rid}')
    def run(rid: str, who=Depends(staff)):
        ready()
        return ledger.run(rid, who[0])

    @router.post('/runs/{rid}/otp')
    def code(rid: str, r: Code, who=Depends(staff)):
        ready()
        otp.submit(who[0], rid, r.challengeId, r.code)
        return Response(status_code=204)

    @router.post('/runs/{rid}/cancel')
    def cancel(rid: str, who=Depends(staff)):
        ready()
        ledger.run(rid, who[0])  # ownership check
        with lock:
            ev = cancels.get(rid)
        if ev:
            ev.set()
            otp.abort()
        return Response(status_code=204)

    app.include_router(router)

    # Handler is keyed to renewal.Rejected only, which old routes never raise, so their behaviour is unchanged.
    async def rejected(_, e):
        return JSONResponse(status_code=409, content={'error': str(e)}, headers={'Cache-Control': 'no-store'})
    app.add_exception_handler(renewal.Rejected, rejected)

    app.state.renewal_mount = {'ledger': ledger, 'alive': alive, 'launch': launch}
    return router

