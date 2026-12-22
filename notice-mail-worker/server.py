import re
import logging
import hashlib
import json
from cryptography.fernet import Fernet, InvalidToken
import asyncio
import base64
import binascii
import os
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException, Request
from playwright.async_api import async_playwright
from starlette.requests import ClientDisconnect
from starlette.middleware.cors import CORSMiddleware

from appfolio import ORIGIN, draft_recipient, prepare, prepare_sms, checked_sms_send

DESK = "https://1stwesternnotices.xyz"
DESK_ORIGINS = {DESK, "https://www.1stwesternnotices.xyz"}
SB = os.getenv("SUPABASE_URL", "https://uowhdiufxssggeihiece.supabase.co")
KEY = os.getenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_9hxTRPQ7adRCtGs5eyIvXg_igbiVZvW")
sessions = {}


async def close(ticket):
    session = sessions.pop(ticket, None)
    if session and session.get("context"):
        await session["context"].close()


async def reap():
    while True:
        await asyncio.sleep(15)
        for ticket, s in list(sessions.items()):
            if time.monotonic() > s["expires"] and not s["busy"]:
                await close(ticket)


@asynccontextmanager
async def life(app):
    async with async_playwright() as pw:
        app.state.browser = await pw.chromium.launch()
        task = asyncio.create_task(reap())
        try:
            yield
        finally:
            task.cancel()
            await app.state.browser.close()


app = FastAPI(lifespan=life, docs_url=None, redoc_url=None)
app.add_middleware(CORSMiddleware, allow_origins=sorted(DESK_ORIGINS | {"https://1stwesterndashboard.xyz", "https://www.1stwesterndashboard.xyz"}), allow_methods=["GET", "POST", "PUT", "DELETE"], allow_headers=["*"])



# Staff intake can be used independently from AppFolio automation. Fail closed
# until the exact property record and photo upload controls are verified.
async def property_photo_staff(request: Request):
    token = request.headers.get("authorization", "")
    if not token.lower().startswith("bearer "):
        raise HTTPException(401, "Sign in to the dashboard.")
    headers = {"apikey": KEY, "Authorization": token}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            user = await client.get(SB + "/auth/v1/user", headers=headers)
            if user.status_code != 200:
                raise HTTPException(401, "Sign in to the dashboard.")
            if user.json().get("is_anonymous"):
                raise HTTPException(403, "Staff access required.")
            permission = await client.post(SB + "/rest/v1/rpc/can_manage_property_photos",
                                           headers=headers, json={})
            if permission.status_code != 200 or permission.json() is not True:
                raise HTTPException(403, "Property Photos permission required.")
    except httpx.HTTPError:
        raise HTTPException(503, "Could not verify Property Photos access.") from None

PROPERTY_PHOTO_DISABLED = "AppFolio property photo upload controls have not been verified. Your photos and property assignments remain saved in the dashboard."

@app.get("/v1/property-photos/capabilities")
async def property_photo_capabilities(request: Request):
    await property_photo_staff(request)
    return {"enabled": False, "reason": PROPERTY_PHOTO_DISABLED}

@app.post("/v1/property-photos/runs")
async def property_photo_start(request: Request):
    await property_photo_staff(request)
    raise HTTPException(409, PROPERTY_PHOTO_DISABLED)


@app.get("/health")
def health():
    return {"ready": True}


async def staff(request):
    if request.headers.get("origin") not in DESK_ORIGINS:
        raise HTTPException(403)
    headers = {"apikey": KEY, "Authorization": request.headers.get("authorization", "")}
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(SB + "/auth/v1/user", headers=headers)
        if r.status_code != 200:
            raise HTTPException(401, "Sign in to Notice Desk.")
        uid = str(UUID(r.json()["id"]))
        r = await client.get(SB + "/rest/v1/notice_desk_staff", headers=headers,
                             params={"select": "user_id", "user_id": "eq." + uid})
        if r.status_code != 200 or not r.json():
            raise HTTPException(403, "Notice Desk staff access required.")
        # Access Notice sending must be permitted even if the user can open 5-Day Notice.
        permitted = await client.post(SB + "/rest/v1/rpc/dashboard_has_any_page", headers=headers,
                                      json={"p_pages": ["/access", "/access/exports"]})
        if permitted.status_code != 200 or permitted.json() is not True:
            raise HTTPException(403, "Access Notice permission required.")
    return uid


