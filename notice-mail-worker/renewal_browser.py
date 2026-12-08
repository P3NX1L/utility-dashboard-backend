"""AppFolio browser adapter for renewal runs. Defaults are the operator-proven selectors; the rest
must be verified against the live layout and supplied in the private config under renewal.selectors."""
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse
import renewal_match as nm
from renewal import Skip, SessionExpired, Rejected

DEFAULTS = {
    'search_input': '#global-search-input',
    'email_unit': 'a:has-text("Email Unit"), button:has-text("Email Unit")',
    'subject': '#email_subject',
    'message': '#email_message',
    'send': '#send_button',
    'contact_mailto': 'a[href^="mailto:"]',
}
# No default: each must be verified on the real AppFolio pages before renewal sending can be enabled.
OPERATOR = ('search_option', 'profile_identity', 'to_recipients', 'cc', 'bcc', 'file_input', 'attachment_name', 'send_confirmation', 'activity')
LOGIN = ('username', 'password', 'login', 'otp', 'verify_otp', 'logged_in')
EMAIL = re.compile(r'^[^@\s]+@[^@\s]+\.[a-z]{2,}$', re.I)
EXCLUDED_KINDS = re.compile(r'\b(prospect|move[\s-]?out)\b', re.I)


def renewal_selectors(config):
    return {**DEFAULTS, **(config.get('renewal') or {}).get('selectors', {})}


def renewal_configured(config):
    s, login = renewal_selectors(config), config.get('selectors', {})
    return all(s.get(k) for k in OPERATOR) and all(login.get(k) for k in LOGIN)


