"""Browser actions for First Western's staff email composer."""
import re
from urllib.parse import urlsplit

ORIGIN = "https://firstw.appfolio.com"
PROFILE = re.compile(r"^/occupancies/\d+/selected_tenant/\d+/?$")


def words(value):
    return re.findall(r"[a-z0-9]+", value.casefold())


def same_person(left, right):
    def ordered(value):
        if "," in value:
            last, given = value.split(",", 1)
            value = given + " " + last
        return words(value)
    return ordered(left) == ordered(right)


def same_address(actual, expected):
    # Some AppFolio search cards omit the ZIP present in the directory.
    a, b = words(actual), words(expected)
    return a == b or (len(b) > 1 and re.fullmatch(r"\d{5}", b[-1]) and a == b[:-1])


async def open_profile(page, tenant, address):
    if same_person(tenant, "Mo Daher") and words(address) == ["test", "only", "no", "entry", "scheduled"]:
        target = ORIGIN + "/occupancies/6164/selected_tenant/10051"
        await page.goto(target, wait_until="domcontentloaded")
        if page.url.rstrip("/") != target:
            raise ValueError("Could not verify the Mo Daher test profile.")
        await page.get_by_text("Mo Daher", exact=True).first.wait_for()
        return
    await page.goto(ORIGIN, wait_until="domcontentloaded")
    search = page.locator("#global-search-input")
    name_parts = tenant.split(",", 1)
    query = " ".join(part.strip() for part in reversed(name_parts))
    await search.fill(query)
    menu = page.get_by_role("listbox", name="Typeahead menu")
    links = menu.locator('a[href*="/selected_tenant/"]')
    await links.first.wait_for(timeout=15000)
    matches = set()
    for link in await links.all():
        if not same_person(await link.inner_text(), tenant):
            continue
        url = urlsplit(await link.get_attribute("href"))
        if url.netloc not in ("", "firstw.appfolio.com") or not PROFILE.fullmatch(url.path):
            continue
        card = link.locator('xpath=ancestor::*[@role="option"][1]')
        if any(same_address(line, address) for line in (await card.inner_text()).splitlines()):
            matches.add(url.path)
    if len(matches) != 1:
        raise ValueError("Could not match one tenant and unit in AppFolio.")
    await page.goto(ORIGIN + matches.pop())
    if urlsplit(page.url).netloc != "firstw.appfolio.com" or not PROFILE.fullmatch(urlsplit(page.url).path):
        raise ValueError("Could not verify tenant profile.")


async def prepare(page, tenant, address, subject, body, filename, pdf):
    await open_profile(page, tenant, address)
    await page.get_by_role("link", name="email", exact=True).click()
    recipient = (await page.locator("#email_recipients").input_value()).strip()
    if same_person(tenant, "Mo Daher") and words(address) == ["test", "only", "no", "entry", "scheduled"] and recipient.casefold() != "p3nx1lz@gmail.com":
        raise ValueError("The test profile email differs from the expected test recipient.")
    if not re.fullmatch(r"[^\s,;<>@]+@[^\s,;<>@]+\.[^\s,;<>@]+", recipient):
        raise ValueError("AppFolio must show one recipient email.")
    await page.locator("#email_subject").fill(subject)
    await page.locator("#email_message").fill(body)
    def uploaded(response):
        return (response.request.method in ("POST", "PUT")
                and re.search(r"attach|upload|amazonaws", response.url, re.I)
                and 200 <= response.status < 300)
    async with page.expect_response(uploaded, timeout=30000) as pending:
        await page.locator("#power-attachments-file-upload-button").set_input_files(
            {"name": filename, "mimeType": "application/pdf", "buffer": pdf}
        )
    await (await pending.value).finished()
    await page.get_by_text(filename, exact=True).first.wait_for()
    return recipient


def mobile_number(text):
    found = re.findall(r"(?<!\d)(?:\+?1[-. ]*)?\(?(\d{3})\)?[-. ]*(\d{3})[-. ]*(\d{4})(?!\d)", text)
    if len(found) != 1:
        raise ValueError("Could not verify one mobile number in AppFolio.")
    return "".join(found[0])


async def sms_controls(page, tenant, phone):
    panel = page.get_by_text("Texts", exact=True).locator("xpath=ancestor::*[.//textarea and .//select][1]")
    composer = panel.get_by_placeholder("Enter SMS message or type / to use a template", exact=True)
    await composer.wait_for(timeout=15000)
    option = await panel.locator("select option:checked").inner_text()
    parts = re.split(r"\s*[-–]\s*Mobile\b", option, flags=re.I)
    if len(parts) != 2 or not same_person(parts[0], tenant) or mobile_number(parts[1]) != phone:
        raise ValueError("The selected text conversation does not match this tenant and mobile number.")
    return panel, composer


async def prepare_sms(page, tenant, address, body):
    if not isinstance(body, str) or not body.strip() or len(body.encode("utf-16-le")) // 2 > 910:
        raise ValueError("Enter a text message of 1–910 characters.")
    await open_profile(page, tenant, address)
    profile = page.url
    row = page.get_by_text("Mobile", exact=True).locator(
        "xpath=ancestor::*[.//a[starts-with(@href,'tel:')] and (.//button or .//a[not(starts-with(@href,'tel:'))])][1]"
    )
    phone = mobile_number(await row.locator('a[href^="tel:"]').inner_text())
    if urlsplit(profile).path.rstrip("/") == "/occupancies/6164/selected_tenant/10051" and phone != "7656949767":
        raise ValueError("The test profile mobile differs from the expected test recipient.")
    await row.locator('button:visible, a:not([href^="tel:"]):visible').click(timeout=10000)
    panel, composer = await sms_controls(page, tenant, phone)
    if page.url.split("#")[0] != profile.split("#")[0]:
        raise ValueError("AppFolio changed tenant profiles.")
    await composer.fill(body)
    return phone


async def checked_sms_send(page, profile, tenant, phone, body):
    if page.url != profile:
        raise ValueError("AppFolio changed tenant profiles.")
    panel, composer = await sms_controls(page, tenant, phone)
    if await composer.input_value() != body or await panel.locator('input[type=file]').evaluate_all(
            "(fields) => fields.some(f => f.files && f.files.length)"):
        raise ValueError("The AppFolio text draft changed. Review it again.")
    return panel.get_by_role("button", name="Send", exact=True), composer