def verification_field(page):
    attributes = page.locator('input[autocomplete="one-time-code"]:visible, input[name="otp"]:visible, input[name="code"]:visible, input[name="verification_code"]:visible')
    labelled = page.get_by_role("textbox", name=re.compile(r"(verification|security|authentication|one.time|confirmation) (code|token)|^enter (the )?code$", re.I))
    return attributes.or_(labelled).first


async def login_state(page, *, after_code=False):
    dashboard = page.locator('#global-search-input:visible, input[placeholder*="Search AppFolio" i]:visible').first
    otp = verification_field(page)
    feedback = page.locator('#input-error:visible, #kc-feedback-wrapper:visible').first
    request_code = page.get_by_role("button", name="Send Verification Code", exact=True)
    outcome = dashboard.or_(feedback)
    if not after_code:
        outcome = outcome.or_(otp).or_(request_code)
    try:
        await outcome.first.wait_for(timeout=45000)
    except Exception:
        # Classify visible login outcomes without logging page text or credentials.
        for pattern, detail in (
            ("incorrect|invalid (username|password|credentials)", "AppFolio reported invalid sign-in details."),
            ("choose (a|your) verification method|select (a|your) verification method", "AppFolio is asking you to choose a verification method."),
            ("approve.{0,35}(sign.in|request)|check your (email|phone)", "AppFolio is waiting for verification on your device or email."),
            ("verify you are human|captcha", "AppFolio is asking for a human verification check."),
        ):
            if await page.get_by_text(re.compile(pattern, re.I)).first.is_visible():
                logging.warning("AppFolio sign-in outcome: %s", detail)
                raise ValueError(detail) from None
        logging.warning("AppFolio login result not recognized on host=%s", urlsplit(page.url).hostname)
        raise
    host = urlsplit(page.url).hostname
    if host == "firstw.appfolio.com" and await dashboard.is_visible():
        return "connected"
    if not after_code and host == "account.appfolio.com" and await request_code.is_visible():
        sms = page.get_by_role("radio", name=re.compile(r"^Receive code via SMS", re.I))
        await sms.check(timeout=5000)
        await request_code.click()
        await otp.wait_for(timeout=20000)
        if urlsplit(page.url).hostname != "account.appfolio.com":
            raise ValueError("Could not verify the AppFolio code-entry page.")
        logging.info("AppFolio verification code entry ready")
        return "verification"
    if not after_code and host in ("account.appfolio.com", "firstw.appfolio.com") and await otp.is_visible():
        return "verification"
    raise ValueError("AppFolio returned a sign-in prompt or error. Check the saved login and verification method.")




