"""Run from a staff workstation with a dedicated authenticated browser profile."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

SUBJECT = "Lease Renewal Notice"
def require(ok, message):
    if not ok:
        raise ValueError(message)

def check(job, host):
    u = urlsplit(job["tenant_url"])
    require(host.endswith(".appfolio.com") and u.scheme == "https" and
            u.netloc == host and u.path.strip("/") and not u.fragment and not u.query,
            "Expected a tenant detail URL on the configured AppFolio account")
    for key in ("tenant", "unit", "email"):
        require(bool(job[key].strip()), "Missing " + key)
    p = Path(job["pdf"])
    data = p.read_bytes()
    require(p.suffix.lower()==".pdf" and data.startswith(b"%PDF-") and
            b"%%EOF" in data[-1024:], "Expected a complete PDF")
    digest = hashlib.sha256(data).hexdigest()
    require(digest == job["sha256"], "PDF differs from reviewed assignment")
    return data, hashlib.sha256((job["tenant_url"].rstrip("/")+"|"+digest).encode()).hexdigest()

def run(page, db, cfg, j, send=False):
    data, key = check(j, cfg["host"])
    if db.execute("select 1 from deliveries where id=?", (key,)).fetchone():
        return "Previously submitted or uncertain. Check AppFolio history."
    s = cfg["selectors"]
    page.goto(j["tenant_url"])
    def detail():
        require(page.url.rstrip("/") == j["tenant_url"].rstrip("/"), "Unexpected profile URL")
        for field in ("tenant", "unit"):
            require(page.locator(s[field]).inner_text().strip() == j[field].strip(),
                    "Profile mismatch: "+field)
    detail()
    page.locator(s["compose"]).click()
    dialog = page.locator(s["dialog"])
    def el(name):
        return dialog.locator(s[name])
    def recipient():
        addresses = re.findall(r"[A-Z0-9._%+'-]+@[A-Z0-9.-]+\.[A-Z]{2,}", el("recipients").inner_text(), re.I)
        require([a.casefold() for a in addresses] == [j["email"].casefold()], "Unexpected recipient list")
    recipient()
    el("subject").fill(SUBJECT)
    body = Path(cfg["body_file"]).read_text().strip()
    require(bool(body), "Missing approved message")
    el("body").fill(body)
    name = Path(j["pdf"]).name
    el("file").set_input_files({"name":name,"mimeType":"application/pdf","buffer":data})
    el("attachment_ready").wait_for()
    require(el("attachment_ready").all_inner_texts()==[name], "Attachment list mismatch")
    recipient()
    detail()
    if not send:
        return "Draft checked. Send was not clicked."
    require(not page.locator(s["sent"]).is_visible(), "Stale send confirmation")
    with db:
        db.execute("insert into deliveries values (?, 'uncertain')", (key,))
    el("send").click()
    page.locator(s["sent"]).wait_for(state="visible")
    with db:
        db.execute("update deliveries set status='confirmed' where id=?", (key,))
    return "AppFolio confirmed submission."

def main():
    from playwright.sync_api import sync_playwright
    parser=argparse.ArgumentParser()
    for arg in ("config","job","profile","ledger"):
        parser.add_argument(arg)
    parser.add_argument("--send-dummy", action="store_true")
    args=parser.parse_args()
    cfg,j=(json.loads(Path(f).read_text()) for f in (args.config,args.job))
    if args.send_dummy:
        require(j["tenant"]==cfg["dummy_name"] and j["tenant_url"]==cfg["dummy_url"] and
                j["email"].casefold()==cfg["dummy_email"].casefold(), "Dummy-only pilot")
    check(j,cfg["host"])
    with sqlite3.connect(args.ledger) as db, sync_playwright() as pw:
        db.execute("create table if not exists deliveries(id text primary key,status text not null)")
        ctx=pw.chromium.launch_persistent_context(args.profile, headless=False)
        try:
            page=ctx.new_page()
            page.goto("https://"+cfg["host"])
            input("Complete normal staff sign-in and MFA in the browser, then press Enter. ")
            print(run(page,db,cfg,j,args.send_dummy))
        finally:
            ctx.close()
if __name__=="__main__":
    main()
