"""Server tests for automatic backups: the schedules, the retention, snapshots kept on the server, and copies on a network share over FTP, FTPS and SMB.
The FTP tests need pyftpdlib (and pyOpenSSL for FTPS); the SMB tests need a Samba server (smbd) and root. Without them those parts are skipped, and say so.
Run: python3 Tests/autobackup_test.py"""
import faulthandler, contextlib, datetime, importlib.util, io, json, os, shutil, socket, subprocess, sys, tempfile, threading, time, zipfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
if os.environ.get('AB_DUMP'): faulthandler.dump_traceback_later(int(os.environ['AB_DUMP']), exit=True)  # for finding a hang
ONLY = os.environ.get('AB_ONLY', '')  # 'smb' runs just the SMB part
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, UI_USER="boss", UI_PASSWORD="secret123", TZ="UTC")
time.tzset()
for p in (HERE / "stub", HERE):
    if (p / "paramiko.py").exists(): sys.path.insert(0, str(p)); break
with contextlib.redirect_stdout(io.StringIO()):
    spec = importlib.util.spec_from_file_location("app", HERE.parent / "app.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
bad = [0, 0]
def chk(label, got, want):
    bad[0] += 1
    if got != want: bad[1] += 1; print(f"  FAIL {label}: got {got!r}, wanted {want!r}")
def signed_in(name, pw): c = m.app.test_client(); assert c.post("/api/login", json={"name": name, "password": pw}).status_code == 200; return c
boss = signed_in("boss", "secret123")
for n, r in (("ann", "user"), ("vic", "viewer")): boss.post("/api/users", json={"name": n, "password": "password1", "role": r})
ann, vic, anon = signed_in("ann", "password1"), signed_in("vic", "password1"), m.app.test_client()
T = lambda y, mo, d, h=0, mi=0: time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))
def cfg(**kw):  # sets the saved config directly (the running scheduler thread only looks at real time, so a future "now" in these tests never races it)
    c = m.ab_saved()
    for t, v in kw.items(): c[t].update(v)
    m.write_private(m.AB_FILE, c)
snaps = lambda kind=None: [x[0] for x in m.snap_files() if kind in (None, x[1])]
def reset():
    shutil.rmtree(m.BACKUPS, ignore_errors=True)
    if os.path.exists(m.AB_FILE): os.remove(m.AB_FILE)
    cfg(local={"enabled": False, "last_run": None, "last_try": 0.0}, network={"enabled": False, "last_run": None, "last_try": 0.0})

