"""Browser smoke test: sign-in, tabs, styles, lists, filters, apps, custom icons, tiles, About link, account menu, roles, inactivity. Needs Playwright with Chromium. Run: python3 tests/ui_smoke.py"""
import base64, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from playwright.sync_api import sync_playwright
HERE = Path(__file__).resolve().parent; DATA = tempfile.mkdtemp(); PORT = 5064; U = f"http://127.0.0.1:{PORT}/"
env = {**os.environ, "DATA_DIR": DATA, "PYTHONPATH": str(HERE / "stub"), "UI_USER": "boss", "UI_PASSWORD": "secret123", "SSH_USER": "x"}
srv = subprocess.Popen([sys.executable, str(HERE / "serve_sim.py"), str(PORT)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(3)
res = [0, 0]
def ok(label, cond, extra=""):
    res[0 if cond else 1] += 1
    if not cond: print(f"  FAIL {label}   {extra}")
def ctxpage(b, **kw):
    ctx = b.new_context(viewport={"width": 1400, "height": 900}, **kw); errs = []
    ctx.route("https://github.com/**", lambda r: r.fulfill(body="<html>github</html>", content_type="text/html")); ctx.route("**/chart.umd.min.js", lambda r: r.abort()); ctx.route("https://cdn.jsdelivr.net/**", lambda r: r.abort())
    pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); return ctx, pg, errs
def login(pg, u="boss", p="secret123", remember=False):
    pg.fill("#lu", u); pg.fill("#lp", p); remember and pg.check("#lr"); pg.click("#lf .pri"); pg.wait_for_timeout(1500)
def api(pg, method, url, body=None): return pg.evaluate("async ([m, u, b]) => (await fetch(u, {method: m, headers: {'Content-Type': 'application/json'}, body: b && JSON.stringify(b)})).status", [method, url, body])
names = lambda pg: pg.evaluate("[...document.querySelectorAll('#lpanel .items .li .nm b')].map(e => e.textContent)")
try:
  with sync_playwright() as p:
    b = p.chromium.launch(); ctx, pg, errs = ctxpage(b); pg.goto(U); pg.wait_for_timeout(900)
    ok("sign-in screen first", pg.is_visible("#splash")); pg.fill("#lu", "boss"); pg.fill("#lp", "no"); pg.click("#lf .pri"); pg.wait_for_timeout(500); ok("wrong password is refused", "Wrong" in pg.inner_text("#lerr")); login(pg); ok("signed in", not pg.is_visible("#splash"))
    api(pg, "POST", "/api/settings", {"guest": True}); api(pg, "POST", "/api/users", {"name": "viewer1", "password": "password1", "role": "viewer"})
    for n, h in (("Office AP", "192.168.1.20"), ("Core Switch", "192.168.1.2")): api(pg, "POST", "/api/devices", {"name": n, "host": h})
    api(pg, "POST", "/api/servers", {"name": "NAS", "host": "10.0.0.2", "type": "server"}); pg.wait_for_timeout(3500); pg.reload(); pg.wait_for_timeout(1800)
    for tab in ("home", "network", "servers", "apps"):
        pg.click(f"#tabs button[data-t={tab}]"); pg.wait_for_timeout(700)
        ok(f"{tab} tab shows", pg.is_visible("#lpanel") if tab != "home" else pg.is_visible("#grid"))
    pg.click("#tabs button[data-t=home]"); pg.wait_for_timeout(700); sm = pg.inner_text("#grid .t-summary"); ok("Network summary shows one throughput total", "Throughput" in sm and "received" not in sm.lower() and "sent" not in sm.lower(), sm.replace("\n", " "))
    pg.click("#tabs button[data-t=network]"); pg.wait_for_timeout(800)
    ok("devices listed A-Z with live numbers", names(pg) == ["Core Switch", "Office AP"] and "–" not in pg.inner_text("#lpanel .items .li:nth-child(2) .c3"), names(pg))
    pg.click("#lpanel .items .li:first-child .lr"); pg.wait_for_timeout(500); ok("a row opens with a graph", pg.is_visible("#lpanel .items .li:first-child .ld canvas"))
    pg.click("#lpanel .items .li:first-child .lr"); ok("Filter button shows with nothing active", pg.inner_text("#lpanel .flt") == "Filter")
    pg.click("#lpanel .flt"); pg.wait_for_timeout(300); ok("Filter opens a window with status and the types present", pg.is_visible("#fd") and pg.locator("#fd-types input").count() == 2 and "Access point" in pg.inner_text("#fd-types") and "Switch" in pg.inner_text("#fd-types"), pg.inner_text("#fd"))
    pg.uncheck("#fd-types input[value=ap]"); pg.click("#fd-ok"); pg.wait_for_timeout(300)
    ok("Type filter keeps only switches, and the button says one filter is on", names(pg) == ["Core Switch"] and pg.inner_text("#lpanel .flt") == "Filter (1)", (names(pg), pg.inner_text("#lpanel .flt")))
    pg.reload(); pg.wait_for_timeout(1800); pg.click("#tabs button[data-t=network]"); pg.wait_for_timeout(600); ok("the filter is remembered across a reload", names(pg) == ["Core Switch"], names(pg))
    pg.click("#lpanel .flt"); pg.check("#fd input[name=fd-s][value=offline]"); pg.click("#fd-ok"); pg.wait_for_timeout(300)
    ok("online devices are hidden by the Offline filter, with a way back", names(pg) == [] and pg.is_visible("#lpanel .nomatch") and not pg.is_visible("#lpanel .none2"))
    pg.click("#lpanel .fclr"); pg.wait_for_timeout(300); ok("Clear filter brings everything back", names(pg) == ["Core Switch", "Office AP"] and pg.inner_text("#lpanel .flt") == "Filter", names(pg))
    api(pg, "POST", "/api/servers", {"name": "Lab VM", "host": "10.0.0.3", "type": "vm"}); pg.wait_for_timeout(3500); pg.reload(); pg.wait_for_timeout(1800); pg.click("#tabs button[data-t=servers]"); pg.wait_for_timeout(700)
    pg.click("#lpanel .flt"); pg.check("#fd input[name=fd-s][value=offline]"); pg.click("#fd-ok"); pg.wait_for_timeout(300); ok("servers: Offline shows only the VM that doesn't answer", names(pg) == ["Lab VM"], names(pg))
    pg.click("#lpanel .flt"); pg.check("#fd input[name=fd-s][value='']"); pg.uncheck("#fd-types input[value=vm]"); ok("servers: the types offered are Server and Virtual machine", "Virtual machine" in pg.inner_text("#fd-types") and pg.locator("#fd-types input").count() == 2); pg.click("#fd-ok"); pg.wait_for_timeout(300)
    ok("servers: Type filter keeps only servers", names(pg) == ["NAS"], names(pg)); pg.click("#lpanel .flt"); pg.click("#fd-clear"); pg.wait_for_timeout(300); ok("Clear in the window resets it", names(pg) == ["Lab VM", "NAS"] and pg.inner_text("#lpanel .flt") == "Filter", names(pg))
    pg.click("#tabs button[data-t=apps]"); pg.wait_for_timeout(500); ok("the Apps list has no Filter button", pg.locator("#lpanel .flt").count() == 0); pg.click("#tabs button[data-t=network]"); pg.wait_for_timeout(500)
    for st in ("honeycrisp", "pastel", "stark"):
        pg.click("#sb"); pg.select_option("#style", st); pg.click("#sx"); pg.wait_for_timeout(500)
        g = pg.evaluate("(() => { const p = document.querySelector('#pill'), a = document.querySelector('#tabs button[aria-current=page]'); return Math.abs(p.offsetLeft - a.offsetLeft) <= 1 && p.offsetWidth === a.offsetWidth; })()"); ok(f"tab oval is on the selected tab ({st})", g)
    blue = lambda: pg.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--blue').trim()")
    pg.click("#sb"); pg.select_option("#style", "pastel"); lilac = blue()
    ok("Pastel offers eight accent colours, Lilac (the original) selected", pg.locator("#accRow button").count() == 8 and pg.get_attribute("#accRow [data-a=lilac]", "aria-checked") == "true" and pg.evaluate("document.documentElement.dataset.accent") is None and lilac == "#9a6bff", lilac)
    pg.click("#accRow [data-a=sage]"); pg.wait_for_timeout(500); sage = blue()
    ok("picking Sage recolours the theme and marks it selected", pg.evaluate("document.documentElement.dataset.accent") == "sage" and sage != lilac and pg.get_attribute("#accRow [data-a=sage]", "aria-checked") == "true" and pg.get_attribute("#accRow [data-a=lilac]", "aria-checked") == "false", sage)
    pg.reload(); pg.wait_for_timeout(1500); ok("the accent is remembered across a reload (and applied before the page paints)", pg.evaluate("document.documentElement.dataset.accent") == "sage" and blue() == sage)
    pg.click("#sb"); pg.select_option("#style", "honeycrisp"); ok("the accent choice only shows for Pastel", pg.is_hidden("#accRow"))
    pg.select_option("#style", "pastel"); pg.click("#accRow [data-a=lilac]"); pg.wait_for_timeout(400); ok("Lilac puts the original look back", pg.evaluate("document.documentElement.dataset.accent") is None and blue() == lilac)
    pg.select_option("#style", "honeycrisp"); pg.click("#sx")
    pg.click("#tabs button[data-t=apps]"); pg.wait_for_timeout(600); pg.click("#lpanel .add"); pg.fill("#lpanel .addfm input[name=name]", "Lab Wiki"); pg.fill("#lpanel .addfm input[name=icon]", "📚"); pg.fill("#lpanel .addfm input[name=url]", "https://wiki.lan"); pg.click("#lpanel .addfm .pri"); pg.wait_for_timeout(900)
    ok("an app with an emoji icon is listed", "Lab Wiki" in names(pg) and "📚" in pg.inner_text("#lpanel .items"))
    PNG1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
    pg.click("#lpanel .add"); pg.fill("#lpanel .addfm input[name=name]", "Pic App"); pg.fill("#lpanel .addfm input[name=url]", "https://pic.lan")
    pg.set_input_files("#lpanel .addfm .fi", {"name": "i.png", "mimeType": "image/png", "buffer": PNG1}); pg.wait_for_timeout(900)
    ok("picking a picture previews it and replaces the icon text box", pg.is_disabled("#lpanel .addfm input[name=icon]") and pg.is_visible("#lpanel .addfm .rmi") and pg.locator("#lpanel .addfm .pv img").count() == 1)
    pg.click("#lpanel .addfm .pri"); pg.wait_for_timeout(1200)
    src = lambda: pg.evaluate("[...document.querySelectorAll('#lpanel .items .li')].filter(e => e.textContent.includes('Pic App'))[0]?.querySelector('.nm .ic img')?.getAttribute('src')")
    ok("the app is listed with its own picture, and it loads", (src() or "").startswith("/api/appicon/") and pg.evaluate("(() => { const i = [...document.querySelectorAll('#lpanel .items .li')].filter(e => e.textContent.includes('Pic App'))[0].querySelector('.nm .ic img'); return i.complete && i.naturalWidth > 0; })()"), src())
    ok("the picture is stored apart from the icon cache", len(os.listdir(DATA + "/appicons")) == 1, os.listdir(DATA + "/appicons") if os.path.isdir(DATA + "/appicons") else None)
    pg.reload(); pg.wait_for_timeout(1500); pg.click("#tabs button[data-t=apps]"); pg.wait_for_timeout(700); ok("it is still there after a reload", (src() or "").startswith("/api/appicon/"), src())
    pg.evaluate("[...document.querySelectorAll('#lpanel .items .li')].filter(e => e.textContent.includes('Pic App'))[0].querySelector('.ed2').click()"); pg.wait_for_timeout(500)
    ok("editing shows that it uses its own picture, with Remove", pg.is_disabled("#lpanel .fm input[name=icon]") and pg.is_visible("#lpanel .fm .rmi"))
    pg.click("#lpanel .fm .rmi"); pg.fill("#lpanel .fm input[name=icon]", "🧪"); pg.click("#lpanel .fm .pri"); pg.wait_for_timeout(1200)
    ok("removing the picture lets the icon be text again, and the file is deleted", "🧪" in pg.inner_text("#lpanel .items") and not os.listdir(DATA + "/appicons"), os.listdir(DATA + "/appicons"))
    pg.click("#lpanel .add"); pg.fill("#lpanel .addfm input[name=name]", "Too Big"); pg.set_input_files("#lpanel .addfm .fi", {"name": "big.png", "mimeType": "image/png", "buffer": PNG1 + b"\0" * 250_000}); pg.wait_for_timeout(500)
    ok("a picture over 200 KB is refused on the page", "over 200 KB" in pg.inner_text("#lpanel .addfm .ih") and not pg.is_disabled("#lpanel .addfm input[name=icon]"), (pg.inner_text("#lpanel .addfm .ih"), pg.is_disabled("#lpanel .addfm input[name=icon]"))); pg.click("#lpanel .addfm .x"); pg.wait_for_timeout(200)
    pg.click("#tabs button[data-t=network]"); pg.wait_for_timeout(500)
    pg.click("#tabs button[data-t=home]"); pg.wait_for_timeout(600); pg.click("#edit"); pg.select_option("#add", "app:"); pg.wait_for_timeout(400); pg.select_option("#grid .t-app select", label="Lab Wiki"); pg.wait_for_timeout(500)
    ok("an App tile shows the chosen app", pg.locator("#grid .t-app a.app b").inner_text() == "Lab Wiki"); pg.click("#edit")
    pg.click("#sb"); ok("Settings has no Feedback page", pg.locator("#sn button", has_text="Feedback").count() == 0); pg.click("#sn button[data-s=about]")
    ok("About links to the repository", pg.get_attribute("#sd section[data-s=about] a[href*='github.com/matt-waldeck/beacon']", "href") == "https://github.com/matt-waldeck/beacon"); pg.click("#sx")
    pg.click("#who"); ok("account menu offers Sign out", pg.is_visible("#umo")); pg.click("#umo"); pg.wait_for_timeout(700); ok("signed out to the splash", pg.is_visible("#splash"))
    login(pg, "viewer1", "password1"); ok("viewer: no add or edit controls", not pg.is_visible("#edit"))
    ok("viewer is refused admin data", (api(pg, "GET", "/api/users"), api(pg, "GET", "/api/storage"), api(pg, "PUT", "/api/dash", {}), api(pg, "POST", "/api/settings", {"interval": 31})) == (403, 403, 403, 403))
    pg.click("#who"); pg.click("#umo"); pg.wait_for_timeout(700); pg.click("#lg"); pg.wait_for_timeout(1500); pg.click("#sb"); ok("guest: no Users or Account", pg.is_hidden("#sn button[data-s=users]") and pg.is_hidden("#sn button[data-s=account]"))
    print("  page errors:", errs or "none"); ok("no page errors", not errs, errs); ctx.close()
    ctx, pg, errs = ctxpage(b); pg.clock.install(); pg.goto(U); pg.clock.resume(); pg.wait_for_timeout(900); login(pg); api(pg, "POST", "/api/settings", {"idle_minutes": 2})
    pg.click("#who"); pg.click("#umo"); pg.wait_for_timeout(600); login(pg); pg.clock.fast_forward("03:30"); pg.wait_for_timeout(1500); ok("idle sign-out explains itself", pg.is_visible("#splash") and "inactivity" in pg.inner_text("#lerr")); ctx.close()
    ctx, pg, errs = ctxpage(b); pg.clock.install(); pg.goto(U); pg.clock.resume(); pg.wait_for_timeout(900); login(pg, remember=True); pg.clock.fast_forward("10:00"); pg.wait_for_timeout(800); ok("keep-me-signed-in is exempt", not pg.is_visible("#splash")); ctx.close(); b.close()
finally:
    srv.terminate(); shutil.rmtree(DATA, ignore_errors=True)
print(f"\nui smoke: {res[0]} passed, {res[1]} failed"); sys.exit(1 if res[1] else 0)
