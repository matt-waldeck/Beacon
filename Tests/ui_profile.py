"""Browser test for accounts: the menu at the top right (Profile, Change password, Sign out), editing a display name and email, uploading and removing a picture, changing the password, and that Settings no longer has an Account page.
Needs Playwright with Chromium. Run: python3 Tests/ui_profile.py"""
import os, struct, subprocess, sys, tempfile, time, zlib
from pathlib import Path
from playwright.sync_api import sync_playwright
HERE = Path(__file__).resolve().parent; DATA = tempfile.mkdtemp(); PORT = 5069; U = f"http://127.0.0.1:{PORT}/"
def png(w, h, rgb=(200, 40, 40)):  # a real picture, made by hand
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h)); ch = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")
PIC, NOTPIC = Path(DATA) / "photo.png", Path(DATA) / "notes.png"; PIC.write_bytes(png(300, 200)); NOTPIC.write_text("this is not a picture")
env = {**os.environ, "DATA_DIR": DATA, "PYTHONPATH": str(HERE / "stub"), "UI_USER": "boss", "UI_PASSWORD": "secret123", "SSH_USER": "x"}
srv = subprocess.Popen([sys.executable, str(HERE / "serve_sim.py"), str(PORT)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(3)
res = [0, 0]
def ok(label, cond, extra=""):
    res[0 if cond else 1] += 1
    if not cond: print(f"  FAIL {label}   {extra}")
try:
  with sync_playwright() as p:
    b = p.chromium.launch(); errs = []
    def fresh(): c = b.new_context(viewport={"width": 1400, "height": 900}); c.route("https://cdn.jsdelivr.net/**", lambda r: r.abort()); pg = c.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); return c, pg
    def signin(pg, n, pw): pg.goto(U); pg.wait_for_timeout(900); pg.fill("#lu", n); pg.fill("#lp", pw); pg.click("#lf .pri"); pg.wait_for_timeout(1500)
    me = lambda pg: pg.evaluate("fetch('/api/me').then(r => r.json())")["user"]
    ctx, pg = fresh(); signin(pg, "boss", "secret123")
    ok("the top bar shows the account name and its first letter to begin with", pg.inner_text("#wn") == "boss" and pg.inner_text("#who .av") == "B")
    pg.click("#sb"); ok("Settings has no Account page", pg.locator("#sn button[data-s=account]").count() == 0 and pg.locator("section[data-s=account]").count() == 0 and "Account" not in pg.inner_text("#sn")); pg.click("#sx")
    pg.click("#who"); ok("the account menu has Profile, Change password and Sign out", all(pg.is_visible(x) for x in ("#um-prof", "#um-pw", "#umo")) and pg.inner_text("#umn") == "boss" and pg.inner_text("#umr") == "admin")
    pg.click("#um-prof"); pg.wait_for_timeout(300)
    ok("Profile opens with the account name and role shown, and a display name that falls back to it", pg.is_visible("#pd") and pg.inner_text("#pd-name") == "boss" and pg.inner_text("#pd-role") == "admin" and pg.input_value("#pd-disp") == "" and pg.get_attribute("#pd-disp", "placeholder") == "boss" and not pg.is_visible("#pd-rm") and pg.is_visible("#pd-save") and not pg.is_visible("#pd-note"))
    pg.fill("#pd-disp", "The Boss"); pg.fill("#pd-mail", "nobody"); pg.click("#pd-save"); pg.wait_for_timeout(500)
    ok("a bad email is refused and nothing changes", "valid email" in pg.inner_text("#pd-msg") and pg.inner_text("#wn") == "boss" and me(pg)["display"] == "", pg.inner_text("#pd-msg"))
    pg.fill("#pd-mail", "boss@home.lan"); pg.click("#pd-save"); pg.wait_for_timeout(500)
    ok("saving changes the name shown at the top, and its letter, but not the account name", pg.inner_text("#pd-msg") == "Saved." and pg.inner_text("#wn") == "The Boss" and pg.inner_text("#who .av") == "T" and me(pg)["name"] == "boss" and me(pg)["email"] == "boss@home.lan")
    pg.set_input_files("#pd-file", str(NOTPIC)); pg.wait_for_timeout(800); ok("something that isn't a picture is turned down kindly", "doesn't look like a picture" in pg.inner_text("#pd-msg") and me(pg)["avatar"] == 0, pg.inner_text("#pd-msg"))
    pg.set_input_files("#pd-file", str(PIC)); pg.wait_for_timeout(1500)
    sz = pg.evaluate("(() => { const i = document.querySelector('#who .av img'); return i && i.complete ? [i.naturalWidth, i.naturalHeight] : null })()")
    ok("a picture is uploaded, cut to a 256-pixel square, and replaces the letter at the top and in the dialog", pg.inner_text("#pd-msg") == "Picture saved." and sz == [256, 256] and pg.locator("#pd-av img").count() == 1 and pg.is_visible("#pd-rm") and me(pg)["avatar"] > 0, (pg.inner_text("#pd-msg"), sz))
    r = pg.evaluate("fetch('/api/avatar/boss').then(async r => [r.status, r.headers.get('content-type'), (await r.arrayBuffer()).byteLength])")
    ok("the stored picture is small and served as an image", r[0] == 200 and r[1] in ("image/webp", "image/png") and 0 < r[2] < 100_000, r)
    pg.screenshot(path="/tmp/profile_dialog.png"); pg.click("#pd-x"); pg.click("#who"); pg.screenshot(path="/tmp/profile_menu.png")
    ok("the menu shows the picture and the display name too", pg.locator("#um-who .av img").count() == 1 and pg.inner_text("#umn") == "The Boss"); pg.keyboard.press("Escape")
    pg.reload(); pg.wait_for_timeout(1500); ok("it is all still there after a reload", pg.inner_text("#wn") == "The Boss" and pg.locator("#who .av img").count() == 1)
    pg.click("#who"); pg.click("#um-prof"); pg.wait_for_timeout(300); pg.click("#pd-rm"); pg.wait_for_timeout(600)
    ok("removing the picture brings the letter back", pg.locator("#who .av img").count() == 0 and pg.inner_text("#who .av") == "T" and not pg.is_visible("#pd-rm") and me(pg)["avatar"] == 0); pg.click("#pd-x")
    pg.click("#sb"); pg.click("#sn button[data-s=users]"); pg.wait_for_timeout(700)
    ok("an admin sees display names in the list of users", "The Boss" in pg.locator('#ulist .ur[data-n="boss"]').inner_text() and pg.locator('#ulist .ur[data-n="boss"] select').count() == 1, pg.locator('#ulist .ur[data-n="boss"]').inner_text()); pg.click("#sx")

    # the password
    pg.click("#who"); pg.click("#um-pw"); pg.wait_for_timeout(300); ok("Change password opens its own dialog", pg.is_visible("#pw") and pg.is_visible("#pc") and pg.is_visible("#pn"))
    pg.fill("#pc", "wrong-one"); pg.fill("#pn", "brand-new-pass"); pg.click("#pf .pri"); pg.wait_for_timeout(600); ok("a wrong current password is refused", "wrong" in pg.inner_text("#perr").lower(), pg.inner_text("#perr"))
    pg.fill("#pc", "secret123"); pg.fill("#pn", "brand-new-pass"); pg.click("#pf .pri"); pg.wait_for_timeout(800)
    ok("the right one changes it, and the dialog says so", pg.inner_text("#perr") == "Password changed." and pg.input_value("#pc") == "", pg.inner_text("#perr")); pg.click("#pw-x")
    c2, p2 = fresh(); signin(p2, "boss", "brand-new-pass"); ok("and the new password signs in, with the profile intact", p2.inner_text("#wn") == "The Boss"); c2.close()

    # a viewer: the same menu, only for themselves
    pg.evaluate("fetch('/api/users', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name: 'vic', password: 'password1', role: 'viewer'})})"); pg.wait_for_timeout(300)
    c3, p3 = fresh(); signin(p3, "vic", "password1"); p3.click("#who"); p3.click("#um-prof"); p3.wait_for_timeout(300); p3.fill("#pd-disp", "Vic V."); p3.click("#pd-save"); p3.wait_for_timeout(500)
    ok("a viewer edits their own profile too", p3.inner_text("#wn") == "Vic V." and me(p3)["role"] == "viewer"); p3.click("#pd-x")
    ok("and has no way into anyone else's", p3.evaluate("fetch('/api/avatar/boss').then(r => r.status)") == 403)
    p3.click("#who"); p3.click("#umo"); p3.wait_for_timeout(800); ok("Sign out still signs out", p3.is_visible("#splash") and me(p3) is None)
    ok("the page ran without script errors", not errs, errs)
    b.close()
finally:
  srv.terminate()
print(f"{res[0]}/{res[0] + res[1]} passed"); sys.exit(1 if res[1] else 0)