async def credentials(request, uid, action, data):
    key = os.getenv("NOTICE_CREDENTIAL_KEY_V1")
    if not key:
        raise HTTPException(503, "AppFolio credential storage is unavailable.")
    cipher = Fernet(key.encode())
    headers = {"apikey": KEY, "Authorization": request.headers["authorization"]}
    url = SB + "/rest/v1/notice_appfolio_credentials"
    async with httpx.AsyncClient(timeout=10) as client:
        if action == "save-credentials":
            email = str(data.get("email", "")).strip()
            password = data.get("password")
            if not email or "@" not in email or not isinstance(password, str) or not password or len(password) > 4096:
                raise HTTPException(400, "Enter your AppFolio email and password.")
            token = cipher.encrypt(json.dumps([uid, email, password]).encode()).decode()
            result = await client.post(url, headers={**headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                                       json={"user_id": uid, "ciphertext": token})
            if not result.is_success:
                raise HTTPException(503, "Could not save AppFolio settings.")
            return {"email": email}
        result = await client.get(url, headers=headers, params={"user_id": "eq." + uid, "select": "ciphertext"})
        if not result.is_success:
            raise HTTPException(503, "Could not read AppFolio settings.")
        rows = result.json()
        if not rows:
            if action == "credential-status":
                return {"email": ""}
            raise HTTPException(409, "Save your AppFolio login in Settings first.")
        try:
            owner, email, password = json.loads(cipher.decrypt(rows[0]["ciphertext"].encode()))
            if owner != uid:
                raise ValueError()
        except (InvalidToken, ValueError, TypeError):
            raise HTTPException(409, "Please save your AppFolio login again in Settings.") from None
        if action == "credential-status":
            return {"email": email}
        return {"email": email, "password": password}


@app.post("/sms/{action}")
@app.post("/{action}")
async def action(action: str, request: Request):
    uid = await staff(request)
    if int(request.headers.get("content-length", "0")) > 3000000:
        raise HTTPException(413)
    try:
        data = await request.json()
    except ClientDisconnect:
        logging.warning("Notice Desk request disconnected before body was received")
        raise HTTPException(400, "Connection closed before the request arrived.") from None
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Expected a JSON request.") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "Expected a JSON object.")
    sms = request.url.path.startswith("/sms/")
    if sms:
        allowed = {"ticket", "exportId", "messageSha256", "channel"}
        if action == "prepare":
            allowed.update(("tenant", "address", "message"))
        if action not in ("prepare", "send") or data.get("channel") != "sms" or set(data) != allowed:
            raise HTTPException(400, "Invalid text-only SMS request.")
        action = "sms-" + action
    if action in ("credential-status", "save-credentials"):
        return await credentials(request, uid, action, data)
    if action == "login" and "password" not in data:
        data = await credentials(request, uid, action, data)
    ticket = data.get("ticket", "")
    if action == "login":
        if any(s["user"] == uid for s in sessions.values()) or len(sessions) >= 3:
            raise HTTPException(409, "An email session is already open. Close it or wait five minutes.")
        ticket = secrets.token_urlsafe(32)
        sessions[ticket] = {"user": uid, "expires": time.monotonic()+300, "busy": False, "state": "new"}
    s = sessions.get(ticket)
    if not s or s["user"] != uid or s["expires"] < time.monotonic():
        raise HTTPException(409, "Email session expired. Start again.")
    if s["busy"]:
        raise HTTPException(409, "Another action is in progress.")
    stage = "processing the requested action"
    s["busy"] = True
    try:
        if action == "cancel":
            await close(ticket)
            return {}
        if action == "login":
            ctx = await app.state.browser.new_context()
            s["context"] = ctx
            page = await ctx.new_page()
            s["page"] = page
            stage = "opening the AppFolio sign-in page"
            await page.goto(ORIGIN, wait_until="domcontentloaded")
            if urlsplit(page.url).hostname != "account.appfolio.com":
                raise ValueError("AppFolio sign-in page unavailable.")
            stage = "finding the AppFolio login fields"
            await page.locator('input[name="username"]').fill(data["email"])
            await page.locator('input[name="password"]').fill(data["password"])
            stage = "submitting the AppFolio login form"
            login_form = page.locator('form').filter(has=page.locator('input[name="password"]:visible'))
            await login_form.locator('input[name="login"]:visible, button[type="submit"]:visible, input[type="submit"]:visible').first.click()
            stage = "waiting for the dashboard or verification prompt"
            s["state"] = await login_state(page)
        elif action == "verify" and s["state"] == "verification":
            page = s["page"]
            if urlsplit(page.url).hostname not in ("account.appfolio.com", "firstw.appfolio.com"):
                raise ValueError("AppFolio verification page changed.")
            await verification_field(page).fill(data["code"])
            await page.get_by_role("button", name="Log in", exact=True).click()
            stage = "checking the verification result"
            s["state"] = await login_state(page, after_code=True)
        elif action == "sms-prepare" and s["state"] == "connected":
            export_id = str(UUID(data["exportId"]))
            body = data["message"]
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            if digest != data["messageSha256"]:
                raise ValueError("The message changed. Review the text again.")
            page = s["page"]
            stage = "preparing the tenant text conversation"
            phone = await prepare_sms(page, data["tenant"], data["address"], body)
            s.update(state="sms-review", export_id=export_id, recipient=phone,
                     approved=(page.url, data["tenant"], body, digest))
            return {"ticket": ticket, "channel": "sms", "state": "review", "recipient": phone}
        elif action == "sms-send" and s["state"] == "sms-review":
            page = s["page"]
            profile, tenant, body, digest = s["approved"]
            if s["export_id"] != data["exportId"] or digest != data["messageSha256"]:
                raise ValueError("The approved text or notice changed.")
            button, composer = await checked_sms_send(page, profile, tenant, s["recipient"], body)
            if not await button.is_enabled():
                raise ValueError("AppFolio has disabled texting for this recipient.")
            async with httpx.AsyncClient(timeout=10) as client:
                claim = await client.post(SB + "/rest/v1/notice_access_sms_attempts",
                    headers={"apikey": KEY, "Authorization": request.headers["authorization"], "Prefer": "return=minimal"},
                    json={"export_id": s["export_id"], "message_sha256": digest})
            if claim.status_code == 409:
                raise ValueError("An SMS was already attempted. Check the tenant’s AppFolio Texts.")
            if claim.status_code != 201:
                raise ValueError("Could not reserve this SMS. No text was submitted.")
            s["state"] = "sms-sending"
            await button.click(timeout=10000)
            await page.wait_for_function("el => el && el.value === ''", arg=await composer.element_handle(), timeout=15000)
            await close(ticket)
            return {"channel": "sms", "state": "submitted"}
        elif action == "prepare" and s["state"] == "connected":
            s["export_id"] = str(UUID(data["exportId"]))
            pdf = base64.b64decode(data["pdf"], validate=True)
            if not pdf.startswith(b"%PDF-") or not data["filename"].lower().endswith(".pdf"):
                raise ValueError("Expected one access notice PDF.")
            stage = "preparing the tenant email and PDF attachment"
            s["recipient"] = await prepare(s["page"], data["tenant"], data["address"], data["subject"], data["body"], data["filename"], pdf)
            s["approved"] = (s["page"].url, data["subject"], data["body"], data["filename"])
            s["state"] = "review"
        elif action == "send" and s["state"] == "review":
            page = s["page"]
            if await draft_recipient(page) != s["recipient"]:
                raise ValueError("AppFolio recipient changed.")
            profile, subject, body, filename = s["approved"]
            if (page.url != profile
                    or await page.locator("#email_subject").input_value() != subject
                    or await page.locator("#email_message").input_value() != body
                    or not await page.get_by_text(filename, exact=True).first.is_visible()):
                raise ValueError("The AppFolio draft changed. Review the notice and try again.")
            copies = page.locator('#email_cc, #email_bcc, input[name$="[cc]"], input[name$="[bcc]"], textarea[name$="[cc]"], textarea[name$="[bcc]"]')
            for field in await copies.all():
                if (await field.input_value()).strip():
                    raise ValueError("AppFolio added another recipient. Review the notice and try again.")
            async with httpx.AsyncClient(timeout=10) as client:
                claim = await client.post(SB + "/rest/v1/notice_access_email_attempts",
                    headers={"apikey": KEY, "Authorization": request.headers["authorization"], "Prefer": "return=minimal"},
                    json={"export_id": s["export_id"]})
            if claim.status_code == 409:
                raise ValueError("A send was already attempted for this export. Check AppFolio email history.")
            if claim.status_code != 201:
                raise ValueError("Could not reserve this send. No email was submitted.")
            s["state"] = "sending"
            await page.locator("#send_button").click(timeout=10000)
            await page.locator("#email_message").wait_for(state="hidden", timeout=15000)
            await close(ticket)
            return {"state": "submitted"}
        else:
            raise ValueError("Start a new email session.")
        return {"ticket": ticket, "state": s["state"], "recipient": s.get("recipient")}
    except Exception as exc:
        logging.warning("AppFolio worker failure action=%s stage=%s exception=%s", action if action in ("login","verify","prepare","send","sms-prepare","sms-send") else "other", stage, type(exc).__name__)
        ambiguous = s["state"] == "sending"
        await close(ticket)
        message = "Check AppFolio email history before retrying. Submission could not be confirmed." if ambiguous else (str(exc) if type(exc) is ValueError else f"AppFolio stopped while {stage} ({type(exc).__name__}).")
        if s["state"] == "sms-sending":
            message = "Text submission uncertain. Check the tenant’s AppFolio Texts before taking further action."
        raise HTTPException(409, message) from None
    finally:
        s["busy"] = False

# Utilities renewal routes use their own Supabase staff authorization.
from renewal_mount import mount_renewals
renewal_config = {}
config_path = os.getenv("APPFOLIO_RENEWAL_CONFIG")
if config_path:
    with open(config_path, encoding="utf-8") as cfg:
        renewal_config = json.load(cfg)
mount_renewals(app, config=renewal_config)
