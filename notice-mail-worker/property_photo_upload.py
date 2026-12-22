"""Admin-approved property photo worker. Only search, property and Photos controls are used."""
import asyncio, hashlib, os, re, time
from urllib.parse import urlsplit, quote, urljoin
from uuid import UUID, uuid4
import httpx
from fastapi import HTTPException, Request
from playwright.async_api import TimeoutError as PWTimeout
from renewal_credentials import saved_login

ORIGIN = "https://firstw.appfolio.com"
HOST = "firstw.appfolio.com"
LOGIN_HOST = "account.appfolio.com"
PROPERTY = re.compile(r"^/properties/\d+/?$")
ROOT = "/v1/property-photos"
RUNS = {}
MIME_EXT = {"image/jpeg":".jpg","image/png":".png","image/webp":".webp","image/heic":".heic","image/heif":".heif","image/heic-sequence":".heic","image/heif-sequence":".heif"}
TERMINAL = {"uploaded","failed","cancelled"}

class SafeStop(Exception): pass
class Uncertain(Exception): pass

def tokens(s):
    aliases={"street":"st","road":"rd","avenue":"ave","boulevard":"blvd","drive":"dr","north":"n","south":"s","east":"e","west":"w"}
    return tuple(aliases.get(x,x) for x in re.findall(r"[a-z0-9]+",s.casefold()))

def address_parts(it):
    a=it["address"].strip()
    name=a.split(" - ",1)[0].strip()
    full=it["full_address"].strip()
    street=full.split(",",1)[0].strip()
    # A normalized exact display label or full address is acceptable; never substring-match a house number.
    return name,full,{tokens(a),tokens(name),tokens(full),tokens(full.rsplit(" ",1)[0]) if re.search(r"\s\d{5}$",full) else tokens(full),tokens(street)}

def same_identity(text,it):
    _,_,expected=address_parts(it)
    return any(tokens(line.strip()) in expected for line in text.splitlines() if line.strip())

def trusted(page, login=False):
    u=urlsplit(page.url)
    if u.scheme!="https" or u.hostname not in ({HOST,LOGIN_HOST} if login else {HOST}) or u.port not in (None,443):
        raise SafeStop("AppFolio navigated away from the permitted site.")

async def unique(locator, description, visible=True):
    if visible: locator=locator.filter(visible=True)
    if await locator.count()!=1:
        raise SafeStop(f"Could not verify one {description}.")
    return locator.first

async def open_property(page,it):
    await page.goto(ORIGIN,wait_until="domcontentloaded")
    trusted(page)
    search=await unique(page.locator("#global-search-input"),"AppFolio search box")
    name,_,_=address_parts(it)
    await search.fill(name)
    menu=page.get_by_role("listbox",name="Typeahead menu",exact=True)
    try: await menu.wait_for(state="visible",timeout=15000)
    except PWTimeout: raise SafeStop("No AppFolio search results were found.") from None
    links=menu.locator('a[href*="/properties/"]')
    try: await links.first.wait_for(state="visible",timeout=15000)
    except PWTimeout: raise SafeStop("No property result was found.") from None
    # Wait until results have stabilized following the current query.
    await page.wait_for_timeout(450)
    matches=set()
    for link in await links.all():
        raw=await link.get_attribute("href") or ""
        u=urlsplit(urljoin(ORIGIN,raw))
        if u.scheme!="https" or u.hostname!=HOST or u.port not in (None,443) or not PROPERTY.fullmatch(u.path): continue
        card=link.locator('xpath=ancestor::*[@role="option"][1]')
        if same_identity(await link.inner_text(),it) or (await card.count()==1 and same_identity(await card.inner_text(),it)):
            matches.add(u.path.rstrip("/"))
    if len(matches)!=1: raise SafeStop("Property search did not identify exactly one matching property.")
    target=matches.pop()
    await page.goto(ORIGIN+target,wait_until="domcontentloaded")
    trusted(page)
    if urlsplit(page.url).path.rstrip("/")!=target: raise SafeStop("AppFolio property page changed unexpectedly.")
    # The page must independently identify the same property, not merely the search result.
    heads=page.locator("h1,h2,h3,[role=heading]")
    try: await heads.first.wait_for(state="visible",timeout=15000)
    except PWTimeout: raise SafeStop("The property page heading was not found.") from None
    if not any(same_identity(t,it) for t in await heads.all_inner_texts()):
        raise SafeStop("The property page heading did not match the approved property.")
    return target