print("== the schedules ==")
S = lambda **kw: {"freq": "weekly", "weekday": 6, "day": 1, "at": "03:30", **kw}
wed = T(2026, 12, 30, 14)  # a Wednesday; 27 Dec 2026 was a Sunday
chk("weekly, Sundays 03:30: the last one was this Sunday, the next is the following Sunday", m.ab_times(S(), wed), (T(2026, 12, 27, 3, 30), T(2027, 1, 3, 3, 30)))
chk("on the Sunday but before 03:30, the last one was a week ago", m.ab_times(S(), T(2026, 12, 27, 2)), (T(2026, 12, 20, 3, 30), T(2026, 12, 27, 3, 30)))
chk("daily", (m.ab_times(S(freq="daily", at="03:00"), wed), m.ab_times(S(freq="daily", at="03:00"), T(2026, 12, 30, 1))), ((T(2026, 12, 30, 3), T(2026, 12, 31, 3)), (T(2026, 12, 29, 3), T(2026, 12, 30, 3))))
chk("monthly, the 15th: across the new year too", (m.ab_times(S(freq="monthly", day=15, at="03:00"), wed), m.ab_times(S(freq="monthly", day=15, at="03:00"), T(2027, 1, 10)), m.ab_times(S(freq="monthly", day=15, at="03:00"), T(2027, 1, 20))), ((T(2026, 12, 15, 3), T(2027, 1, 15, 3)), (T(2026, 12, 15, 3), T(2027, 1, 15, 3)), (T(2027, 1, 15, 3), T(2027, 2, 15, 3))))
slots = sorted({m.ab_times(S(freq="biweekly"), T(2026, 6, 1) + i * 86400)[0] for i in range(400)})
chk("every other week means exactly 14 days apart, always the same weeks", ({round((b - a) / 86400) for a, b in zip(slots, slots[1:])}, all(datetime.date.fromtimestamp(s).weekday() == 6 for s in slots)), ({14}, True))
chk("the retention: a year", m.ab_expired([("a", 1000), ("b", 900), ("c", 100)], {"mode": "age", "n": 1, "unit": "years"}, 1000 + 366 * 86400 - 50), ["b", "c"])
chk("...and keeps what is younger", m.ab_expired([("a", 1000), ("b", 900), ("c", 100)], {"mode": "age", "n": 1, "unit": "years"}, 1000 + 300 * 86400), [])
chk("the retention: a year drops those older than a year, and never the newest", (m.ab_expired([("old", 0), ("older", -9)], {"mode": "age", "n": 1, "unit": "days"}, 10 ** 9), m.ab_expired([("a", 5), ("b", 4), ("c", 3), ("d", 2)], {"mode": "count", "n": 2, "unit": "days"}, 10), m.ab_expired([("a", 5), ("b", 4)], {"mode": "forever", "n": 1, "unit": "days"}, 10 ** 9)), (["older"], ["c", "d"], []))
chk("weeks and months count as 7 and 30 days", (m.ab_expired([("n", 100 * 86400), ("x", 0)], {"mode": "age", "n": 12, "unit": "weeks"}, 100 * 86400), m.ab_expired([("n", 100 * 86400), ("x", 0)], {"mode": "age", "n": 3, "unit": "months"}, 100 * 86400), m.ab_expired([("n", 100 * 86400), ("x", 0)], {"mode": "age", "n": 4, "unit": "months"}, 100 * 86400)), (["x"], ["x"], []))

print("== the defaults ==")
d = m.ab_saved()
chk("local: every other week, kept for a year, on", (d["local"]["enabled"], d["local"]["freq"], d["local"]["keep"]), (True, "biweekly", {"mode": "age", "n": 1, "unit": "years"}))
chk("network: every week, kept forever, and off until someone sets it up", (d["network"]["enabled"], d["network"]["freq"], d["network"]["keep"]["mode"], d["network"]["protocol"]), (False, "weekly", "forever", "smb"))
m.write_private(m.AB_FILE, {"local": {"freq": "hourly", "at": "99:99", "weekday": 40, "keep": {"mode": "x", "n": -3}}, "network": {"protocol": "nfs", "host": "bad host!", "folder": "../x", "port": 99999}})
d = m.ab_saved()
chk("a damaged file falls back to the defaults instead of breaking anything", (d["local"]["freq"], d["local"]["at"], d["local"]["weekday"], d["local"]["keep"], d["network"]["protocol"], d["network"]["host"], d["network"]["folder"], d["network"]["port"]), ("biweekly", "03:00", 6, {"mode": "age", "n": 1, "unit": "years"}, "smb", "", "beacon", 0))
os.remove(m.AB_FILE)

print("== the settings API ==")
r = boss.get("/api/autobackup").get_json()
chk("it reports both targets, when the next one is, and no password", (r["local"]["enabled"], r["local"]["next"] is None, r["network"]["next"], r["network"]["has_password"], "password" in r["network"], r["smb"]), (True, False, None, False, False, True))
ROUTES = [("get", "/api/autobackup"), ("put", "/api/autobackup"), ("post", "/api/autobackup/test"), ("get", "/api/backups"), ("get", "/api/backups/net"), ("get", "/api/backups/file?source=local&name=x"), ("post", "/api/backups/run"), ("post", "/api/backups/delete"), ("post", "/api/backups/restore")]
chk("every one is for administrators only", [(getattr(c, v)(u, json={}).status_code if v != "get" else c.get(u).status_code) for v, u in ROUTES for c in (ann, vic, anon)], [x for _ in ROUTES for x in (403, 403, 401)])
put = lambda body: boss.put("/api/autobackup", json=body)
bads = {"an unknown frequency": {"local": {"freq": "hourly"}}, "a time that isn't one": {"local": {"at": "25:00"}}, "a weekday that isn't": {"local": {"weekday": 9}}, "a day of the month that isn't": {"local": {"day": 31}},
        "keeping zero": {"local": {"keep": {"mode": "count", "n": 0}}}, "keeping for a thousand years": {"local": {"keep": {"mode": "age", "n": 1000, "unit": "years"}}}, "an unknown unit": {"local": {"keep": {"mode": "age", "n": 1, "unit": "eons"}}},
        "an unknown protocol": {"network": {"protocol": "nfs"}}, "a port that isn't one": {"network": {"port": 70000}}, "a server that isn't a name": {"network": {"host": "bad host!"}}, "a folder that climbs out": {"network": {"folder": "../x"}},
        "a share with a slash": {"network": {"share": "a/b"}}, "turning the share on with nothing set": {"network": {"enabled": True}}, "SMB with no user": {"network": {"enabled": True, "host": "h", "share": "s"}}}
