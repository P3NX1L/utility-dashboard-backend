"""Offline AppFolio-shaped pages for RenewalBrowser: every request is intercepted; nothing leaves the sandbox."""
import os, unittest
from unittest.mock import patch
from renewal_browser import RenewalBrowser
from renewal import Skip, SUBJECT, BODY

LOGIN = {k: '#' + k for k in ('username', 'password', 'login', 'otp', 'verify_otp', 'logged_in')}
SEL = {'search_option': '.search-option', 'profile_identity': '#profile', 'to_recipients': '.to-chip', 'cc': '#email_cc', 'bcc': '#email_bcc',
       'file_input': '#email_file', 'attachment_name': '.attached-file', 'send_confirmation': '.flash-success', 'activity': '.activity'}
IT = {'tenantName': 'Doe, Jane', 'streetText': '10 Elm St', 'unitText': 'Garden Rear', 'sha256': 'a' * 64, 'ordinal': 0}

def page(mode):
    options = '<div class="search-option">Jane Doe · Prospect · 10 Elm St Unit Garden Rear</div>'
    options += '<div class="search-option">Jane Doe · Move Out task · 10 Elm St Unit Garden Rear</div>'
    options += '<div class="search-option" onclick="showProfile()">Jane Doe · Tenant · 10 Elm St Unit Garden Rear</div>'
    if mode == 'two-tenants':
        options += '<div class="search-option">Jane Doe · Tenant · 10 Elm St Unit Garden Rear</div>'
    chips = '<span class="to-chip">jane@example.test</span>' + ('<span class="to-chip">roommate@example.test</span>' if mode == 'extra-recipient' else '')
    return f'''<!DOCTYPE html><html><body>
    <input id="username"><input id="password"><button id="login" onclick="document.getElementById('otp').style.display='block'">Log in</button>
    <input id="otp" style="display:none"><button id="verify_otp" onclick="login()">Verify</button>
    <div id="app" style="display:none"><span id="logged_in">Signed in</span><input id="global-search-input" oninput="document.getElementById('results').style.display='block'">
      <div id="results" style="display:none">{options}</div>
      <div id="profile" style="display:none">Jane Doe — 10 Elm St, Unit Garden Rear <a href="mailto:jane@example.test">jane@example.test</a>
        <a onclick="document.getElementById('composer').style.display='block'">Email Unit</a></div>
      <div id="activities"></div>
      <div id="composer" style="display:none">{chips}<input id="email_cc"><input id="email_bcc"><input id="email_subject"><textarea id="email_message"></textarea>
        <input id="email_file" type="file" onchange="setTimeout(()=>{{for(const f of this.files){{const s=document.createElement('span');s.className='attached-file';s.textContent=f.name;document.getElementById('files').append(s)}}}},50)"><div id="files"></div>
        <button id="send_button" onclick="sendIt()">Send</button></div><div id="flash"></div></div>
    <script>
      function login(){{document.getElementById('otp').style.display='none';document.getElementById('username').remove();document.getElementById('password').remove();document.getElementById('app').style.display='block'}}
      function showProfile(){{document.getElementById('profile').style.display='block'}}
      function sendIt(){{window.clicks=(window.clicks||0)+1;const f=document.createElement('div');f.className='flash-success';f.textContent='Email sent';document.getElementById('flash').append(f)}}
    </script></body></html>'''

class Fixture(RenewalBrowser):
    def __init__(self, mode):
        super().__init__({'loginUrl': 'https://x.appfolio.com/login', 'selectors': LOGIN, 'renewal': {'selectors': SEL}}); self.mode = mode
    def __enter__(self):
        super().__enter__(); self.context.route('**/*', lambda r: r.fulfill(status=200, content_type='text/html', body=page(self.mode))); return self
    def reset(self): pass  # single-page fixture keeps state

class RenewalBrowserTests(unittest.TestCase):
    def run_mode(self, mode):
        with patch.dict(os.environ, {'APPFOLIO_USERNAME': 'offline-user', 'APPFOLIO_PASSWORD': 'offline-pass'}):
            with Fixture(mode) as b:
                codes = []
                b.login(lambda: codes.append(1) or '123456')
                self.assertEqual(codes, [1]); self.assertTrue(b.session_alive())
                try:
                    email = b.prepare(IT, SUBJECT, BODY, 'jane.pdf', b'%PDF-1.4 test')
                except Skip as e:
                    return str(e), b.page.evaluate('window.clicks||0')
                self.assertEqual(b.page.locator('#email_message').input_value(), BODY)
                self.assertTrue(b.send())
                return email, b.page.evaluate('window.clicks||0')

    def test_tenant_not_prospect_or_move_out_and_exact_upload(self):
        self.assertEqual(self.run_mode('ok'), ('jane@example.test', 1))
    def test_two_tenant_results_skip(self):
        msg, clicks = self.run_mode('two-tenants'); self.assertIn('More than one', msg); self.assertEqual(clicks, 0)
    def test_prefilled_extra_recipient_skip(self):
        msg, clicks = self.run_mode('extra-recipient'); self.assertIn('exactly this tenant', msg); self.assertEqual(clicks, 0)

if __name__ == '__main__': unittest.main()

