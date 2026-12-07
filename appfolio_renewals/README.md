# AppFolio lease renewal pilot

This is a workstation pilot with a local SQLite delivery ledger. Use the same private, durable ledger path for every invocation. A browser or network failure after a send attempt reserves that tenant/PDF pair indefinitely. Reconcile uncertain outcomes against AppFolio communication history before any manual resend. A confirmed submission does not prove inbox delivery.

Install Python Playwright and its Chromium browser. Run `python send.py config.json job.json PRIVATE_BROWSER_PROFILE PRIVATE_LEDGER.sqlite` to check a draft. Add `--send-dummy` for the configured dummy profile only. Sign in normally in the opened browser, including any MFA. The default check can populate a draft and stage its attachment in AppFolio.

The job JSON needs tenant_url (canonical tenant detail URL), tenant (exact profile name), unit (exact unit label), email, pdf (local path), and sha256 (hex digest of the reviewed letter). Review the actual PDF against the assignment. The hash detects substitutions after review, not incorrect assignments at intake.

Config JSON needs host (account hostname), body_file (local UTF-8 file with the approved exact message), dummy_name, dummy_url, dummy_email and a selectors object. Map the following CSS or Playwright selectors in the signed-in account before using this pilot. Never guess a selector for the Send control.

| Key | Element |
|---|---|
| tenant, unit | Exact visible profile fields, still present with composer open |
| compose, dialog | Tenant email action and active composer |
| recipients | Visible container displaying all actual To, CC and BCC email addresses |
| subject, body, file, send | Inputs and email submit button inside composer |
| attachment_ready | One filename element per fully uploaded attachment in composer |
| sent | Explicit successful email submission confirmation on page |

Recipient chips that hide email addresses, a composer that navigates away from the profile, or different success UI require an adapter change. No broad send or dashboard endpoint is enabled. Keep job files, browser profiles, selectors containing account details, PDFs and the ledger outside git.
