"""Server tests for custom app icons (a picture uploaded for one app) and for the device kind that the Network list's Type filter uses.
Run: python3 Tests/appicon_test.py  (needs Flask; no devices or network)."""
import contextlib, importlib.util, io, json, os, sys, tempfile, time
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
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40; JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 40; SVG = b"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1 1'><rect width='1' height='1'/></svg>"
def signed_in(name, pw): c = m.app.test_client(); assert c.post("/api/login", json={"name": name, "password": pw}).status_code == 200; return c
boss = signed_in("boss", "secret123")
for n, r in (("ann", "user"), ("vic", "viewer")): boss.post("/api/users", json={"name": n, "password": "password1", "role": r})
ann, vic, anon = signed_in("ann", "password1"), signed_in("vic", "password1"), m.app.test_client()
up = lambda c, aid, data, t="image/png": c.post(f"/api/appicon/{aid}", data=data, content_type=t)
files = lambda: sorted(os.listdir(os.path.join(DATA, "appicons"))) if os.path.isdir(os.path.join(DATA, "appicons")) else []

print("== uploading ==")
r = up(ann, "abc123", PNG)
chk("a user can upload a picture for an app, and gets its address", (r.status_code, r.get_json()["url"].startswith("/api/appicon/abc123?v=")), (200, True))
r = ann.get("/api/appicon/abc123")
chk("it is served as an image, privately, in a sandbox", (r.status_code, r.headers["Content-Type"], r.data == PNG, r.headers["Cache-Control"], "sandbox" in r.headers["Content-Security-Policy"]), (200, "image/png", True, "private, max-age=86400", True))
chk("a viewer can see it but not upload or remove it; nobody signed out can do any of it", (vic.get("/api/appicon/abc123").status_code, up(vic, "abc123", JPG).status_code, vic.delete("/api/appicon/abc123").status_code, anon.get("/api/appicon/abc123").status_code, up(anon, "abc123", JPG).status_code), (200, 403, 403, 401, 401))
up(ann, "abc123", JPG, "image/jpeg")
chk("a new picture replaces the old one and the old file is gone", (files(), ann.get("/api/appicon/abc123").headers["Content-Type"]), (["abc123.jpg"], "image/jpeg"))
chk("an SVG is accepted", (up(ann, "svg1", SVG, "image/svg+xml").status_code, ann.get("/api/appicon/svg1").headers["Content-Type"].split(";")[0]), (200, "image/svg+xml"))
chk("what it is comes from its contents, not from what the sender says", (up(ann, "bad1", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "image/svg+xml").status_code, up(ann, "bad1", b"hello", "image/png").status_code, up(ann, "bad1", b"<svg onload='x()'></svg>", "image/svg+xml").status_code), (400, 400, 400))
chk("a refused upload stores nothing and leaves the old picture", (files(), ann.get("/api/appicon/bad1").status_code), (["abc123.jpg", "svg1.svg"], 404))
chk("one that is too big is refused", up(ann, "big1", PNG + b"\x00" * 300_000).status_code, 413)
codes = [ann.post(u, data=PNG, content_type="image/png").status_code for u in ("/api/appicon/..", "/api/appicon/a.b", "/api/appicon/" + "a" * 33, "/api/appicon/%2e%2e%2fusers")] + [ann.get("/api/appicon/..%2fusers.json").status_code]
chk("an id that isn't one of the app ids reaches nothing and stores nothing", (all(c in (404, 405) for c in codes), files()), (True, ["abc123.jpg", "svg1.svg"]))
chk("removing a picture works", (ann.delete("/api/appicon/svg1").status_code, files(), ann.get("/api/appicon/svg1").status_code), (200, ["abc123.jpg"], 404))

print("== keeping them tidy ==")
up(ann, "old1", PNG); up(ann, "old2", PNG)
for f in ("abc123.jpg", "old1.png"): os.utime(os.path.join(DATA, "appicons", f), (time.time() - 3600,) * 2)
apps = {"abc123": {"name": "Wiki", "url": "", "icon": "/api/appicon/abc123?v=5"}, "other": {"name": "Other", "url": "", "icon": "/api/appicon/abc123?v=5"}}
chk("saving the layout keeps a picture its app uses, drops an old one nothing uses, and keeps a young one whose app isn't saved yet", (ann.put("/api/dash", json={"v": "1.0", "apps": apps, "tabs": {}}).status_code, files()), (200, ["abc123.jpg", "old2.png"]))
m.appicon_sweep({"other": apps["other"]})
chk("an app only keeps its own picture: another app pointing at it doesn't keep it alive", files(), ["old2.png"])
up(ann, "keep1", PNG)
chk("Clear icon cache leaves custom pictures alone", (boss.post("/api/storage/purge", json={"what": "icons"}).status_code, "keep1.png" in files()), (200, True))

print("== device kinds ==")
K = m.dev_kind
chk("by model name: gateways, switches and access points", (K("UDM-Pro"), K("UCG Ultra"), K("USG-3P"), K("USW-Pro-24-PoE"), K("US-8-60W"), K("US8P150"), K("U6-Enterprise"), K("U7 Pro"), K("UAP-AC-Pro"), K("U7PG2"), K("UDMPRO")), ("gateway", "gateway", "gateway", "switch", "switch", "switch", "ap", "ap", "ap", "ap", "gateway"))
chk("an unknown model falls back on the controller's feature list, then on unknown", (K("M", ["accessPoint"]), K("M", ["switching"]), K("M", ["switching", "accessPoint"]), K("M", []), K("M"), K(None), K("M", "accessPoint")), ("ap", "switch", "ap", "", "", "", ""))
chk("the API source reports it", m.api_sample({"state": "ONLINE", "model": "USW Lite 8 PoE", "features": ["switching"]}, {})["kind"], "switch")
chk("so does mca-dump's output", m.mca(json.dumps({"model": "U7PG2", "version": "6.0"}))["kind"], "ap")
m.save_sample("Office AP", {"ts": time.time(), "model": "U6-Pro", "kind": "ap"}); m.save_sample("Office AP", {"ts": time.time() + 1, "error": "unreachable"})
boss.post("/api/devices", json={"name": "Office AP", "host": "192.168.1.20"})
d = {x["name"]: x for x in boss.get("/api/data?minutes=15").get_json()["devices"]}
chk("/api/data gives each device its kind, and it survives the device going down", d["Office AP"]["kind"], "ap")
print(f"{bad[0] - bad[1]}/{bad[0]} passed"); sys.exit(1 if bad[1] else 0)