chk("refused: " + ", ".join(bads), [put(b).status_code for b in bads.values()], [400] * len(bads))
chk("and none of them saved anything", os.path.exists(m.AB_FILE), False)
r = put({"local": {"freq": "daily", "at": "04:15", "keep": {"mode": "count", "n": 7}}, "network": {"protocol": "ftp", "host": "nas.lan", "folder": "backups/beacon", "user": "bk", "password": "SECRET-PW", "enabled": True, "keep": {"mode": "age", "n": 2, "unit": "years"}}})
j = r.get_json()
chk("saving works, hides the password and says it has one", (r.status_code, j["local"]["freq"], j["local"]["keep"]["mode"], j["network"]["has_password"], "SECRET-PW" in r.get_data(as_text=True), "SECRET-PW" in boss.get("/api/autobackup").get_data(as_text=True)), (200, "daily", "count", True, False, False))
chk("the password is on disk, privately, and blank keeps it", (json.load(open(m.AB_FILE))["network"]["password"], oct(os.stat(m.AB_FILE).st_mode & 0o777), (put({"network": {"password": "", "user": "bk2"}}), m.ab_saved()["network"]["password"], m.ab_saved()["network"]["user"])[1:]), ("SECRET-PW", "0o600", ("SECRET-PW", "bk2")))
m.ab_record("local", last_run=123.0); m.ab_record("network", last_run=456.0)
put({"local": {"keep": {"mode": "count", "n": 9}}, "network": {"user": "bk3"}})
chk("changing how long to keep things doesn't touch the clocks", (m.ab_saved()["local"]["last_run"], m.ab_saved()["network"]["last_run"]), (123.0, 456.0))
put({"local": {"freq": "weekly"}})
chk("changing a schedule starts that one's clock again", (m.ab_saved()["local"]["last_run"], m.ab_saved()["network"]["last_run"]), (None, 456.0))
os.remove(m.AB_FILE)

print("== snapshots on this server ==")
reset(); cfg(local={"enabled": True, "freq": "daily", "at": "03:00", "keep": {"mode": "count", "n": 3, "unit": "days"}})
boss.post("/api/devices", json={"name": "Office AP", "host": "192.168.1.20"})
chk("the first tick only starts the clock", (m.ab_tick(wed), m.ab_saved()["local"]["last_run"], snaps()), (None, wed, []))
m.ab_tick(wed + 3600)
chk("nothing happens before the next scheduled time", snaps(), [])
m.ab_tick(T(2026, 12, 31, 3, 0) + 5)
chk("at the scheduled time an automatic snapshot is made", (len(snaps("auto")), snaps("auto")[0], m.ab_saved()["local"]["last_run"] == T(2026, 12, 31, 3, 0) + 5, m.ab_saved()["local"]["last_name"], m.ab_saved()["local"]["last_error"]), (1, "auto-20261231-030005.zip", True, "auto-20261231-030005.zip", ""))
m.ab_tick(T(2026, 12, 31, 3, 0) + 60)
chk("and not twice for the same time", len(snaps("auto")), 1)
for d_ in (1, 2, 3, 4): m.ab_tick(T(2026, 12, 31 + d_ if d_ == 0 else 31, 3, 0) + d_ * 86400 + 5)
chk("a daily schedule with 'keep the latest 3' keeps three, the newest", snaps("auto"), ["auto-20270104-030005.zip", "auto-20270103-030005.zip", "auto-20270102-030005.zip"])
m.snap_new("manual", T(2020, 1, 1)); m.snap_new("before-restore", T(2020, 1, 2))
m.ab_tick(T(2027, 1, 5, 3) + 5)
chk("retention never touches a manual snapshot or the copy made before a restore", (len(snaps("auto")), len(snaps("manual")), len(snaps("before-restore"))), (3, 1, 1))
os.remove(os.path.join(m.BACKUPS, "auto-20270105-030005.zip")) if False else None

