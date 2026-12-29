"""Server tests for Backup and Restore, and for the field that says how a network device was added.
Run: python3 Tests/backup_test.py  (needs Flask; no devices or network)."""
import contextlib, importlib.util, io, json, os, sys, tempfile, time, zipfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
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
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
def mk(files, manifest=True, fmt=1, app="beacon"):  # a backup zip made by hand
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        if manifest: z.writestr("backup.json", json.dumps({"app": app, "format": fmt, "version": "9.9.9", "created": 1700000000}))
        for n, v in files.items(): z.writestr(n, v if isinstance(v, (bytes, str)) else json.dumps(v))
    return b.getvalue()
put = lambda c, data, q="": c.post("/api/backup/restore" + q, data=data, content_type="application/zip")
rd = lambda n: json.load(open(os.path.join(DATA, n)))
USERS = lambda: rd("users.json")
GOOD_USERS = [{"name": "boss", "hash": USERS()[0]["hash"], "role": "admin"}]

print("== how a device was added ==")
boss.post("/api/devices", json={"name": "Office AP", "host": "192.168.1.20"})
chk("a device added in the page says it was added by hand", rd("devices.json"), [{"name": "Office AP", "host": "192.168.1.20", "source": "manual"}])
boss.put("/api/devices/Office AP", json={"name": "Office AP 2", "host": "192.168.1.21"})
chk("editing it keeps that, and renaming it doesn't lose it", rd("devices.json")[0]["source"], "manual")
m.save_items("devices", rd("devices.json") + [{"name": "Core Switch", "host": "10.0.0.9", "source": "unifi", "source_site": "Home"}, {"name": "Old one", "host": "10.0.0.8"}])
d = {x["name"]: x for x in boss.get("/api/data?minutes=15").get_json()["devices"]}
chk("the page is told how each came to be there", [(d[n]["source"], d[n]["source_site"]) for n in ("Office AP 2", "Core Switch", "Old one")], [("manual", ""), ("unifi", "Home"), ("", "")])
os.rename(os.path.join(DATA, "devices.json"), os.path.join(DATA, "devices.json.keep"))
json.dump({"devices": [{"name": "From file", "host": "10.0.0.7"}]}, open(os.path.join(DATA, "config.json"), "w"))
chk("devices seeded from config.json say so", [(x["name"], x["source"]) for x in m.devices()], [("From file", "config")])
os.remove(os.path.join(DATA, "config.json")); os.rename(os.path.join(DATA, "devices.json.keep"), os.path.join(DATA, "devices.json"))

print("== making a backup ==")
boss.post("/api/servers", json={"name": "NAS", "host": "10.0.0.2", "type": "server"})
r = boss.post("/api/appicon/pic1", data=PNG, content_type="image/png"); url = r.get_json()["url"]
boss.put("/api/dash", json={"v": "1.0", "apps": {"pic1": {"name": "Wiki", "url": "https://wiki.lan", "icon": url}}, "tabs": {"home": []}})
boss.put("/api/brand", json={"name": "Homelab Hub"})
boss.put("/api/unifi", json={"sites": [{"name": "Home", "url": "https://192.168.1.1", "key": "SECRET-KEY-1", "site": "default", "verify": False}]})
r = boss.get("/api/backup")
z = zipfile.ZipFile(io.BytesIO(r.data)); names = set(z.namelist())
chk("an admin gets a zip, as a download that is never cached", (r.status_code, r.headers["Content-Type"], "filename=homelab-hub-backup-" in r.headers["Content-Disposition"].replace('"', ""), r.headers["Cache-Control"]), (200, "application/zip", True, "no-store"))
chk("it holds the settings, the pictures and a manifest, and not the history or the session key", ({"backup.json", "devices.json", "servers.json", "dash.json", "brand.json", "unifi.json", "users.json", "appicons/pic1.png"} <= names, any(n in names for n in ("stats.db", "secret.key")), any(n.startswith("icons/") for n in names)), (True, False, False))
man = json.loads(z.read("backup.json"))
chk("the manifest says what it is and counts what is inside, by how devices were added", (man["app"], man["format"], man["version"], man["contents"]["devices"], man["contents"]["devices_by"], man["contents"]["servers"], man["contents"]["apps"], man["contents"]["sites"], man["contents"]["icons"]), ("beacon", 1, m.VERSION, 3, {"manual": 1, "unifi": 1, "unknown": 1}, 1, 1, 1, 1))
chk("only an admin can make or restore one", [(c.get("/api/backup").status_code, put(c, r.data).status_code) for c in (ann, vic, anon)], [(403, 403), (403, 403), (401, 401)])
GOOD = r.data
before = {n: rd(n) for n in ("devices.json", "servers.json", "dash.json", "brand.json", "unifi.json", "users.json")}

print("== restoring ==")
boss.delete("/api/devices/Core Switch"); boss.post("/api/devices", json={"name": "Stray", "host": "10.9.9.9"}); boss.post("/api/servers", json={"name": "Other", "host": "10.0.0.3"})
boss.put("/api/dash", json={"v": "1.0", "apps": {}, "tabs": {}}); boss.put("/api/brand", json={"name": "Changed"})
now = {n: rd(n) for n in before}
r = put(boss, GOOD, "?dry=1"); j = r.get_json()
chk("a preview says what is inside and what it would do, and changes nothing", (r.status_code, j["dry"], j["info"]["devices"], j["info"]["devices_by"], j["info"]["version"] == m.VERSION, j["signed_out"], {n: rd(n) for n in before} == now, os.path.isdir(os.path.join(DATA, "backups"))), (200, True, 3, {"manual": 1, "unifi": 1, "unknown": 1}, True, False, True, False))
r = put(boss, GOOD); j = r.get_json()
chk("restoring puts back the devices (with how they were added), servers, apps, branding and UniFi sites", (r.status_code, j["ok"], {n: rd(n) for n in before} == before), (200, True, True))
chk("it keeps the picture, and the admin who restored stays signed in", (boss.get("/api/appicon/pic1").data == PNG, boss.get("/api/data").status_code, j["signed_out"]), (True, 200, False))
safety = os.path.join(DATA, "backups", j["safety"]); sz = zipfile.ZipFile(safety)
chk("a safety copy of what was there before is kept, private", (os.path.isfile(safety), json.loads(sz.read("brand.json"))["name"], oct(os.stat(safety).st_mode & 0o777), oct(os.stat(os.path.join(DATA, "users.json")).st_mode & 0o777)), (True, "Changed", "0o600", "0o600"))
chk("API keys come back too, privately", (rd("unifi.json")["sites"][0]["key"], oct(os.stat(os.path.join(DATA, "unifi.json")).st_mode & 0o777)), ("SECRET-KEY-1", "0o600"))