class RenewalBrowser:
    def __init__(self, config, login=None):
        self.login_pair = login
        if not renewal_configured(config):
            raise Rejected('Verified AppFolio renewal selectors are not configured.')
        self.config, self.s, self.ls = config, renewal_selectors(config), config['selectors']
        self.profile_url = None

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        try:
            self.browser = self.pw.chromium.launch(headless=True)
            # In-memory cookies only: no traces, screenshots, videos or storage_state.
            self.context = self.browser.new_context()
            self.temp = tempfile.TemporaryDirectory()
            self.page = self.context.new_page()
            self.page.set_default_timeout(30_000)
            return self
        except Exception:
            self.pw.stop()
            raise

    def __exit__(self, *_):
        try:
            self.context.close()
        finally:
            self.browser.close()
            self.pw.stop()
            self.temp.cleanup()

    # ------------------------------------------------------------ helpers
    def trusted(self):
        origin, actual = urlparse(self.config['loginUrl']), urlparse(self.page.url)
        if actual.scheme != 'https' or actual.netloc != origin.netloc:
            raise Rejected('Browser left the configured AppFolio site.')

    def one(self, key, parent=None, sel=None):
        q = (parent or self.page).locator(sel or self.s[key])
        if q.count() != 1:
            raise Skip(f'AppFolio page element "{key}" was missing or not unique.')
        return q

    def login(self, otp):
        self.page.goto(self.config['loginUrl'], wait_until='domcontentloaded')
        self.trusted()
        ls = self.ls
        self.page.locator(ls['username']).fill(self.login_pair[0])
        self.page.locator(ls['password']).fill(self.login_pair[1])
        self.page.locator(ls['login']).click()
        self.page.wait_for_function('([a,b]) => !!document.querySelector(a)?.offsetParent || !!document.querySelector(b)?.offsetParent', arg=[ls['otp'], ls['logged_in']])
        self.trusted()
        if self.page.locator(ls['otp']).is_visible():  # genuine AppFolio challenge only
            code = otp()
            try:
                self.page.locator(ls['otp']).fill(code)
                self.page.locator(ls['verify_otp']).click()
            finally:
                if self.page.locator(ls['otp']).is_visible():
                    self.page.locator(ls['otp']).fill('')
                code = None
        self.page.locator(ls['logged_in']).wait_for(state='visible')
        self.trusted()
        self.home = self.page.url

    def session_alive(self):
        try:
            self.trusted()
        except Rejected:
            return False
        return self.page.locator(self.ls['username']).count() == 0 and self.page.locator(self.ls['logged_in']).count() > 0

    def reset(self):
        self.page.goto(self.home, wait_until='domcontentloaded')

    def identity_ok(self, text, it):
        unit_tokens = re.sub(r'[^a-z0-9]', ' ', (it['unitText'] or '').lower()).split()
        return (nm.text_has(text, nm.name(it['tenantName'])) and nm.text_has(text, nm.street(it['streetText']).split())
                and (not unit_tokens or nm.text_has(text, unit_tokens)))

    # ------------------------------------------------------------ per recipient
    def prepare(self, it, subject, body, filename, data):
        self.reset()
        if not self.session_alive():
            raise SessionExpired()
        box = self.one('search_input')
        box.fill(it['tenantName'])
        options = self.page.locator(self.s['search_option'])
        try:
            options.first.wait_for(state='visible', timeout=15_000)
        except Exception:
            raise Skip('AppFolio search found no results for this tenant.') from None
        hits = []
        for i in range(options.count()):
            o = options.nth(i)
            text = o.inner_text()
            if re.search(r'\btenant\b', text, re.I) and not EXCLUDED_KINDS.search(text) and self.identity_ok(text, it):
                hits.append(o)
        if not hits:
            raise Skip('No AppFolio Tenant result matched this name, street and unit.')
        if len(hits) > 1:
            raise Skip('More than one AppFolio Tenant result matched; skipped to avoid the wrong tenant.')
        hits[0].click()
        profile = self.page.locator(self.s['profile_identity'])
        profile.first.wait_for(state='visible')
        self.trusted()
        if profile.count() != 1 or not self.identity_ok(profile.inner_text(), it):
            raise Skip('The AppFolio tenant profile did not match name, street and unit.')
        self.profile_url = self.page.url
        emails = set()
        for a in profile.locator(self.s['contact_mailto']).all():
            addr = (a.get_attribute('href') or '')[len('mailto:'):].split('?')[0].strip().lower()
            if addr:
                emails.add(addr)
        emails = sorted(emails)
        if not emails or not all(EMAIL.match(e) for e in emails):
            raise Skip('The AppFolio tenant profile has no valid email address.')
        if len(emails) > 1:
            raise Skip('The AppFolio tenant profile lists more than one email address; skipped so only one authorized recipient is used.')
        email = emails[0]
        self.before = self.page.locator(self.s['activity']).count()
        self.one('email_unit').click()
        self.one('subject').wait_for(state='visible')
        to = [t.strip().lower() for t in self.page.locator(self.s['to_recipients']).all_inner_texts() if t.strip()]
        if to != [email]:
            raise Skip('The AppFolio email form was not addressed to exactly this tenant.')
        for key in ('cc', 'bcc'):
            if self.one(key).input_value().strip():
                raise Skip('The AppFolio email form had extra CC/BCC recipients.')
        self.one('subject').fill(subject)
        self.one('message').fill(body)
        folder = Path(self.temp.name) / it['sha256']
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / Path(filename).name
        path.write_bytes(data)
        self.one('file_input').set_input_files(str(path))
        names = self.page.locator(self.s['attachment_name'])
        try:
            names.filter(has_text=path.name).first.wait_for(state='visible', timeout=60_000)
        except Exception:
            raise Skip('The letter upload did not finish in AppFolio.') from None
        if [n.strip() for n in names.all_inner_texts()] != [path.name]:
            raise Skip('The AppFolio email had a different or extra attachment.')
        if self.one('subject').input_value() != subject or self.one('message').input_value().replace('\r\n', '\n') != body:
            raise Skip('The AppFolio email subject or message did not match.')
        return email

    def send(self):
        self.one('send').click()  # exactly one click
        try:
            self.page.locator(self.s['send_confirmation']).first.wait_for(state='visible', timeout=60_000)
            return True
        except Exception:
            return False

    def verify_record(self, it, email):
        self.page.goto(self.profile_url, wait_until='domcontentloaded')
        self.trusted()
        rows = self.page.locator(self.s['activity'])
        if rows.count() <= self.before:
            return False
        texts = [t.lower() for t in rows.all_inner_texts()]
        return sum(1 for t in texts if 'lease renewal notice' in t and email in t) >= 1