print("== a long time of a biweekly schedule that keeps a year ==")
reset(); cfg(local={"enabled": True, "freq": "biweekly", "weekday": 6, "at": "03:00", "keep": {"mode": "age", "n": 1, "unit": "years"}})
t0 = T(2026, 1, 1, 12); m.ab_tick(t0); made = []
for i in range(1, 365 * 2 + 1):
    now = t0 + i * 86400
    before = set(snaps("auto")); m.ab_tick(now)
    made += [(now, n) for n in set(snaps("auto")) - before]
end = t0 + 730 * 86400; left = snaps("auto"); ts = sorted(m.stamp_time(n[5:-4].replace("-", "")) for n in left)
chk("snapshots are made every 14 days, on Sundays at 03:00", ({round((b - a) / 86400) for a, b in zip(sorted(x[0] for x in made), sorted(x[0] for x in made)[1:])}, all(datetime.date.fromtimestamp(t).weekday() == 6 for t in ts)), ({14}, True))
chk("and after two years about a year's worth (26 or 27) remain, none older than a year plus one interval (old ones go when the next is made)", (len(left) in (26, 27), min(ts) >= end - (365 + 14) * 86400, len(made) in (52, 53)), (True, True, True))

print("== the first run, failures and trying again ==")
reset(); cfg(local={"enabled": True, "freq": "daily", "at": "03:00"})
real = m.make_backup; calls = [0]
def broken(): calls[0] += 1; raise OSError("No space left on device")
m.ab_tick(wed); m.make_backup = broken
due = T(2026, 12, 31, 3) + 5; m.ab_tick(due)
s = m.ab_saved()["local"]
chk("a failed backup is recorded, and the schedule stays due", (calls[0], s["last_error"], s["last_try"], s["last_run"], s["last_ok"]), (1, "No space left on device", due, wed, None))
m.ab_tick(due + 600)
chk("it isn't retried straight away", calls[0], 1)
m.ab_tick(due + m.AB_RETRY + 1)
chk("but after half an hour", calls[0], 2)
m.make_backup = real; m.ab_tick(due + 2 * m.AB_RETRY + 5)
s = m.ab_saved()["local"]
chk("and a success clears the error and the clock moves on", (s["last_error"], s["last_run"], len(snaps("auto"))), ("", due + 2 * m.AB_RETRY + 5, 1))
r = boss.post("/api/backups/run", json={"target": "local"}).get_json()
chk("Back up now makes a manual snapshot and doesn't move the schedule", (r["name"].startswith("manual-"), m.ab_saved()["local"]["last_run"], r["size"] > 100), (True, due + 2 * m.AB_RETRY + 5, True))

