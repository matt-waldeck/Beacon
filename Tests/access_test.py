"""Security and robustness checks that cover the whole app at once: who can reach every route (a new route fails this until it is classified below), malformed requests never crash anything, response headers and cookie flags,
the files holding secrets are private (and their backups from the first moment), credentials never follow a redirect to another host, and odd data from a UniFi controller can't derail a poll.
Run: python3 Tests/access_test.py  (needs Flask, PyJWT and cryptography; no devices or network)."""
import contextlib, importlib.util, io, json, os, re, stat, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
HERE = Path(__file__).resolve().parent
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, UI_USER="boss", UI_PASSWORD="secret123", TZ="UTC")
time.tzset()
for p in (HERE / "stub", HERE):
    if (p / "paramiko.py").exists(): sys.path.insert(0, str(p)); break
REAL = sys.stdout; sys.stdout = io.StringIO()
spec = importlib.util.spec_from_file_location("app", HERE.parent / "app.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
bad = [0, 0]
def chk(label, got, want):
    bad[0] += 1
    if got != want: bad[1] += 1; print(f"  FAIL {label}: got {got!r}, wanted {want!r}", file=REAL)

# Who may use each route: "open" (no sign-in), 1 (anyone signed in, even a viewer), 2 (users and admins), 3 (admins). A route that isn't here fails the first check: decide, and add it.
EXPECTED = {
    ("GET", "/"): "open", ("GET", "/healthz"): "open", ("GET", "/api/me"): "open", ("GET", "/api/brand"): "open", ("POST", "/api/login"): "open", ("POST", "/api/setup"): "open",
    ("GET", "/api/sso/providers"): "open", ("GET", "/api/sso/<pid>/login"): "open", ("GET", "/api/sso/<pid>/callback"): "open",
    ("GET", "/api/dash"): 1, ("GET", "/api/data"): 1, ("GET", "/api/icon"): 1, ("GET", "/api/appicon/<aid>"): 1, ("GET", "/api/backup"): 3, ("POST", "/api/backup/restore"): 3, ("GET", "/api/autobackup"): 3, ("PUT", "/api/autobackup"): 3, ("POST", "/api/autobackup/test"): 3, ("GET", "/api/backups"): 3, ("GET", "/api/backups/net"): 3, ("GET", "/api/backups/file"): 3, ("POST", "/api/backups/run"): 3, ("POST", "/api/backups/delete"): 3, ("POST", "/api/backups/restore"): 3, ("GET", "/api/servers"): 1, ("GET", "/vendor/<path:name>"): 1, ("POST", "/api/logout"): 1, ("POST", "/api/me/password"): 1, ("POST", "/api/activity"): 1, ("PUT", "/api/me/profile"): 1, ("POST", "/api/me/avatar"): 1, ("DELETE", "/api/me/avatar"): 1, ("GET", "/api/avatar/<path:name>"): 1,
    ("PUT", "/api/dash"): 2, ("PUT", "/api/me/view"): 1, ("POST", "/api/icon/resolve"): 2, ("POST", "/api/appicon/<aid>"): 2, ("DELETE", "/api/appicon/<aid>"): 2,
    ("POST", "/api/<kind>"): 3, ("PUT", "/api/<kind>/<path:old>"): 3, ("DELETE", "/api/<kind>/<path:name>"): 3, ("PUT", "/api/brand"): 3, ("GET", "/api/hostkeys"): 3, ("POST", "/api/hostkeys/forget"): 3,
    ("GET", "/api/notify"): 3, ("PUT", "/api/notify"): 3, ("POST", "/api/notify/test"): 3, ("GET", "/api/security"): 3, ("POST", "/api/settings"): 3,
    ("GET", "/api/sso"): 3, ("PUT", "/api/sso"): 3, ("POST", "/api/sso/test"): 3, ("GET", "/api/storage"): 3, ("POST", "/api/storage/purge"): 3,
    ("GET", "/api/unifi"): 3, ("PUT", "/api/unifi"): 3, ("POST", "/api/unifi/discover"): 3, ("POST", "/api/unifi/forget"): 3, ("POST", "/api/unifi/test"): 3,
    ("GET", "/api/users"): 3, ("POST", "/api/users"): 3, ("PUT", "/api/users/<path:name>"): 3, ("DELETE", "/api/users/<path:name>"): 3}
rules = [(meth, r.rule) for r in sorted(m.app.url_map.iter_rules(), key=lambda r: r.rule) if r.endpoint != "static" for meth in sorted(r.methods - {"HEAD", "OPTIONS"})]
print("== who can reach what ==", file=REAL)
chk("every route is classified here (a new one must be added to EXPECTED on purpose)", (sorted(set(rules) - set(EXPECTED)), sorted(set(EXPECTED) - set(rules))), ([], []))
fill = lambda rule: re.sub(r"<(?:path:|int:)?(\w+)>", lambda mo: {"kind": "devices", "pid": "abcdef01"}.get(mo.group(1), "x"), rule)
def signed_in(name, pw):
    c = m.app.test_client(); r = c.post("/api/login", json={"name": name, "password": pw}); assert r.status_code == 200, r.get_json(); return c
admin = signed_in("boss", "secret123")
admin.post("/api/users", json={"name": "vv", "password": "password1", "role": "viewer"}); admin.post("/api/users", json={"name": "uu", "password": "password1", "role": "user"})
viewer, user, anon = signed_in("vv", "password1"), signed_in("uu", "password1"), m.app.test_client()
wrong = {"anon": [], "viewer": [], "user": [], "admin": []}
for meth, rule in rules:
    want, url = EXPECTED.get((meth, rule), 3), fill(rule)
    if (meth, rule) == ("POST", "/api/logout"): continue  # signs the client out: tried below
    r = anon.open(url, method=meth, json={}); asked = (r.get_json(silent=True) or {}).get("error") == "Please sign in."
    if (want == "open") == asked: wrong["anon"].append((meth, rule, r.status_code))
    for who, c, level in (("viewer", viewer, 1), ("user", user, 2), ("admin", admin, 3)):
        if want == "open" or (meth, rule) == ("GET", "/api/avatar/<path:name>"): continue  # (that one checks whose picture it is itself: profile_test.py)
        r = c.open(url, method=meth, json={}); denied = r.status_code in (401, 403)
        if denied == (level >= want): wrong[who].append((meth, rule, r.status_code))
chk("not signed in: only the open routes answer", wrong["anon"], [])
chk("a viewer can do exactly what level 1 allows", wrong["viewer"], [])
chk("a user exactly what levels 1 and 2 allow", wrong["user"], [])
chk("an admin everything", wrong["admin"], [])
c = signed_in("uu", "password1"); r = c.post("/api/logout"); chk("signing out works, and the session is then refused", (r.status_code, c.get("/api/servers").status_code), (200, 401))

print("== malformed requests ==", file=REAL)
BODIES = [{}, [], [1, 2], "x", None, 5, True, {"name": 5, "host": [], "url": {}, "type": 7, "providers": "x", "destinations": 5, "events": [], "after": {}, "batch": [], "public_url": 3, "sites": 4},
          {"providers": [None, 5, "x", []], "destinations": [None, 5, "x"], "sites": [None, 5, {"url": 3}]}, {"providers": [{"type": "oidc", "name": "n" * 500, "issuer": "http://x" * 100}]},
          {"name": "x" * 100000, "host": "h" * 100000}, {"users": 5}, {"role": [], "password": {}, "name": 3}, {"name": "\x00\ud800", "host": "a\nb"}]
crashes = []
for meth, rule in rules:
    if meth == "GET" or (meth, rule) in (("POST", "/api/logout"),): continue
    for b in BODIES:
        try: r = admin.open(fill(rule), method=meth, data=json.dumps(b), content_type="application/json")
        except Exception as e: crashes.append((meth, rule, repr(b)[:30], repr(e)[:60])); continue
        if r.status_code >= 500: crashes.append((meth, rule, repr(b)[:30], r.status_code))
chk("no route crashes on any shape of JSON, as an admin", crashes, [])
crashes = []
for meth, rule in rules:
    if EXPECTED[(meth, rule)] != "open" or meth == "GET": continue
    for b in BODIES:
        for ct in ("application/json", "text/plain", None):
            r = anon.open(fill(rule), method=meth, data=json.dumps(b) if ct else "{bad", content_type=ct)
            if r.status_code >= 500: crashes.append((meth, rule, repr(b)[:30], ct, r.status_code))
chk("nor do the routes anyone can reach, with any content type", crashes, [])
chk("a broken body is a normal error (a login that fails is also what trips the lock-out, which the fuzzing above has done)", (admin.post("/api/users", data="{bad", content_type="application/json").status_code, anon.post("/api/login", data='"just a string"', content_type="application/json").status_code in (401, 429)), (400, True))
m.fails.clear()  # the fuzzing above made enough failed sign-ins to lock this address out
chk("a GET with junk in the query string and path is fine", [anon.get(u).status_code < 500 for u in ("/?a=%00&b=" + "x" * 5000, "/api/sso/%00/login", "/api/me?x[]=1", "/vendor/..%2f..%2fapp.py", "/api/icon?name=%00../../etc/passwd")], [True] * 5)

print("== headers and cookies ==", file=REAL)
r = anon.get("/"); csp = r.headers.get("Content-Security-Policy", "")
chk("the page carries the security headers", (r.headers.get("X-Content-Type-Options"), r.headers.get("Referrer-Policy"), all(x in csp for x in ("default-src 'self'", "frame-ancestors 'none'", "base-uri 'self'", "form-action 'self'"))), ("nosniff", "same-origin", True))
chk("and API answers are never cached", anon.get("/api/me").headers.get("Cache-Control"), "no-store")
r = m.app.test_client().post("/api/login", json={"name": "boss", "password": "secret123"}); ck = [x for x in r.headers.getlist("Set-Cookie") if x.startswith("beacon_session=")][0]
chk("the session cookie is HttpOnly and SameSite=Lax", ("HttpOnly" in ck, "SameSite=Lax" in ck), (True, True))
chk("and a wrong password gives nothing away about which part was wrong", (m.app.test_client().post("/api/login", json={"name": "boss", "password": "nope"}).get_json(), m.app.test_client().post("/api/login", json={"name": "nobody", "password": "nope"}).get_json()["error"]), ({"error": m.app.test_client().post("/api/login", json={"name": "nobody", "password": "nope"}).get_json()["error"]}, m.app.test_client().post("/api/login", json={"name": "boss", "password": "nope"}).get_json()["error"]))

print("== files that hold secrets ==", file=REAL)
admin.put("/api/notify", json={"after": 2, "destinations": [{"type": "webhook", "name": "Hook", "enabled": False, "url": "https://hooks.example.com/secret-token", "format": "generic"}]})
admin.put("/api/sso", json={"public_url": "https://beacon.example.com", "providers": [{"type": "oidc", "name": "X", "enabled": False, "issuer": "https://idp.example.com", "client_id": "c", "client_secret": "very-secret"}]})
files = [f for f in ("users.json", "users.json.bak", "notify.json", "notify.json.bak", "sso.json", "sso.json.bak", "secret.key") if os.path.exists(os.path.join(DATA, f))]
chk("the files that hold secrets, and their backups, exist", files, ["users.json", "users.json.bak", "notify.json", "notify.json.bak", "sso.json", "sso.json.bak", "secret.key"])
chk("every one of them is readable by Beacon alone (users.json holds password hashes)", [(f, oct(stat.S_IMODE(os.stat(os.path.join(DATA, f)).st_mode))) for f in files if stat.S_IMODE(os.stat(os.path.join(DATA, f)).st_mode) != 0o600], [])
for f in files: os.chmod(os.path.join(DATA, f), 0o644)  # as an earlier version would have left them
m.tighten(); chk("and files left readable by an earlier version are tightened when Beacon starts", [f for f in files if stat.S_IMODE(os.stat(os.path.join(DATA, f)).st_mode) != 0o600], [])
os.remove(os.path.join(DATA, "sso.json.bak")); old = os.umask(0o022); m.write_private(os.path.join(DATA, "sso.json"), {"providers": [], "public_url": ""}); os.umask(old)
chk("a backup is private from the moment it is created, even with a permissive umask", oct(stat.S_IMODE(os.stat(os.path.join(DATA, "sso.json.bak")).st_mode)), "0o600")
page = json.dumps([admin.get(u).get_json() for u in ("/api/sso", "/api/notify", "/api/users", "/api/unifi", "/api/security")])
chk("no secret ever comes back in an answer", [x for x in ("very-secret", "secret-token", "password1", "scrypt", "secret123") if x in page], [])

print("== credentials and redirects ==", file=REAL)
SEEN = []
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        SEEN.append((self.server.server_port, self.path, self.headers.get("X-Api-Key"), self.headers.get("Authorization")))
        if self.path.startswith("/go-elsewhere"): self.send_response(302); self.send_header("Location", f"http://127.0.0.1:{other.server_port}/landed"); self.end_headers(); return
        if self.path.startswith("/go-here"): self.send_response(302); self.send_header("Location", "/landed-here"); self.end_headers(); return
        b = b"{}"; self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b)
