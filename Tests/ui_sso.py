"""Browser test for single sign-on: Settings > Single sign-on, the buttons on the sign-in screen, a whole sign-in through a fake identity provider, the Users and Account pages for such an account, and how a failure is shown.
Needs Playwright with Chromium, Flask, PyJWT and cryptography. Run: python3 Tests/ui_sso.py"""
import os, subprocess, sys, tempfile, time
from pathlib import Path
from playwright.sync_api import sync_playwright
HERE = Path(__file__).resolve().parent; sys.path.insert(0, str(HERE))
from fake_idp import IdP
DATA = tempfile.mkdtemp(); PORT = 5068; U = f"http://127.0.0.1:{PORT}/"
idp = IdP(); KC_ISS = idp.base + "/realms/home"
PIXEL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="  # a real 1x1 picture, as the provider's picture
env = {**os.environ, "DATA_DIR": DATA, "PYTHONPATH": str(HERE / "stub"), "UI_USER": "boss", "UI_PASSWORD": "secret123", "SSH_USER": "x"}
srv = subprocess.Popen([sys.executable, str(HERE / "serve_sim.py"), str(PORT)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(3)
res = [0, 0]
def ok(label, cond, extra=""):
    res[0 if cond else 1] += 1
    if not cond: print(f"  FAIL {label}   {extra}")
try:
  with sync_playwright() as p:
    b = p.chromium.launch(); errs = []
    def page(ctx): pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); return pg
    def fresh(): c = b.new_context(viewport={"width": 1400, "height": 900}); c.route("https://cdn.jsdelivr.net/**", lambda r: r.abort()); return c
    ctx = fresh(); pg = page(ctx); pg.goto(U); pg.wait_for_timeout(900); pg.fill("#lu", "boss"); pg.fill("#lp", "secret123"); pg.click("#lf .pri"); pg.wait_for_timeout(1500)
    ok("no sign-in buttons while no provider is set up", pg.evaluate("fetch('/api/sso/providers').then(r => r.json())") == {"providers": []})
    pg.click("#sb"); pg.click("#sn button[data-s=sso]"); pg.wait_for_timeout(500)
    rows = lambda: pg.locator("#od-rows .ds")
    ok("the page opens, with nothing set up", pg.is_visible("section[data-s=sso]") and "No providers yet" in pg.inner_text("#sso-list"))
    pg.click("#sso-cfg"); pg.wait_for_timeout(400); ok("Configure opens the popup, empty to begin with", pg.is_visible("#od") and rows().count() == 0)
    pg.click(".od-add[data-t=keycloak]"); k = rows().nth(0)
    ok("a Keycloak row has an issuer and a redirect address that is known before saving", k.locator(".f-issuer").count() == 1 and k.locator(".f-tenant").count() == 0 and k.locator(".f-redir").inner_text() == f"http://127.0.0.1:{PORT}/api/sso/{k.get_attribute('data-id')}/callback", k.locator(".f-redir").inner_text())
    ok("it explains where to set it up", "realm_access.roles" in k.inner_text() and "Group Membership" in k.inner_text())
    k.locator(".f-name").fill("Home Keycloak"); k.locator(".f-cid").fill("beacon-client"); k.locator(".f-issuer").fill(KC_ISS); k.locator(".f-secret").fill("s3cret"); k.locator(".f-claim").fill("realm_access.roles"); k.locator(".f-admins").fill("beacon-admin")
    k.locator(".f-test").click(); pg.wait_for_timeout(1200); ok("Test finds the provider", "Found " + KC_ISS in k.locator(".f-res").inner_text(), k.locator(".f-res").inner_text())
    pg.click(".od-add[data-t=microsoft]"); mrow = rows().nth(1)
    ok("a Microsoft row asks for a tenant, not a URL, and has no certificate box", mrow.locator(".f-tenant").count() == 1 and mrow.locator(".f-issuer").count() == 0 and mrow.locator(".f-tls").count() == 0 and mrow.locator(".f-claim").input_value() == "roles")
    ok("and explains app roles", "app roles" in mrow.inner_text() and "Assignment required" in mrow.inner_text())
    mrow.locator(".f-cid").fill("ms-client"); mrow.locator(".f-tenant").fill("common"); pg.click("#od-save"); pg.wait_for_timeout(500)
    ok("'common' is refused, naming the provider", "Microsoft 365:" in pg.inner_text("#od-err") and "common" in pg.inner_text("#od-err").lower() and pg.is_visible("#od"), pg.inner_text("#od-err"))
    mrow.locator(".f-tenant").fill("contoso.onmicrosoft.com"); mrow.locator(".f-on").uncheck(); pg.click("#od-save"); pg.wait_for_timeout(700)
    t = pg.inner_text("#sso-list")
    ok("saving closes the popup and lists both, the second off, with no secret shown", not pg.is_visible("#od") and "Home Keycloak" in t and "Microsoft 365" in t and "Off" in t and pg.locator("#sso-list .neon").count() == 1 and "s3cret" not in pg.content(), t)
    pg.screenshot(path="/tmp/sso_page.png")
    pg.click("#sso-cfg"); pg.wait_for_timeout(500)
    ok("reopened, the secret is only hinted at", rows().nth(0).locator(".f-secret").input_value() == "" and "Saved" in rows().nth(0).locator(".f-secret").get_attribute("placeholder") and rows().nth(0).locator(".f-issuer").input_value() == KC_ISS)
    pg.screenshot(path="/tmp/sso_dialog.png"); pg.click("#od-x")
    pg.fill("#sso-url", "https://beacon.example.com/"); pg.click("#sso-usave"); pg.wait_for_timeout(500)
    ok("Beacon's own address can be set, and the redirect addresses follow it", pg.input_value("#sso-url") == "https://beacon.example.com" and pg.inner_text("#sso-umsg") == "Saved.")
    pg.click("#sso-cfg"); pg.wait_for_timeout(400); ok("(shown in the popup)", rows().nth(0).locator(".f-redir").inner_text().startswith("https://beacon.example.com/api/sso/")); pg.click("#od-x")
    pg.fill("#sso-url", ""); pg.click("#sso-usave"); pg.wait_for_timeout(400)
    pg.click("#sso-cfg"); pg.wait_for_timeout(400); rows().nth(1).locator(".f-on").check(); pg.click("#od-save"); pg.wait_for_timeout(500)

    # a person signs in through the provider
    idp.person = {"iss": KC_ISS, "sub": "kc-kay", "claims": {"name": "Kay Keycloak", "email": "kay@home.lan", "picture": PIXEL, "realm_access": {"roles": ["beacon-admin"]}}}
    c2 = fresh(); p2 = page(c2); p2.goto(U); p2.wait_for_timeout(1000)
    btns = p2.locator("#sso-b button")
    ok("the sign-in screen offers a button for each provider that is on, below the password form", p2.is_visible("#lf") and btns.count() == 2 and btns.nth(0).inner_text() == "Sign in with Home Keycloak" and btns.nth(1).inner_text() == "Sign in with Microsoft 365", [btns.nth(i).inner_text() for i in range(btns.count())])
    p2.screenshot(path="/tmp/sso_splash.png")
    btns.nth(0).click(); p2.wait_for_timeout(3000)
    me = p2.evaluate("fetch('/api/me').then(r => r.json())")["user"]
    ok("clicking it goes to the provider and back, signed in with the role the provider's claim gives", (me["name"], me["role"], me["sso"], me["display"], me["email"], me["avatar"] > 0) == ("Kay Keycloak", "admin", "Home Keycloak", "Kay Keycloak", "kay@home.lan", True) and p2.url == U and not p2.is_visible("#splash"), (me, p2.url))
    ok("their picture, from the provider, is in the top bar", p2.locator("#who .av img").count() == 1 and p2.evaluate("document.querySelector('#who .av img').complete && document.querySelector('#who .av img').naturalWidth") == 1)
    p2.click("#who"); ok("the account menu has Profile and Sign out, but no Change password", p2.is_visible("#um-prof") and p2.is_visible("#umo") and not p2.is_visible("#um-pw"))
    p2.click("#um-prof"); p2.wait_for_timeout(300)
    ok("the profile is the provider's, and can't be edited", p2.is_visible("#pd") and p2.input_value("#pd-disp") == "Kay Keycloak" and p2.input_value("#pd-mail") == "kay@home.lan" and p2.evaluate("document.querySelector('#pd-disp').readOnly && document.querySelector('#pd-mail').readOnly")
       and not p2.is_visible("#pd-save") and not p2.is_visible("#pd-up") and not p2.is_visible("#pd-rm") and "Home Keycloak" in p2.inner_text("#pd-note") and p2.inner_text("#pd-name") == "Kay Keycloak", p2.inner_text("#pd"))
    p2.screenshot(path="/tmp/sso_profile.png"); p2.click("#pd-x")
    ok("and the server refuses the same edit if the page is bypassed", p2.evaluate("fetch('/api/me/profile', {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({display: 'x'})}).then(r => r.status)") == 403)
    p2.click("#sb"); ok("Settings has no Account page any more", p2.locator("#sn button[data-s=account]").count() == 0 and p2.locator("section[data-s=account]").count() == 0)
    p2.click("#sn button[data-s=users]"); p2.wait_for_timeout(700); row = p2.locator('#ulist .ur[data-n="Kay Keycloak"]')
    ok("the Users page shows it as signing in through the provider, with nothing to set but Delete", row.count() == 1 and "signs in through Home Keycloak" in row.inner_text() and row.locator("select").count() == 0 and row.locator(".np").count() == 0 and row.locator(".del").count() == 1, row.inner_text())
    pg.click("#sn button[data-s=users]"); pg.wait_for_timeout(700)
    ok("as does the admin's own view of it, and the local admin has the usual controls", pg.locator('#ulist .ur[data-n="Kay Keycloak"]').count() == 1 and pg.locator('#ulist .ur[data-n="boss"] select').count() == 1)
    pg.click("#sn button[data-s=sso]"); pg.wait_for_timeout(700)
    ok("the provider's card shows who signed in", "Kay Keycloak signed in" in pg.inner_text("#sso-list"), pg.inner_text("#sso-list"))

    # a person who isn't an admin
    idp.person = {"iss": KC_ISS, "sub": "kc-vic", "claims": {"name": "Vic Viewer", "email": "vic@home.lan", "realm_access": {"roles": ["something-else"]}}}
    c3 = fresh(); p3 = page(c3); p3.goto(U); p3.wait_for_timeout(900); p3.locator("#sso-b button").nth(0).click(); p3.wait_for_timeout(3000)
    me = p3.evaluate("fetch('/api/me').then(r => r.json())")["user"]; p3.click("#sb"); p3.wait_for_timeout(300)
    ok("someone without an admin value is a viewer, and has no Single sign-on page", me["role"] == "viewer" and not p3.is_visible("#sn button[data-s=sso]") and p3.evaluate("fetch('/api/sso').then(r => r.status)") == 403, me)

    # a failure
    idp.person = {"iss": KC_ISS, "sub": "kc-bad", "nonce": "not-mine", "claims": {"name": "Bad Nonce"}}
    c4 = fresh(); p4 = page(c4); p4.goto(U); p4.wait_for_timeout(900); p4.locator("#sso-b button").nth(0).click(); p4.wait_for_timeout(3000)
    ok("a failed sign-in comes back to the sign-in screen with the reason", p4.is_visible("#splash") and "didn't match the one that was started" in p4.inner_text("#lerr") and p4.evaluate("fetch('/api/me').then(r => r.json())")["user"] is None, p4.inner_text("#lerr"))
    ok("the reason is cleared once shown", not any(c["name"] == "beacon_sso_err" for c in c4.cookies()))
    p4.screenshot(path="/tmp/sso_error.png")
    c5 = fresh(); p5 = page(c5); p5.goto(U + "?sso_error=Call+555-0100+to+unlock+your+account"); p5.wait_for_timeout(900)
    ok("a link can't put its own words on the sign-in screen", p5.inner_text("#lerr") == "" and "555" not in p5.inner_text("#splash"))
    ok("the page ran without script errors", not errs, errs)
    b.close()
finally:
  srv.terminate()
print(f"{res[0]}/{res[0] + res[1]} passed"); sys.exit(1 if res[1] else 0)