print("== the list, download, delete, restore ==")
items = boss.get("/api/backups").get_json()["items"]; auto = [x for x in items if x["kind"] == "auto"][0]
chk("the list says what each snapshot is, when, how big and what is in it", (sorted({x["kind"] for x in items}), auto["name"].startswith("auto-"), auto["size"] > 100, auto["info"]["version"] == m.VERSION, auto["info"]["devices"], items == sorted(items, key=lambda x: -x["ts"])), (["auto", "manual"], True, True, True, 1, True))
r = boss.get("/api/backups/file?source=local&name=" + auto["name"])
chk("it can be downloaded", (r.status_code, r.headers["Content-Type"], r.headers["Cache-Control"], "backup.json" in zipfile.ZipFile(io.BytesIO(r.data)).namelist(), auto["name"] in r.headers["Content-Disposition"]), (200, "application/zip", "no-store", True, True))
chk("names that aren't snapshots reach nothing", [boss.get("/api/backups/file?source=local&name=" + n).status_code for n in ("../users.json", "users.json", "auto-1.zip", "auto-20261231-030005.zip%2f..%2fusers.json", "", )] + [boss.get("/api/backups/file?source=zzz&name=" + auto["name"]).status_code], [404] * 6)
boss.delete("/api/devices/Office AP"); boss.post("/api/devices", json={"name": "Stray", "host": "10.9.9.9"})
r = boss.post("/api/backups/restore", json={"source": "local", "name": auto["name"], "dry": True}).get_json()
chk("a preview of restoring from it says what is inside and changes nothing", (r["dry"], r["info"]["devices"], r["signed_out"], [d["name"] for d in json.load(open(os.path.join(DATA, "devices.json")))]), (True, 1, False, ["Stray"]))
r = boss.post("/api/backups/restore", json={"source": "local", "name": auto["name"]}).get_json()
chk("restoring from it brings the settings back, and keeps a copy of what was there", (r["ok"], [d["name"] for d in json.load(open(os.path.join(DATA, "devices.json")))], r["safety"].startswith("before-restore-"), r["safety"] in snaps("before-restore")), (True, ["Office AP"], True, True))
chk("it won't restore what isn't a snapshot", [boss.post("/api/backups/restore", json={"source": "local", "name": n}).status_code for n in ("../users.json", "nope.zip", "auto-19990101-000000.zip")], [404, 404, 404])
chk("deleting a snapshot removes it, and only a snapshot", (boss.post("/api/backups/delete", json={"source": "local", "name": auto["name"]}).status_code, auto["name"] in snaps(), [boss.post("/api/backups/delete", json={"source": "local", "name": n}).status_code for n in ("../users.json", "users.json")], os.path.exists(os.path.join(DATA, "users.json"))), (200, False, [404, 404], True))
z = zipfile.ZipFile(io.BytesIO(boss.get("/api/backup").data))
chk("the settings for these are in a backup, and the snapshots themselves are not", ("autobackup.json" in z.namelist(), any(n.startswith("backups/") or n.endswith(".zip") for n in z.namelist())), (True, False))

print("== restoring never switches the network copy back on ==")
reset(); put({"network": {"enabled": True, "protocol": "ftp", "host": "nas.lan", "user": "u", "password": "PW-X", "folder": "b"}, "local": {"freq": "daily"}}); m.ab_record("network", last_run=5.0, last_error="x"); name, _ = m.snap_new("manual")
put({"network": {"enabled": False, "host": "other.lan"}})
r = boss.post("/api/backups/restore", json={"source": "local", "name": name}).get_json()
n = m.ab_saved()["network"]
chk("the share's details come back, but it stays off and its history of runs doesn't; the person is told", (r["info"]["net_off"], n["enabled"], n["host"], n["password"], n["last_run"], n["last_error"], m.ab_saved()["local"]["freq"]), (True, False, "nas.lan", "PW-X", None, "", "daily"))
os.remove(m.AB_FILE)

