"""Browser test for Settings > Backup: the automatic backup settings, the Backups window (snapshots on the server and copies on a share), download, delete and restore.
The share is a real FTP server (pyftpdlib) run by this script. Needs Playwright with Chromium. Run: python3 Tests/ui_backup.py"""
import logging, os, shutil, subprocess, sys, tempfile, threading, time, zipfile
from pathlib import Path
from playwright.sync_api import sync_playwright
HERE = Path(__file__).resolve().parent; DATA = tempfile.mkdtemp(); PORT = 5075; U = f"http://127.0.0.1:{PORT}/"
env = {**os.environ, "DATA_DIR": DATA, "PYTHONPATH": str(HERE / "stub"), "UI_USER": "boss", "UI_PASSWORD": "secret123", "SSH_USER": "x"}
srv = subprocess.Popen([sys.executable, str(HERE / "serve_sim.py"), str(PORT)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(3)
res = [0, 0]
def ok(label, cond, extra=""):
    res[0 if cond else 1] += 1
    if not cond: print(f"  FAIL {label}   {extra}")
try:
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import ThreadedFTPServer
    logging.disable(logging.CRITICAL)
except ImportError:
    print("needs pyftpdlib for the share part"); sys.exit(1)
home = tempfile.mkdtemp(); auth = DummyAuthorizer(); auth.add_user("bk", "PW-ftp", home, perm="elradfmwMT")
ftp = ThreadedFTPServer(("127.0.0.1", 0), type("H", (FTPHandler,), {"authorizer": auth, "passive_ports": range(52300, 52400), "auth_failed_timeout": 0})); threading.Thread(target=lambda: ftp.serve_forever(handle_exit=False), daemon=True).start(); FTP_PORT = ftp.address[1]
api = lambda pg, m, u, b=None: pg.evaluate("async ([m, u, b]) => (await fetch(u, {method: m, headers: {'Content-Type': 'application/json'}, body: b && JSON.stringify(b)})).status", [m, u, b])
rows = lambda pg: pg.evaluate("[...document.querySelectorAll('#bd .bkr')].map(r => r.querySelector('.tag').textContent)")
try:
  with sync_playwright() as p:
    b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); errs = []
    ctx.route("**/chart.umd.min.js", lambda r: r.abort()); ctx.route("https://cdn.jsdelivr.net/**", lambda r: r.abort())
    pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.goto(U); pg.wait_for_timeout(900)
    pg.fill("#lu", "boss"); pg.fill("#lp", "secret123"); pg.click("#lf .pri"); pg.wait_for_timeout(1500)
    api(pg, "POST", "/api/devices", {"name": "Office AP", "host": "192.168.1.20"}); api(pg, "POST", "/api/servers", {"name": "NAS", "host": "10.0.0.2", "type": "server"}); pg.wait_for_timeout(2500); pg.reload(); pg.wait_for_timeout(1500)
    openpage = lambda: (pg.click("#sb"), pg.click("#sn button[data-s=backup]"), pg.wait_for_timeout(700))
    openpage()
    v = lambda sel: pg.input_value(sel)
    ok("the defaults for this server: every 2 weeks on Sunday at 03:00, kept for 1 year, on", (pg.is_checked("#ab-l-on"), v("#ab-l-freq"), v("#ab-l-wd"), v("#ab-l-at"), v("#ab-l-km"), v("#ab-l-kn"), v("#ab-l-ku")) == (True, "biweekly", "6", "03:00", "age", "1", "years"), (v("#ab-l-freq"), v("#ab-l-km"), v("#ab-l-kn")))
    ok("the defaults for the share: every week, kept forever, off", (pg.is_checked("#ab-n-on"), v("#ab-n-freq"), v("#ab-n-km"), v("#ab-n-proto")) == (False, "weekly", "forever", "smb"), (v("#ab-n-freq"), v("#ab-n-km")))
    ok("it says when the next one is (in server time) and that there isn't one yet", "Next:" in pg.inner_text("#ab-l-st") and "No backup yet" in pg.inner_text("#ab-l-st") and "server time" in pg.inner_text("#ab-l-st"), pg.inner_text("#ab-l-st"))
    ok("a retention of 1 year reads as singular", pg.inner_text("#ab-l-ku option[value=years]") == "year" and pg.inner_text("#ab-l-ku option[value=days]") == "day", pg.inner_text("#ab-l-ku"))
    ok("weekday shows for every-2-weeks, day-of-month doesn't", pg.is_visible("#ab-l-wd") and not pg.is_visible("#ab-l-day"))
    pg.select_option("#ab-l-freq", "monthly"); ok("monthly shows the day of the month instead", pg.is_visible("#ab-l-day") and not pg.is_visible("#ab-l-wd"))
    pg.select_option("#ab-l-freq", "daily"); ok("daily shows neither", not pg.is_visible("#ab-l-day") and not pg.is_visible("#ab-l-wd"))
    pg.select_option("#ab-l-freq", "weekly"); pg.select_option("#ab-l-km", "count"); pg.fill("#ab-l-kn", "3"); ok("'only the latest' shows a number and 'backups'", pg.is_visible("#ab-l-kn") and pg.is_visible("#ab-l-kc") and not pg.is_visible("#ab-l-ka"))
    pg.click("#ab-l-save"); pg.wait_for_timeout(700)
    ok("saving works and is remembered", "Saved" in pg.inner_text("#ab-l-msg") and api(pg, "GET", "/api/autobackup") == 200, pg.inner_text("#ab-l-msg"))
    pg.click("#sx"); openpage(); ok("after reopening the page, the saved schedule is there", (v("#ab-l-freq"), v("#ab-l-km"), v("#ab-l-kn")) == ("weekly", "count", "3"), (v("#ab-l-freq"), v("#ab-l-km"), v("#ab-l-kn")))
    pg.select_option("#ab-l-freq", "biweekly"); pg.select_option("#ab-l-km", "age"); pg.fill("#ab-l-kn", "1"); pg.select_option("#ab-l-ku", "years"); pg.click("#ab-l-save"); pg.wait_for_timeout(600)

    print("-- the share's form")
    ok("SMB shows share and domain, not the certificate option", pg.is_visible("#ab-n-share") and pg.is_visible("#ab-n-domain") and not pg.is_visible("#ab-n-verify"))
    pg.select_option("#ab-n-proto", "ftps"); ok("FTPS shows the certificate option, not the share", pg.is_visible("#ab-n-verify") and not pg.is_visible("#ab-n-share"))
    pg.select_option("#ab-n-proto", "ftp"); ok("FTP shows neither", not pg.is_visible("#ab-n-verify") and not pg.is_visible("#ab-n-share") and pg.get_attribute("#ab-n-port", "placeholder") == "21")
    pg.fill("#ab-n-host", "127.0.0.1"); pg.fill("#ab-n-port", str(FTP_PORT)); pg.fill("#ab-n-folder", "backups/beacon"); pg.fill("#ab-n-user", "bk"); pg.fill("#ab-n-pw", "wrong")
    pg.click("#ab-n-test"); pg.wait_for_timeout(1500); ok("a wrong password is said in words", "user name or password" in pg.inner_text("#ab-n-msg"), pg.inner_text("#ab-n-msg"))
    pg.fill("#ab-n-pw", "PW-ftp"); pg.click("#ab-n-test"); pg.wait_for_timeout(1800); ok("testing works with the right one", "Connected" in pg.inner_text("#ab-n-msg") and "Nothing there yet" in pg.inner_text("#ab-n-msg"), pg.inner_text("#ab-n-msg"))
    pg.check("#ab-n-on"); pg.click("#ab-n-save"); pg.wait_for_timeout(900)
    ok("saving the share works, and the password isn't sent back", "Saved" in pg.inner_text("#ab-n-msg") and pg.get_attribute("#ab-n-pw", "placeholder") == "(saved)" and v("#ab-n-pw") == "", (pg.inner_text("#ab-n-msg"), pg.get_attribute("#ab-n-pw", "placeholder")))
    ok("and it says when the first one will be", "Next:" in pg.inner_text("#ab-n-st"), pg.inner_text("#ab-n-st"))

    print("-- the Backups window")
    pg.click("#bd-open"); pg.wait_for_timeout(900)
    ok("it opens on this server, with nothing in it yet and when the next one is", pg.is_visible("#bd") and "No backups on this server yet" in pg.inner_text("#bd-body") and "Automatic: every other Sunday at 03:00, kept for 1 year" in pg.inner_text("#bd-foot"), pg.inner_text("#bd-foot"))
    pg.click("#bd-now"); pg.wait_for_timeout(1200)
    ok("Back up now adds a manual backup to the list, with what is in it", rows(pg) == ["Manual"] and "1 device" in pg.inner_text("#bd .bkr") and "1 server" in pg.inner_text("#bd .bkr") and "Today" in pg.inner_text("#bd .bkr"), pg.inner_text("#bd-body"))
    with pg.expect_download() as dl: pg.click("#bd .bkr button[data-a=dl]")
    ok("Download gives that backup as a zip", zipfile.is_zipfile(dl.value.path()) and dl.value.suggested_filename.startswith("manual-"), dl.value.suggested_filename)
    pg.click("#bd-now"); pg.wait_for_timeout(1500); ok("a second one is a second row", len(rows(pg)) == 2)
    pg.click("#bd .bkr:last-child button[data-a=rm]"); ok("Delete asks first", pg.inner_text("#bd .bkr:last-child button[data-a=rm]") == "Sure?" and len(rows(pg)) == 2)
    pg.click("#bd .bkr:last-child button[data-a=rm]"); pg.wait_for_timeout(900); ok("and the second press deletes it", len(rows(pg)) == 1)
    api(pg, "DELETE", "/api/devices/Office AP"); pg.click("#bd .bkr button[data-a=rs]"); pg.wait_for_timeout(800)
    ok("Restore shows what is inside and asks to confirm, with Back", pg.is_visible("#bd-go") and "Restore from" in pg.inner_text("#bd-body") and "Network devices" in pg.inner_text("#bd-body") and "replaces" in pg.inner_text("#bd-body") and "current settings is saved first" in pg.inner_text("#bd-body"), pg.inner_text("#bd-body")[:200])
    pg.click("#bd-back"); pg.wait_for_timeout(600); ok("Back returns to the list", len(rows(pg)) == 1)
    pg.click("#bd .bkr button[data-a=rs]"); pg.wait_for_timeout(800); pg.click("#bd-go"); pg.wait_for_timeout(5500)
    ok("restoring reloads the page and the admin is still signed in", pg.is_visible("#tabs"))
    ok("the device deleted since is back", "Office AP" in pg.evaluate("fetch('/api/data?minutes=15').then(r => r.json()).then(d => d.devices.map(x => x.name))"))
    openpage(); pg.click("#bd-open"); pg.wait_for_timeout(900); ok("the copy made before the restore is in the list", "Before a restore" in rows(pg), rows(pg))
    pg.click("#bd-x"); pg.wait_for_timeout(300)
    ok("the restore kept the share's details but switched its automatic backups off", not pg.is_checked("#ab-n-on") and v("#ab-n-host") == "127.0.0.1" and v("#ab-n-folder") == "backups/beacon" and pg.get_attribute("#ab-n-pw", "placeholder") == "(saved)", (pg.is_checked("#ab-n-on"), v("#ab-n-host")))
    pg.check("#ab-n-on"); pg.click("#ab-n-save"); pg.wait_for_timeout(900); ok("and they can be switched back on", "Saved" in pg.inner_text("#ab-n-msg") and "Next:" in pg.inner_text("#ab-n-st"), pg.inner_text("#ab-n-msg"))

    print("-- the share in the window")
    pg.click("#bd-open"); pg.wait_for_timeout(700); pg.click("#bd .seg button[data-src=net]"); pg.wait_for_timeout(1500)
    ok("the share tab is empty at first, with the share's schedule in the footer", "No backups on the share yet" in pg.inner_text("#bd-body") and "every Sunday at 03:30, kept forever" in pg.inner_text("#bd-foot") and pg.inner_text("#bd-now") == "Back up to the share now", (pg.inner_text("#bd-body"), pg.inner_text("#bd-foot")))
    pg.click("#bd-now"); pg.wait_for_timeout(2500); ok("Back up to the share now sends one, and it is on the share", rows(pg) == ["Manual"] and len([f for f in os.listdir(os.path.join(home, "backups", "beacon")) if f.endswith(".zip")]) == 1, (rows(pg), pg.inner_text("#bd-msg")))
    with pg.expect_download() as dl: pg.click("#bd .bkr button[data-a=dl]")
    ok("it can be downloaded from the share", zipfile.is_zipfile(dl.value.path()), dl.value.suggested_filename)
    pg.click("#bd .bkr button[data-a=rs]"); pg.wait_for_timeout(1500); ok("and previewed for a restore", "Restore from" in pg.inner_text("#bd-body") and "Network devices" in pg.inner_text("#bd-body")); pg.click("#bd-back"); pg.wait_for_timeout(1200)
    pg.click("#bd .bkr button[data-a=rm]"); pg.click("#bd .bkr button[data-a=rm]"); pg.wait_for_timeout(1500); ok("and deleted from the share", "No backups on the share yet" in pg.inner_text("#bd-body") and not [f for f in os.listdir(os.path.join(home, "backups", "beacon")) if f.endswith(".zip")])
    pg.click("#bd .seg button[data-src=local]"); pg.wait_for_timeout(900); ok("switching back shows this server's backups again", len(rows(pg)) >= 2)
    ok("no page errors", not errs, errs[:2])
    b.close()
finally:
    srv.terminate(); ftp.close_all(); shutil.rmtree(DATA, ignore_errors=True)
print(f"\nbackup UI: {res[0]} passed, {res[1]} failed"); sys.exit(1 if res[1] else 0)
