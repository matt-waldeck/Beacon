"""Server tests for each account's own Home layout and look. Run: python3 Tests/view_test.py  (needs Flask)."""
import contextlib, importlib.util, io, json, os, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, UI_USER="boss", UI_PASSWORD="secret123")
tile = lambda i, ref="network", t="summary": {"id": i, "type": t, "ref": ref, "x": 0, "y": 0, "w": 3, "h": 3}
shared = {"v": "1.0", "apps": {"wiki": {"name": "Wiki", "url": "https://wiki.lan", "icon": "x"}}, "tabs": {"home": [tile("old")]}}
Path(DATA, "dash.json").write_text(json.dumps(shared))  # an install from before views
Path(DATA, "users.json").write_text(json.dumps([{"name": "old", "hash": "!x", "role": "viewer"}]))
sys.path.insert(0, str(HERE / "stub"))
with contextlib.redirect_stdout(io.StringIO()):
    spec = importlib.util.spec_from_file_location("app", HERE.parent / "app.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
res = [0, 0]
def chk(label, got, want):
    res[0] += 1
    if got != want: res[1] += 1; print(f"  FAIL {label}: got {got!r}, wanted {want!r}")
def signed_in(n, pw="password1"): c = m.app.test_client(); assert c.post("/api/login", json={"name": n, "password": pw}).status_code == 200; return c
rec = lambda n: next((u for u in m.users() if u["name"] == n), None)
dash = lambda c: c.get("/api/dash").get_json()
home = lambda c: [t["id"] for t in dash(c).get("tabs", {}).get("home", [])]
chk("an existing account keeps the shared layout, and will keep its browser's look", (rec("old")["view"]["tabs"]["home"][0]["id"], rec("old")["view"]["adopt"]), ("old", True))
boss = signed_in("boss", "secret123")
for n, r in (("vic", "viewer"), ("ann", "user")): boss.post("/api/users", json={"name": n, "password": "password1", "role": r})
vic, ann = signed_in("vic"), signed_in("ann")
m.migrate_views()
chk("a new account starts on the default with no saved look, even after a restart", (home(vic), dash(vic)["prefs"], dash(vic)["adopt"]), (["old"], {}, False))
chk("a viewer saves their own layout and look", vic.put("/api/me/view", json={"tabs": {"home": [tile("mine")]}, "prefs": {"style": "pastel", "accent": "sage", "style2": "x", "theme": "pink"}}).status_code, 200)
chk("only known settings are kept", dash(vic)["prefs"], {"style": "pastel", "accent": "sage"})
chk("nobody else sees it", (home(vic), home(ann), home(boss)), (["mine"], ["old"], ["old"]))
chk("saving one part keeps the other", (vic.put("/api/me/view", json={"prefs": {"style": "stark"}}).status_code, home(vic)), (200, ["mine"]))
chk("a viewer still can't change the app list", vic.put("/api/dash", json={"apps": {}}).status_code, 403)
vic.put("/api/me/view", json={"apps": {}, "role": "admin", "tabs": {"home": [tile("p", "wiki", "app")]}})
chk("nor by way of their view", (list(dash(ann)["apps"]), rec("vic")["role"], home(vic)), (["wiki"], "viewer", ["p"]))
ann.put("/api/dash", json={"v": "1.0", "apps": {}})
chk("a removed app leaves no tile behind, and the default layout stays", (home(vic), home(ann), m.stored_dash()["tabs"]["home"][0]["id"]), ([], ["old"], "old"))
m.save_users([{**u, **({"view": {"tabs": {"home": []}, "prefs": {"style": "bad"}}} if u["name"] == "vic" else {})} for u in m.users()])
chk("a backup's view is cleaned", next(u for u in m.bk_users(m.users()) if u["name"] == "vic")["view"], {"tabs": {"home": []}, "prefs": {}})
boss.delete("/api/users/vic"); boss.post("/api/users", json={"name": "vic", "password": "password1", "role": "viewer"})
chk("deleting an account deletes its view, so the same name starts fresh", rec("vic")["view"], {})
boss.post("/api/settings", json={"guest": True}); guest = m.app.test_client(); guest.post("/api/login", json={"guest": True})
chk("a guest gets the default and can't save", (home(guest), "prefs" in dash(guest), guest.put("/api/me/view", json={"tabs": {}}).status_code), (["old"], False, 403))
print(f"{res[0] - res[1]}/{res[0]} passed"); sys.exit(1 if res[1] else 0)