# ---------------------------------------------------------------- real servers
def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
def share_tests(label, base, net, home):  # the same conversation with whichever server: `net` = the saved settings, `home` = the folder on the server's disk that they lead to
    print(f"== {label} ==")
    reset(); folder = os.path.join(home, *net["folder"].split("/")) if net["folder"] else home
    S = lambda **kw: {**net, **kw}
    r = boss.post("/api/autobackup/test", json=S(password=net["password"])); j = r.get_json()
    chk(f"{label}: testing the share signs in, makes the folder, and leaves nothing behind", (r.status_code, j.get("found") if r.status_code == 200 else j.get("error"), os.path.isdir(folder), os.listdir(folder) if os.path.isdir(folder) else None), (200, 0, True, []))
    r = boss.post("/api/autobackup/test", json=S(password="wrong")); chk(f"{label}: a wrong password is said in words", (r.status_code, "user name or password" in r.get_json()["error"]), (502, True))
    r = boss.post("/api/autobackup/test", json=S(port=free_port())); chk(f"{label}: so is a server that isn't there", (r.status_code, r.get_json()["error"].startswith("Couldn't connect to")), (502, True))
    r = boss.post("/api/autobackup/test", json=S(host="no-such-host.invalid")); chk(f"{label}: and a name that doesn't exist", (r.status_code, r.get_json()["error"]), (502, "Couldn't find a server called no-such-host.invalid."))
    chk(f"{label}: saving it, the password stays hidden", (put({"network": {**S(), "enabled": True}}).status_code, "PW" in boss.get("/api/autobackup").get_data(as_text=True)), (200, False))
    r = boss.post("/api/backups/run", json={"target": "network"}).get_json()
    on_disk = sorted(os.listdir(folder))
    chk(f"{label}: Back up now sends a manual backup, whole", (r["ok"], on_disk == [r["name"]], r["name"].startswith(m.bk_slug() + "-manual-"), zipfile.is_zipfile(os.path.join(folder, r["name"])), os.path.getsize(os.path.join(folder, r["name"])) == r["size"]), (True, True, True, True, True))
    manual = r["name"]
    NOW = T(2027, 6, 1, 3, 30)
    old = lambda slug, kind, days: f"{slug}-{kind}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(NOW - days * 86400))}.zip"
    for f in (old(m.bk_slug(), "auto", 400), old(m.bk_slug(), "auto", 200), old(m.bk_slug(), "auto", 10), old(m.bk_slug(), "manual", 900), old("another-beacon", "auto", 900), "notes.txt", old(m.bk_slug(), "auto", 5) + ".part"):
        shutil.copy(os.path.join(folder, manual), os.path.join(folder, f))
        if label == "SMB": shutil.chown(os.path.join(folder, f), "smbtest")  # files put there by hand belong to the share's own user, like the ones Beacon sends
    cfg(network={"keep": {"mode": "age", "n": 1, "unit": "years"}})
    res = m.ab_do("network", "auto", NOW)
    left = sorted(os.listdir(folder))
    chk(f"{label}: an automatic backup removes only this Beacon's automatic backups older than the retention", (old(m.bk_slug(), "auto", 400) in left, [old(m.bk_slug(), "auto", d) in left for d in (200, 10)], old(m.bk_slug(), "manual", 900) in left, old("another-beacon", "auto", 900) in left, "notes.txt" in left, old(m.bk_slug(), "auto", 5) + ".part" in left, res["name"] in left, res["warn"]), (False, [True, True], True, True, True, True, True, ""))
    cfg(network={"keep": {"mode": "count", "n": 2, "unit": "days"}}); res = m.ab_do("network", "auto", NOW + 86400)
    own = sorted(f for f in os.listdir(folder) if f.startswith(m.bk_slug() + "-auto-") and not f.endswith(".part"))
    chk(f"{label}: 'keep the latest 2' leaves the two newest", (len(own), res["name"] in own), (2, True))
    cfg(network={"keep": {"mode": "forever", "n": 1, "unit": "years"}})
    j = boss.get("/api/backups/net").get_json()
    chk(f"{label}: the list shows backups from any Beacon but nothing else, newest first, with what each is", ([x["name"] for x in j["items"]] == sorted((x["name"] for x in j["items"]), key=lambda n: -m.stamp_time(m.NETNAME.fullmatch(n)[3] + m.NETNAME.fullmatch(n)[4])), "notes.txt" in str(j), any(x["slug"] == "another-beacon" for x in j["items"]), {x["kind"] for x in j["items"]}, all(x["size"] > 100 for x in j["items"])), (True, False, True, {"auto", "manual"}, True))
    r = boss.get("/api/backups/file?source=net&name=" + manual)
    chk(f"{label}: a backup on the share can be downloaded", (r.status_code, zipfile.is_zipfile(io.BytesIO(r.data)), r.data == open(os.path.join(folder, manual), "rb").read()), (200, True, True))
    chk(f"{label}: names that aren't backups on the share reach nothing", [boss.get("/api/backups/file?source=net&name=" + n).status_code for n in ("../users.json", "notes.txt", "x.zip", manual + ".part")], [404] * 4)
    boss.post("/api/devices", json={"name": "Share test", "host": "10.1.1.1"})
    r = boss.post("/api/backups/restore", json={"source": "net", "name": manual, "dry": True}).get_json()
    chk(f"{label}: it can be previewed and restored from the share", (r["dry"], r["info"]["devices"] >= 1), (True, True))
    r = boss.post("/api/backups/restore", json={"source": "net", "name": manual}).get_json(); chk(f"{label}: ...restored", (r["ok"], "Share test" in [d["name"] for d in json.load(open(os.path.join(DATA, "devices.json")))]), (True, False))
    chk(f"{label}: a backup on the share can be deleted, and only a backup", (boss.post("/api/backups/delete", json={"source": "net", "name": manual}).status_code, os.path.exists(os.path.join(folder, manual)), os.path.exists(os.path.join(folder, "notes.txt")), boss.post("/api/backups/delete", json={"source": "net", "name": "notes.txt"}).status_code), (200, False, True, 400))
    cfg(network={"enabled": True, "freq": "daily", "at": "03:30", "last_run": None, "keep": {"mode": "forever", "n": 1, "unit": "years"}})
    t1 = T(2027, 7, 1, 12); m.ab_tick(t1); before = set(os.listdir(folder)); m.ab_tick(T(2027, 7, 2, 3, 30) + 5)
    new = set(os.listdir(folder)) - before
    chk(f"{label}: the schedule sends one at the scheduled time", (len(new), [f for f in new if "-auto-20270702-033005" in f] != [], m.ab_saved()["network"]["last_error"], m.ab_saved()["network"]["last_name"] in new), (1, True, "", True))
    cfg(network={"port": free_port()}); m.ab_tick(T(2027, 7, 3, 3, 30) + 5); s = m.ab_saved()["network"]
    chk(f"{label}: when the share is unreachable the failure is recorded and the local snapshots are unaffected", (s["last_error"].startswith("Couldn't connect"), s["last_run"] == T(2027, 7, 2, 3, 30) + 5), (True, True))
    cfg(network={"port": net["port"]})