def upload_controls(panel):
    return panel.get_by_role("button",name="Upload Photo",exact=True).or_(panel.get_by_role("link",name="Upload Photo",exact=True))

async def photo_panel(page):
    # The operational Photos section is distinct from Marketing Photos, Notes and Attached Files.
    heading=page.get_by_text("Photos",exact=True).filter(visible=True)
    try: await heading.first.wait_for(state="visible",timeout=15000)
    except PWTimeout: raise SafeStop("The property Photos section was not found.") from None
    matches=[]
    for h in await heading.all():
        parent=h
        for _ in range(7):
            parent=parent.locator("xpath=..")
            if await parent.count()!=1: break
            controls=upload_controls(parent).filter(visible=True)
            if await controls.count()==1:
                if await parent.get_by_text("Attached Files",exact=True).filter(visible=True).count() or await parent.get_by_text("Marketing Photos",exact=True).filter(visible=True).count() or await parent.get_by_text("Notes",exact=True).filter(visible=True).count(): break
                matches.append(parent); break
    if len(matches)!=1: raise SafeStop("Could not isolate exactly one property Photos upload section.")
    panel=matches[0]
    await panel.scroll_into_view_if_needed()
    return panel

async def photo_refs(panel):
    # Persistent image URLs, not spinner/icons or temporary blob previews.
    return set(await panel.locator("img").evaluate_all("""els=>els.filter(e=>e.complete && e.naturalWidth>=50 && e.naturalHeight>=50 && e.getBoundingClientRect().width>=30 && e.getBoundingClientRect().height>=30).map(e=>e.currentSrc||e.src).filter(s=>/^https?:/.test(s)).map(s=>{let u=new URL(s);return u.origin+u.pathname})"""))

def image_valid(blob,mime):
    if mime=="image/jpeg": return blob.startswith(b"\xff\xd8\xff")
    if mime=="image/png": return blob.startswith(b"\x89PNG\r\n\x1a\n")
    if mime=="image/webp": return blob.startswith(b"RIFF") and blob[8:12]==b"WEBP"
    return len(blob)>16 and blob[4:8]==b"ftyp" and any(x in blob[8:32] for x in (b"heic",b"heix",b"hevc",b"mif1",b"msf1"))