home, other = HTTPServer(("127.0.0.1", 0), H), HTTPServer(("127.0.0.1", 0), H)
for s_ in (home, other): threading.Thread(target=s_.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{home.server_port}"; c = {"key": "THE-KEY", "verify": True}
m.unifi_get(c, base, "/go-elsewhere"); m.unifi_get(c, base, "/go-here")
chk("a UniFi API key is sent on to a redirect on the same host, and never to another", ([x[2] for x in SEEN if x[1] == "/landed-here"], [x[2] for x in SEEN if x[1] == "/landed"]), (["THE-KEY"], [None]))
SEEN.clear(); m.sso_call(base + "/go-elsewhere", True, headers={"Authorization": "Bearer THE-TOKEN"}); m.sso_call(base + "/go-here", True, headers={"Authorization": "Bearer THE-TOKEN"})
chk("so is a provider access token", ([x[3] for x in SEEN if x[1] == "/landed-here"], [x[3] for x in SEEN if x[1] == "/landed"]), (["Bearer THE-TOKEN"], [None]))

print("== odd data from a UniFi controller ==", file=REAL)
r = m.api_sample({"state": "ONLINE", "model": "USW", "firmwareVersion": "1"}, {"uptimeSec": "<img src=x onerror=alert(1)>", "loadAverage1Min": "x", "memoryUtilizationPct": [], "cpuUtilizationPct": True, "uplink": "str"})
chk("strings, lists and booleans where numbers belong become 'no value', not a crash or markup", (r["uptime"], r["load"], r["mem"], r["cpu"], r["rx"], r["tx"]), (None,) * 6)
r = m.api_sample({"state": "ONLINE"}, {"uptimeSec": "3600", "loadAverage1Min": 0.5, "memoryUtilizationPct": 41.26, "cpuUtilizationPct": 7, "uplink": {"rxRateBps": 1000, "txRateBps": None}})
chk("real numbers, even as text, still come through", (r["uptime"], r["load"], r["mem"], r["cpu"], r["rx"] == 1000 * m.RATE_MUL, r["tx"]), (3600.0, 0.5, 41.3, 7.0, True, None))
real_get = m.unifi_get; m.unifi_get = lambda c, base, path, params=None: {"data": [{}] * 200, "totalCount": 10 ** 9}; t0 = time.time()
chk("a controller that keeps returning full pages can't keep the loop going for ever", (len(m.unifi_all({}, "", "/v1/devices")), time.time() - t0 < 5), (20000, True))
m.unifi_get = lambda c, base, path, params=None: [1, 2, 3]
try: m.unifi_all({}, "", "/v1/devices"); got = "no error"
except m.UnifiError as e: got = "a clear error"
chk("and one that answers with the wrong shape is reported", got, "a clear error"); m.unifi_get = real_get
sys.stdout = REAL
print(f"{bad[0] - bad[1]}/{bad[0]} passed"); sys.exit(1 if bad[1] else 0)