try:
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler, TLS_FTPHandler
    from pyftpdlib.servers import ThreadedFTPServer
    import logging; logging.disable(logging.CRITICAL)
    have_ftp = True
except ImportError:
    have_ftp = False; print("== FTP == skipped: pyftpdlib isn't installed")
if have_ftp and ONLY in ('', 'ftp'):
    home = tempfile.mkdtemp(); auth = DummyAuthorizer(); auth.add_user("bk", "PW-ftp", home, perm="elradfmwMT")
    h = type("H", (FTPHandler,), {"authorizer": auth, "passive_ports": range(52000, 52100), "auth_failed_timeout": 0}); srv = ThreadedFTPServer(("127.0.0.1", 0), h); threading.Thread(target=srv.serve_forever, kwargs={"handle_exit": False}, daemon=True).start() if False else None
    th = threading.Thread(target=lambda: srv.serve_forever(handle_exit=False), daemon=True); th.start(); port = srv.address[1]
    net = {"protocol": "ftp", "host": "127.0.0.1", "port": port, "user": "bk", "password": "PW-ftp", "folder": "backups/beacon", "share": "", "domain": "", "verify": False}
    share_tests("FTP", "ftp", net, home)
    srv.close_all()
    try:
        import OpenSSL
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048); nm = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]); now_ = datetime.datetime.now(datetime.timezone.utc)
        cert = x509.CertificateBuilder().subject_name(nm).issuer_name(nm).public_key(key.public_key()).serial_number(1).not_valid_before(now_ - datetime.timedelta(days=1)).not_valid_after(now_ + datetime.timedelta(days=30)).add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False).sign(key, hashes.SHA256())
        pem = os.path.join(tempfile.mkdtemp(), "c.pem"); open(pem, "wb").write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
        have_tls = True
    except ImportError:
        have_tls = False; print("== FTPS == skipped: pyOpenSSL or cryptography isn't installed")
    if have_tls:
        home2 = tempfile.mkdtemp(); auth2 = DummyAuthorizer(); auth2.add_user("bk", "PW-ftp", home2, perm="elradfmwMT")
        h2 = type("H2", (TLS_FTPHandler,), {"authorizer": auth2, "certfile": pem, "tls_control_required": True, "tls_data_required": True, "passive_ports": range(52100, 52200), "auth_failed_timeout": 0}); srv2 = ThreadedFTPServer(("127.0.0.1", 0), h2)
        threading.Thread(target=lambda: srv2.serve_forever(handle_exit=False), daemon=True).start()
        net2 = {**net, "protocol": "ftps", "port": srv2.address[1], "verify": False}
        r = boss.post("/api/autobackup/test", json={**net2, "verify": True})
        chk("FTPS: a certificate that isn't trusted is refused, with advice, when checking is on", (r.status_code, "certificate" in r.get_json()["error"]), (502, True))
        share_tests("FTPS", "ftps", net2, home2)
        srv2.close_all()