print("== accounts ==")
other = [{"name": "matt", "hash": m.generate_password_hash("newpass99"), "role": "admin"}, {"name": "kid", "hash": m.generate_password_hash("kidpass99"), "role": "viewer"}]
BK = mk({"users.json": other, "devices.json": [{"name": "X", "host": "10.0.0.1"}]})
j = put(boss, BK, "?dry=1").get_json()
chk("the preview warns when the person restoring wouldn't be in it, and says what is left as it is", (j["signed_out"], "Servers" in j["left"], "Apps and layouts" in j["left"], "Network devices" in j["left"]), (True, True, True, False))
j = put(boss, BK).get_json()
chk("after it they are signed out, and the accounts in the backup can sign in", (j["signed_out"], boss.get("/api/data").status_code, m.app.test_client().post("/api/login", json={"name": "matt", "password": "newpass99"}).status_code, m.app.test_client().post("/api/login", json={"name": "ann", "password": "password1"}).status_code), (True, 401, 200, 401))
chk("settings the backup didn't hold were left alone", (rd("servers.json")[0]["name"], rd("devices.json")[0]["name"]), ("NAS", "X"))
boss = signed_in("matt", "newpass99")

print("== a file that isn't a backup ==")
cases = {
    "not a zip": b"hello", "an empty body": b"",
    "no manifest": mk({"devices.json": []}, manifest=False),
    "someone else's backup": mk({"devices.json": []}, app="other"),
    "one from a newer Beacon": mk({"devices.json": []}, fmt=2),
    "damaged JSON": mk({"devices.json": "{nope"}),
    "devices that aren't a list": mk({"devices.json": {"a": 1}}),
    "a device with a bad address": mk({"devices.json": [{"name": "A", "host": "bad host!"}]}),
    "a name used twice": mk({"servers.json": [{"name": "A", "host": "10.0.0.1"}, {"name": "A", "host": "10.0.0.2"}]}),
    "accounts with nobody who can manage Beacon": mk({"users.json": [{"name": "kid", "hash": "x", "role": "viewer"}]}),
    "an account with an unknown role": mk({"users.json": [{"name": "kid", "hash": "x", "role": "root"}]}),
    "no accounts at all": mk({"users.json": []}),
    "a logo that isn't a picture": mk({"brand.json": {"logo": "javascript:alert(1)"}}),
    "a settings file that is too large": mk({"settings.json": {"x": "a" * 2_100_000}}),
    "UniFi sites that are damaged": mk({"unifi.json": {"sites": ["x"]}}),
}
snap = {n: open(os.path.join(DATA, n), "rb").read() for n in ("devices.json", "users.json", "brand.json", "settings.json") if os.path.exists(os.path.join(DATA, n))}
for label, data in cases.items():
    r = put(boss, data); chk(f"refused: {label}", (r.status_code, bool(r.get_json().get("error"))), (400, True))
chk("refusing changes nothing and leaves no safety copy behind", ({n: open(os.path.join(DATA, n), "rb").read() for n in snap} == snap, len(os.listdir(os.path.join(DATA, "backups")))), (True, 2))
chk("one that is far too big is refused outright", put(boss, b"PK" + b"\0" * 26_000_000).status_code, 413)

print("== what is ignored ==")
evil = mk({"../../evil.txt": "x", "appicons/../../evil2.png": PNG, "appicons/fake.png": b"not a png", "appicons/ok1.png": PNG, "avatars/zzz.png": PNG, "random.txt": "x", "devices.json": []})
before_files = set(os.listdir(os.path.dirname(DATA))) if False else None
j = put(boss, evil).get_json()
chk("names outside the known set are never written, and a picture that isn't what its name says is dropped", (j["ok"], sorted(os.listdir(os.path.join(DATA, "appicons"))), os.path.exists(os.path.join(os.path.dirname(DATA), "evil.txt")), os.path.exists(os.path.join(DATA, "evil.txt")), os.path.exists(os.path.join(DATA, "evil2.png")), j["info"]["icons"]), (True, ["ok1.png", "pic1.png"], False, False, False, 1))
chk("hand-set SSH details on a device survive (and unknown keys don't)", (lambda r: (r[0], r[0].get("port"), "junk" in r[0]))(put(boss, mk({"devices.json": [{"name": "H", "host": "10.0.0.5", "user": "root", "password": "pw", "key_file": "/k", "port": 2222, "junk": 1, "source": "unifi", "source_site": "Home"}]})) and rd("devices.json")), ({"name": "H", "host": "10.0.0.5", "user": "root", "password": "pw", "key_file": "/k", "port": 2222, "source": "unifi", "source_site": "Home"}, 2222, False))
print(f"{bad[0] - bad[1]}/{bad[0]} passed"); sys.exit(1 if bad[1] else 0)