async def upload_one(page,it,blob,mark):
    target=await open_property(page,it)
    panel=await photo_panel(page)
    before=await photo_refs(panel)
    for _ in range(3):
        await page.wait_for_timeout(500)
        before=await photo_refs(panel)
    ext=MIME_EXT[it["mime_type"]]
    # Deterministic unique filename, avoiding ambiguous repeat names and path injection.
    name="fwp-"+it["id"]+ext
    payload={"name":name,"mimeType":it["mime_type"],"buffer":blob}
    field=panel.locator('input[type="file"]')
    if await field.count()>1: raise SafeStop("Multiple file inputs in the Photos section.")
    if await field.count()==1:
        target_field=field.first
        accept=(await target_field.get_attribute("accept") or "").lower()
        if accept and "image" not in accept and ext not in accept: raise SafeStop("AppFolio does not accept this image type.")
        await mark()  # commit uncertainty boundary before any bytes are handed over.
        try: await target_field.set_input_files(payload,timeout=15000)
        except Exception: raise Uncertain("AppFolio may have received this photo; check the property before retrying.") from None
    else:
        control=await unique(upload_controls(panel),"Upload Photo control")
        chooser=None
        try:
            async with page.expect_file_chooser(timeout=5000) as info:
                await control.click(timeout=5000)
            chooser=await info.value
        except PWTimeout:
            # Some versions open a dedicated upload dialog instead of a file chooser.
            dialogs=page.get_by_role("dialog").filter(visible=True)
            if await dialogs.count()!=1: raise SafeStop("Upload Photo did not open a recognizable image chooser.") from None
            dialog=dialogs.first
            if not await dialog.get_by_text(re.compile(r"^Upload Photos?$",re.I)).filter(visible=True).count():
                raise SafeStop("Upload dialog could not be verified as Photos.") from None
            field=await unique(dialog.locator('input[type="file"]'),"photo dialog file input",visible=False)
            await mark()
            try:
                await field.set_input_files(payload,timeout=15000)
                buttons=dialog.get_by_role("button",name=re.compile(r"^Upload Photos?$|^Upload$",re.I)).filter(visible=True)
                if await buttons.count()==1 and await buttons.first.is_enabled(): await buttons.first.click(timeout=5000)
            except Exception: raise Uncertain("The photo upload dialog outcome could not be confirmed.") from None
        if chooser is not None:
            await mark()
            try: await chooser.set_files(payload,timeout=15000)
            except Exception: raise Uncertain("AppFolio may have received this photo; check the property before retrying.") from None
    # Verify a durable photo after reload rather than trusting a local preview or a successful file chooser.
    try:
        new=set()
        for _ in range(30):
            await page.wait_for_timeout(1000)
            trusted(page)
            if urlsplit(page.url).path.rstrip("/")!=target: raise Uncertain("AppFolio navigated while uploading.")
            new=await photo_refs(panel)-before
            if len(new)==1: break
            if len(new)>1: raise Uncertain("More than one new photo appeared; verify manually.")
        if len(new)!=1: raise Uncertain("AppFolio did not confirm a new photo.")
        await page.reload(wait_until="domcontentloaded",timeout=30000)
        trusted(page)
        if urlsplit(page.url).path.rstrip("/")!=target: raise Uncertain("Could not reopen the verified property.")
        panel=await photo_panel(page)
        for _ in range(10):
            after=await photo_refs(panel)
            if new.issubset(after) and len(after-before)==1: return
            await page.wait_for_timeout(1000)
        raise Uncertain("Could not verify the uploaded photo after reloading the property.")
    except Uncertain: raise
    except Exception: raise Uncertain("The photo upload could not be verified after reloading.") from None

def view(s):
    items=s.get("items",[])
    return {"id":s["id"],"requestId":s["request"],"status":s["status"],"message":s.get("message"),"methods":s.get("methods",[]),"total":len(items),
            "uploaded":sum(i["status"]=="uploaded" for i in items),"failed":sum(i["status"]=="failed" for i in items),"unknown":sum(i["status"]=="unknown" for i in items),
            "items":[{"id":i["id"],"filename":i["filename"],"status":i["status"],"message":i.get("message")} for i in items]}

