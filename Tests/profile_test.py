"""Server tests for account profiles: a display name, an email address and a picture next to the account name, edited by the account itself, who may see a picture, and what an upload must be.
(The single sign-on side, where these come from the provider and are locked, is in sso_test.py.) Run: python3 Tests/profile_test.py  (needs Flask; no devices or network)."""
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
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40; JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 40; WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 20
def signed_in(name, pw): c = m.app.test_client(); assert c.post("/api/login", json={"name": name, "password": pw}).status_code == 200; return c
boss = signed_in("boss", "secret123")
for n, r in (("ann", "user"), ("vic", "viewer")): boss.post("/api/users", json={"name": n, "password": "password1", "role": r})
ann, vic = signed_in("ann", "password1"), signed_in("vic", "password1")
me = lambda c: c.get("/api/me").get_json()["user"]
up = lambda c, data, ct="image/png": c.post("/api/me/avatar", data=data, content_type=ct)

print("== display name and email ==")
chk("a new account has neither, and its sign-in name is shown", me(ann), {"name": "ann", "role": "user", "display": "", "email": "", "avatar": 0})
r = ann.put("/api/me/profile", json={"display": "  Ann   Adams \n", "email": " ann@example.com "})
chk("an account sets its own display name and email, tidied", (r.status_code, r.get_json()["user"]["display"], r.get_json()["user"]["email"], me(ann)["name"]), (200, "Ann Adams", "ann@example.com", "ann"))
chk("the sign-in name doesn't change", ann.post("/api/login", json={"name": "ann", "password": "password1"}).status_code, 200)
chk("control and direction-changing characters are dropped", ann.put("/api/me/profile", json={"display": "A\u202enn\x07 B"}).get_json()["user"]["display"], "Ann B")
chk("the length is limited", len(ann.put("/api/me/profile", json={"display": "x" * 500}).get_json()["user"]["display"]), 60)
chk("one can be changed without touching the other", (ann.put("/api/me/profile", json={"email": "new@example.com"}).get_json()["user"]["display"], me(ann)["email"]), ("x" * 60, "new@example.com"))
chk("both can be cleared", (ann.put("/api/me/profile", json={"display": "", "email": ""}).get_json()["user"]["display"], me(ann)["email"]), ("", ""))
chk("a bad email is refused, naming the problem", [ann.put("/api/me/profile", json={"email": e}).status_code for e in ("nobody", "a b@c.de", "x@y", 5, ["a@b.cd"], "a" * 300 + "@b.cd")], [400] * 6)
chk("so is a display name that isn't text", (ann.put("/api/me/profile", json={"display": 5}).status_code, ann.put("/api/me/profile", json={"display": ["x"]}).status_code), (400, 400))
chk("nothing was changed by the refusals", (me(ann)["display"], me(ann)["email"]), ("", ""))
chk("a body that isn't an object changes nothing and doesn't crash", (ann.put("/api/me/profile", data='"x"', content_type="application/json").status_code, ann.put("/api/me/profile", data="{bad", content_type="application/json").status_code), (200, 200))
boss.put("/api/me/profile", json={"display": "The Boss"})
chk("an account can only edit its own: the name comes from the session, not the request", (me(boss)["display"], me(ann)["display"], me(vic)["display"]), ("The Boss", "", ""))
chk("the users list shows display names to an admin", {u["name"]: u["display"] for u in boss.get("/api/users").get_json()["users"]}, {"boss": "The Boss", "ann": "", "vic": ""})
chk("a guest has no profile to edit", m.app.test_client().put("/api/me/profile", json={"display": "x"}).status_code, 401)

print("== the picture ==")
chk("none to begin with", ann.get("/api/avatar/ann").status_code, 404)
r = up(ann, PNG); a1 = me(ann)["avatar"]
chk("a PNG is accepted, and the account records which version", (r.status_code, a1 > 0, os.path.isdir(os.path.join(DATA, "avatars"))), (200, True, True))
r = ann.get("/api/avatar/ann")
chk("and is served as an image, privately, in a sandbox", (r.status_code, r.headers["Content-Type"], r.data == PNG, r.headers["Cache-Control"], "sandbox" in r.headers["Content-Security-Policy"], r.headers["X-Content-Type-Options"]), (200, "image/png", True, "private, max-age=86400", True, "nosniff"))
time.sleep(.01); up(ann, JPG, "image/jpeg"); chk("a new one replaces it, with a new version, and the old file is gone", (me(ann)["avatar"] > a1, ann.get("/api/avatar/ann").headers["Content-Type"], len(os.listdir(os.path.join(DATA, "avatars")))), (True, "image/jpeg", 1))
up(ann, WEBP, "image/webp"); chk("WebP too", ann.get("/api/avatar/ann").headers["Content-Type"], "image/webp")
chk("what it is comes from its contents, not from what the sender says", (up(ann, b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "image/png").status_code, up(ann, b"GIF89a" + b"\x00" * 20, "image/gif").status_code, up(ann, b"hello", "image/png").status_code, up(ann, b"", "image/png").status_code), (400, 400, 400, 400))
chk("a refused upload leaves the picture as it was", ann.get("/api/avatar/ann").headers["Content-Type"], "image/webp")
chk("one that is too big is refused before it is read", (up(ann, PNG + b"\x00" * 500_000).status_code, ann.post("/api/me/avatar", data=b"", headers={"Transfer-Encoding": "chunked"}, content_type="image/png").status_code in (400, 413)), (413, True))
chk("an image can't smuggle in a script by its name: the file name comes from the account, hashed", sorted(f.split(".")[1] for f in os.listdir(os.path.join(DATA, "avatars"))), ["webp"])
chk("another account can't see it, and an admin can", (vic.get("/api/avatar/ann").status_code, boss.get("/api/avatar/ann").status_code, ann.get("/api/avatar/boss").status_code), (403, 200, 403))
chk("nor can it be read by guessing: a name with dots or slashes reaches nothing", [boss.get(u).status_code for u in ("/api/avatar/../users.json", "/api/avatar/..%2fusers.json", "/api/avatar/ann/../../app.py")], [404, 404, 404])
chk("someone not signed in sees nothing", m.app.test_client().get("/api/avatar/ann").status_code, 401)
chk("removing it works", (ann.delete("/api/me/avatar").status_code, me(ann)["avatar"], ann.get("/api/avatar/ann").status_code, os.listdir(os.path.join(DATA, "avatars"))), (200, 0, 404, []))
up(vic, PNG); up(boss, JPG)
chk("each account has its own file", (len(os.listdir(os.path.join(DATA, "avatars"))), vic.get("/api/avatar/vic").data == PNG, boss.get("/api/avatar/boss").data == JPG), (2, True, True))
chk("deleting an account deletes its picture", (boss.delete("/api/users/vic").status_code, len(os.listdir(os.path.join(DATA, "avatars")))), (200, 1))
chk("the picture isn't served for an account that no longer exists", boss.get("/api/avatar/vic").status_code, 404)
chk("a guest can't upload", m.app.test_client().post("/api/me/avatar", data=PNG, content_type="image/png").status_code, 401)
chk("the profile survives signing out and in", (signed_in("boss", "secret123").get("/api/me").get_json()["user"]["display"], me(signed_in("boss", "secret123"))["avatar"] > 0), ("The Boss", True))
chk("changing the password doesn't touch it", (boss.post("/api/me/password", json={"current": "secret123", "new": "another-pass1"}).status_code, signed_in("boss", "another-pass1").get("/api/avatar/boss").status_code), (200, 200))
print(f"{bad[0] - bad[1]}/{bad[0]} passed"); sys.exit(1 if bad[1] else 0)