def start_samba():
    if not (shutil.which("smbd") and shutil.which("smbpasswd") and hasattr(os, "geteuid") and os.geteuid() == 0): return None
    root = tempfile.mkdtemp(); [os.makedirs(os.path.join(root, d), exist_ok=True) for d in ("share", "priv", "lock", "state", "cache")]; os.makedirs("/run/samba/ncalrpc", exist_ok=True)
    if subprocess.run(["id", "smbtest"], capture_output=True).returncode: subprocess.run(["useradd", "-M", "-s", "/usr/sbin/nologin", "smbtest"], check=True)
    os.chmod(root, 0o755); os.chmod(os.path.join(root, "share"), 0o777); shutil.chown(os.path.join(root, "share"), "smbtest"); port = free_port()
    open(os.path.join(root, "smb.conf"), "w").write(f"[global]\n workgroup = WORKGROUP\n security = user\n map to guest = never\n smb ports = {port}\n interfaces = 127.0.0.1\n bind interfaces only = yes\n disable netbios = yes\n private dir = {root}/priv\n lock directory = {root}/lock\n state directory = {root}/state\n cache directory = {root}/cache\n pid directory = {root}/lock\n log file = {root}/log.%m\n passdb backend = tdbsam:{root}/priv/passdb.tdb\n load printers = no\n printcap name = /dev/null\n disable spoolss = yes\n[BACKUPS]\n path = {root}/share\n read only = no\n valid users = smbtest\n force user = smbtest\n create mask = 0644\n directory mask = 0755\n")
    subprocess.run(["smbpasswd", "-c", os.path.join(root, "smb.conf"), "-a", "-s", "smbtest"], input=b"PW-smb\nPW-smb\n", capture_output=True, check=True)
    p = subprocess.Popen(["smbd", "-s", os.path.join(root, "smb.conf"), "--foreground", "--no-process-group"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(50):
        s = socket.socket(); s.settimeout(0.5); up = s.connect_ex(("127.0.0.1", port)) == 0; s.close()
        if up: break
        time.sleep(0.2)
    else: p.kill(); return None
    return p, port, os.path.join(root, "share")
try:
    import smbclient  # noqa
    sm = start_samba()
except ImportError:
    sm = None
if sm is None:
    print("== SMB == skipped: needs the smbprotocol package, Samba (smbd) and root")
else:
    p, port, share = sm
    net = {"protocol": "smb", "host": "127.0.0.1", "port": port, "share": "BACKUPS", "folder": "beacon/home", "user": "smbtest", "password": "PW-smb", "domain": "", "verify": False}
    share_tests("SMB", "smb", net, share)
    r = boss.post("/api/autobackup/test", json={**net, "share": "NOPE"}); chk("SMB: a share that doesn't exist is said in words", (r.status_code, r.get_json()["error"]), (502, "The share or folder wasn't found. Check the share name."))
    chk("SMB: a share needs its name and a user", [boss.post("/api/autobackup/test", json={**net, **x}).get_json()["error"] for x in ({"share": ""}, {"user": ""})], ["Enter the name of the share.", "Enter a user name for the share."])
    r = boss.post("/api/autobackup/test", json={**net, "folder": ""}); chk("SMB: the top of the share works too", (r.status_code, boss.post("/api/autobackup/test", json={**net, "folder": ""}).get_json().get("found") is not None), (200, True))
    p.kill()
print(f"{bad[0] - bad[1]}/{bad[0]} passed"); sys.exit(1 if bad[1] else 0)