def mount(app, SB, KEY):
    start_lock=asyncio.Lock()
    async def rpc(token,name,data):
        async with httpx.AsyncClient(timeout=20) as c:
            r=await c.post(SB+"/rest/v1/rpc/"+name,headers={"apikey":KEY,"Authorization":token},json=data)
            if r.status_code!=200: raise SafeStop("Dashboard rejected the upload state or approval. Refresh before retrying.")
            return r.json()

    async def admin(req):
        token=req.headers.get("authorization","")
        if not token.lower().startswith("bearer "): raise HTTPException(401,"Sign in to the dashboard.")
        async with httpx.AsyncClient(timeout=10) as c:
            r=await c.get(SB+"/auth/v1/user",headers={"apikey":KEY,"Authorization":token})
            if r.status_code!=200 or r.json().get("is_anonymous"): raise HTTPException(401,"Sign in to the dashboard.")
            uid=str(UUID(r.json()["id"]))
            p=await c.post(SB+"/rest/v1/rpc/property_photo_admin",headers={"apikey":KEY,"Authorization":token},json={})
            if p.status_code!=200 or p.json() is not True: raise HTTPException(403,"Administrator access required.")
            return uid,token

    async def fetch_photo(s,it):
        # Read only the approved private object, using the current admin's authenticated session.
        async with httpx.AsyncClient(timeout=30,follow_redirects=False) as c:
            async with c.stream("GET",SB+"/storage/v1/object/authenticated/property-photos/"+quote(it["storage_path"],safe="/"),headers={"apikey":KEY,"Authorization":s["token"]}) as r:
                if r.status_code!=200: raise SafeStop("The approved photo could not be downloaded.")
                blob=bytearray()
                async for chunk in r.aiter_bytes():
                    blob.extend(chunk)
                    if len(blob)>20971520: raise SafeStop("Photo exceeds the approved size limit.")
        b=bytes(blob)
        if len(b)!=it["byte_size"] or hashlib.sha256(b).hexdigest()!=it["sha256"] or it["mime_type"] not in MIME_EXT or not image_valid(b,it["mime_type"]):
            raise SafeStop("Photo content could not be verified against the approved file.")
        return b

    async def close(s):
        if s.get("context"):
            try: await s["context"].close()
            except Exception: pass
        s.pop("context",None);s.pop("page",None);s.pop("token",None)

    async def finish(s,error=None,cancel=False):
        for i in s["items"]:
            if i["status"]=="uploading": i.update(status="unknown",message="Check AppFolio before retrying.")
            elif i["status"]=="pending": i.update(status="failed",message=error or "Not uploaded.")
        try:
            result=await rpc(s["token"],"finish_property_photo_upload",{"p_request":s["request"],"p_run":s["id"],"p_error":error})
            s["status"]="cancelled" if cancel else result
            s["message"]=error or ("All approved photos verified." if result=="uploaded" else "Some photos were not uploaded.")
        except Exception:
            s["status"]="failed";s["message"]="Could not record the final state. Check the dashboard and AppFolio before retrying."
        finally:
            await close(s)
            s["expires"]=time.monotonic()+900

    async def progress(s,i,state,msg=None):
        await rpc(s["token"],"update_property_photo_upload",{"p_request":s["request"],"p_run":s["id"],"p_photo":i["id"],"p_state":state,"p_error":msg})
        i.update(status=state,message=msg)

    async def work(s):
        s["status"]="uploading";s["message"]="Uploading approved property photos."
        try:
            for i in s["items"]:
                try:
                    b=await fetch_photo(s,i)
                    async def mark(): await progress(s,i,"uploading")
                    await upload_one(s["page"],i,b,mark)
                    await progress(s,i,"uploaded")
                except SafeStop as e:
                    if i["status"]=="uploading":
                        await progress(s,i,"unknown","Upload outcome not confirmed. Check AppFolio.")
                        break
                    await progress(s,i,"failed",str(e))
                except Exception:
                    if i["status"]=="uploading":
                        await progress(s,i,"unknown","Upload outcome not confirmed. Check AppFolio.")
                    else:
                        await progress(s,i,"failed","Could not prepare this photo in AppFolio.")
                    break
            await finish(s)
        except Exception:
            await finish(s,"Upload stopped. Review per-photo results before retrying.")

    async def expire_challenge(s,deadline):
        await asyncio.sleep(max(0,deadline-time.monotonic()))
        if s["status"] in ("choose_method","awaiting_verification") and s["expires"]==deadline and not s.get("busy"):
            await finish(s,"Verification session expired.",cancel=True)

    def challenge(s):
        s["expires"]=time.monotonic()+300
        asyncio.create_task(expire_challenge(s,s["expires"]))

    async def auth_stage(s):
        page=s["page"]
        dash=page.locator('#global-search-input:visible, input[placeholder*="Search AppFolio" i]:visible')
        otp=page.locator('input[autocomplete="one-time-code"]:visible,input[name="otp"]:visible,input[name="code"]:visible,input[name="verification_code"]:visible').or_(page.get_by_role("textbox",name=re.compile(r"(verification|security|authentication|one.time|confirmation) (code|token)|^enter (the )?code$",re.I))).filter(visible=True)
        send=page.get_by_role("button",name="Send Verification Code",exact=True).filter(visible=True)
        feedback=page.locator('#input-error:visible,#kc-feedback-wrapper:visible')
        try: await dash.or_(otp).or_(send).or_(feedback).first.wait_for(timeout=45000)
        except PWTimeout: raise SafeStop("AppFolio sign-in prompt was not recognized.") from None
        trusted(page,login=True)
        if urlsplit(page.url).hostname==HOST and await dash.count():
            s["status"]="uploading";s["task"]=asyncio.create_task(work(s));return
        if urlsplit(page.url).hostname not in (LOGIN_HOST,HOST): raise SafeStop("Unexpected verification page.")
        if await otp.count()==1:
            s["status"]="awaiting_verification";s["message"]="Enter the verification code received from AppFolio.";challenge(s);return
        if await send.count()==1:
            methods=[]
            for method,pattern in (("sms",r"SMS|text message"),("email",r"email|e-mail")):
                if await page.get_by_role("radio",name=re.compile(pattern,re.I)).filter(visible=True).count()==1: methods.append(method)
            if not methods: raise SafeStop("AppFolio verification method could not be recognized.")
            s["status"]="choose_method";s["methods"]=methods;s["message"]="Choose how AppFolio should send your verification code.";challenge(s);return
        raise SafeStop("AppFolio sign-in failed. Check your saved credentials or verification code.")

    async def login(s,pair):
        try:
            s["context"]=await app.state.browser.new_context(accept_downloads=False)
            s["page"]=page=await s["context"].new_page()
            # Deny unrelated top-level navigation; subresources may use AppFolio's CDN.
            async def guard(route):
                req=route.request
                if req.is_navigation_request() and req.frame==page.main_frame and (urlsplit(req.url).scheme!="https" or urlsplit(req.url).hostname not in (HOST,LOGIN_HOST)): await route.abort()
                else: await route.continue_()
            await page.route("**/*",guard)
            await page.goto(ORIGIN,wait_until="domcontentloaded")
            trusted(page,login=True)
            if urlsplit(page.url).hostname!=LOGIN_HOST: raise SafeStop("AppFolio sign-in page could not be verified.")
            await (await unique(page.locator('input[name="username"]'),"username field")).fill(pair[0])
            await (await unique(page.locator('input[name="password"]'),"password field")).fill(pair[1])
            form=page.locator("form").filter(has=page.locator('input[name="password"]:visible'))
            btn=await unique(form.locator('input[name="login"]:visible,button[type="submit"]:visible,input[type="submit"]:visible'),"login submit button")
            await btn.click()
            await auth_stage(s)
        except SafeStop as e: await finish(s,str(e))
        except Exception: await finish(s,"AppFolio sign-in could not be completed. Check your saved login.")

    async def get(req,rid):
        uid,token=await admin(req)
        s=RUNS.get(rid)
        if not s or s["uid"]!=uid: raise HTTPException(404,"Upload session unavailable. Check the request before retrying.")
        if s["status"] not in TERMINAL:
            s["token"]=token
            if not s.get("busy") and s["status"] in ("choose_method","awaiting_verification") and time.monotonic()>s["expires"]:
                await finish(s,"Verification session expired.",cancel=True)
        return s

    async def body(req,keys):
        try: v=await req.json()
        except Exception: raise HTTPException(400,"Invalid request.") from None
        if not isinstance(v,dict) or set(v)!=set(keys): raise HTTPException(400,"Invalid request.")
        return v

    @app.get(ROOT+"/capabilities")
    async def caps(req:Request):
        await admin(req)
        enabled=all(os.getenv(k) for k in ("NOTICE_CREDENTIAL_KEY_V1","SUPABASE_URL","SUPABASE_PUBLISHABLE_KEY"))
        return {"enabled":enabled,"approvalRuns":enabled,"reason":None if enabled else "AppFolio settings are unavailable."}

    @app.post(ROOT+"/runs")
    async def start(req:Request):
        uid,token=await admin(req);v=await body(req,["requestId"])
        try: request_id=str(UUID(v["requestId"]))
        except Exception: raise HTTPException(400,"Invalid approval request.") from None
        for rid,s in list(RUNS.items()):
            if s["status"] in TERMINAL and time.monotonic()>s["expires"]: RUNS.pop(rid,None)
            elif s["status"] in ("choose_method","awaiting_verification") and time.monotonic()>s["expires"] and not s.get("busy"): await finish(s,"Verification expired.",cancel=True)
        if any(s["status"] not in TERMINAL for s in RUNS.values()): raise HTTPException(409,"Another property photo upload is active.")
        async with start_lock:
            if any(s["status"] not in TERMINAL for s in RUNS.values()): raise HTTPException(409,"Another property photo upload is active.")
            pair=await asyncio.to_thread(saved_login,(uid,token))
            if not pair: raise HTTPException(409,"Save your AppFolio login in Settings first.")
            rid=str(uuid4())
            try: manifest=await rpc(token,"claim_property_photo_upload",{"p_request":request_id,"p_run":rid})
            except SafeStop as e: raise HTTPException(409,str(e)) from None
            s={"id":rid,"request":request_id,"uid":uid,"token":token,"status":"signing_in","message":"Signing in to AppFolio.","methods":[],"items":[dict(i,status="pending") for i in manifest],"expires":time.monotonic()+300}
            RUNS[rid]=s;s["task"]=asyncio.create_task(login(s,pair))
            return view(s)

    @app.get(ROOT+"/runs/{rid}")
    async def status(req:Request,rid:str): return view(await get(req,rid))

    @app.post(ROOT+"/runs/{rid}/method")
    async def method(req:Request,rid:str):
        s=await get(req,rid);v=await body(req,["method"])
        if s["status"]!="choose_method" or v["method"] not in s["methods"] or s.get("busy"): raise HTTPException(409,"Verification method is not available.")
        s["busy"]=True
        try:
            page=s["page"];trusted(page,login=True)
            radio=await unique(page.get_by_role("radio",name=re.compile(r"SMS|text message" if v["method"]=="sms" else r"email|e-mail",re.I)),"verification method")
            await radio.check();await (await unique(page.get_by_role("button",name="Send Verification Code",exact=True),"verification code send button")).click()
            await page.locator('input[autocomplete="one-time-code"]:visible,input[name="otp"]:visible,input[name="code"]:visible,input[name="verification_code"]:visible').or_(page.get_by_role("textbox",name=re.compile(r"(verification|security|authentication|one.time|confirmation) (code|token)|^enter (the )?code$",re.I))).first.wait_for(timeout=20000)
            await auth_stage(s)
        except Exception: await finish(s,"Could not request the AppFolio verification code.")
        finally: s["busy"]=False
        return view(s)

    @app.post(ROOT+"/runs/{rid}/verify")
    async def verify(req:Request,rid:str):
        s=await get(req,rid);v=await body(req,["code"])
        code=v["code"]
        if not isinstance(code,str) or not re.fullmatch(r"[0-9A-Za-z]{4,12}",code): raise HTTPException(400,"Enter the code received from AppFolio.")
        if s["status"]!="awaiting_verification" or s.get("busy"): raise HTTPException(409,"No active verification challenge.")
        s["busy"]=True
        try:
            page=s["page"];trusted(page,login=True)
            otp=await unique(page.locator('input[autocomplete="one-time-code"]:visible,input[name="otp"]:visible,input[name="code"]:visible,input[name="verification_code"]:visible').or_(page.get_by_role("textbox",name=re.compile(r"(verification|security|authentication|one.time|confirmation) (code|token)|^enter (the )?code$",re.I))),"verification code field")
            await otp.fill(code)
            await (await unique(page.get_by_role("button",name=re.compile(r"^(Log in|Verify|Continue|Submit)$",re.I)),"verification submit button")).click()
            try:
                await page.locator('#global-search-input:visible,#input-error:visible,#kc-feedback-wrapper:visible').first.wait_for(timeout=15000)
            except PWTimeout: pass
            await auth_stage(s)
            if s["status"]=="awaiting_verification": s["message"]="Code not accepted yet. Check the latest code and try again."
        except Exception: await finish(s,"AppFolio verification could not be completed.")
        finally: s["busy"]=False;code=None
        return view(s)

    @app.post(ROOT+"/runs/{rid}/cancel")
    async def cancel(req:Request,rid:str):
        s=await get(req,rid);await body(req,[])
        if s["status"] not in ("choose_method","awaiting_verification") or s.get("busy"): raise HTTPException(409,"Cancel is available only while waiting for verification.")
        await finish(s,"Cancelled before uploading.",cancel=True);return view(s)
