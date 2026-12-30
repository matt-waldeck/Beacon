"""Server tests for the UniFi API source, the saved sites and the device check. Run: python3 Tests/unifi_test.py  (needs Flask; no devices or network).
Starts two small fake controllers on localhost and runs Beacon's own code against them, with the paramiko stand-in."""
import contextlib, importlib.util, io, json, os, stat, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
HERE = Path(__file__).resolve().parent
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, UI_USER="boss", UI_PASSWORD="secret123", TZ="UTC")
time.tzset()
for p in (HERE / "stub", HERE):  # the stand-in wins even when the real paramiko is installed
    if (p / "paramiko.py").exists(): sys.path.insert(0, str(p)); break
with contextlib.redirect_stdout(io.StringIO()):
    spec = importlib.util.spec_from_file_location("app", HERE.parent / "app.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
bad = [0, 0]
def chk(label, got, want):
    bad[0] += 1
    if got != want: bad[1] += 1; print(f"  FAIL {label}: got {got!r}, wanted {want!r}")

SITE = "11111111-1111-1111-1111-111111111111"
STATS = {"uptimeSec": 4272049, "loadAverage1Min": 2.456, "cpuUtilizationPct": 4.84, "memoryUtilizationPct": 33.12, "uplink": {"rxRateBps": 8000, "txRateBps": 4000}}
def dev(i, name, ip, feat, state="ONLINE"): return {"id": i, "name": name, "ipAddress": ip, "model": "M", "firmwareVersion": "1.0", "state": state, "features": feat}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        c, u = self.server.cfg, self.path.split("?")[0]; c["seen"].append(self.path)
        if self.headers.get("X-API-KEY") != c["key"]: return self.send(401, {})
        if not u.startswith(c["base"]): return self.send(404, {})
        u = u[len(c["base"]):]
        pages = {"/v1/info": {"applicationVersion": c["ver"]}, "/v1/sites": {"data": [{"id": SITE, "internalReference": "default", "name": "Default"}], "totalCount": 1},
                 f"/v1/sites/{SITE}/devices": {"data": c["devs"], "totalCount": len(c["devs"])}, f"/v1/sites/{SITE}/clients": {"data": c["clients"], "totalCount": len(c["clients"])}}
        net = f"/v1/sites/{SITE}/networks"
        if c.get("lan") and u == net: return self.send(200, {"data": [{"id": "iot", "management": "GATEWAY", "vlanId": 20}, {"id": "main", "management": "GATEWAY", "vlanId": 1, "default": True}], "totalCount": 2})
        if c.get("lan") and u.startswith(net + "/"): return self.send(200, {"ipv4Configuration": {"hostIpAddress": c["lan"] if u.endswith("main") else "10.20.0.1"}})
        if u in pages: return self.send(200, pages[u])
        if u.endswith("/statistics/latest"): return self.send(200, STATS)
        self.send(404, {})
    def send(self, code, body):
        b = json.dumps(body).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
def serve(devs, key, base="/proxy/network/integration", ver="10.0.1", clients=()):
    s = HTTPServer(("127.0.0.1", 0), H); s.cfg = {"devs": devs, "key": key, "base": base, "ver": ver, "clients": list(clients), "seen": []}
    threading.Thread(target=s.serve_forever, daemon=True).start(); return s
S1 = serve([dev("ap-id", "Office AP", "10.0.0.2", ["accessPoint"]), dev("sw-id", "Switch", "10.0.0.3", ["switching"]), dev("off-id", "Garage AP", "10.0.0.4", ["accessPoint"], "OFFLINE")], "good-key",
           clients=[{"type": "WIRELESS", "uplinkDeviceId": "ap-id"}] * 3 + [{"type": "WIRELESS", "uplinkDeviceId": "other"}])
S2 = serve([dev("b-ap", "Shed AP", "10.0.1.2", ["accessPoint"]), dev("b-dup", "Office AP again", "10.0.0.2", ["accessPoint"])], "key-two", base="/integration", ver="9.4.2")
url = lambda s: f"http://127.0.0.1:{s.server_port}"
seen, mode = S1.cfg["seen"], S1.cfg

from concurrent.futures import ThreadPoolExecutor
a = m.app.test_client(); a.post("/api/login", json={"name": "boss", "password": "secret123"})
m.ssh_run = lambda d: ""  # adding devices wakes Beacon's own polling thread; let it finish its SSH-only round, then park it so only this test polls
for n, h in (("Office AP", "10.0.0.2"), ("Switch", "10.0.0.3"), ("Garage AP", "10.0.0.4"), ("NAS", "10.0.0.9")): a.post("/api/devices", json={"name": n, "host": h})
time.sleep(1.5); m.wake = threading.Event(); m.interval = lambda: 3600; m.TABLES = {k: (v[0], m.wake) for k, v in m.TABLES.items()}
os.environ.update(UNIFI_URL=url(S1), UNIFI_API_KEY="good-key")
def cycle():
    devs = [dict(d) for d in m.devices()]
    with ThreadPoolExecutor(4) as ex: rest = m.poll_unifi(devs, ex)
    return [d["name"] for d in rest]
last = lambda n: json.loads(m.sql("SELECT data FROM samples WHERE dev=? ORDER BY ts DESC LIMIT 1", (n,))[0][0])
st = lambda i="env": m.UF["state"].get(i, {})

print("== the API is the source ==")
chk("only the device the controller doesn't know is left for SSH", cycle(), ["NAS"])
ap, sw = last("Office AP"), last("Switch")
chk("AP numbers come from the API", (ap["cpu"], ap["mem"], ap["load"], ap["uptime"], ap["model"], ap["version"]), (4.8, 33.1, 2.46, 4272049, "M", "1.0"))
chk("throughput is the uplink rate", (ap["rx"], ap["tx"]), (8000, 4000))
chk("wireless clients are counted per AP, from one list", (ap["clients"], "clients" in sw), (3, False))
chk("an offline device shows the controller's word for it", last("Garage AP")["error"], "The controller reports this device as offline.")
chk("PoE and band data are not part of API samples", ("poe" in sw, "bands" in ap), (False, False))
chk("the controller's base path was found by probing", m.UF["conn"]["env"][1].endswith("/proxy/network/integration"), True)
chk("status says how many devices matched, and what kind of controller", (st()["ok"], st()["devices"], st()["matched"], st()["version"], st()["kind"]), (True, 3, 3, "10.0.1", "UniFi OS console"))
chk("the wireless filter was used", any("filter=type.eq" in p and "WIRELESS" in p for p in seen), True)
d = a.get("/api/data").get_json()
chk("with one site, the page is told of none (so shows no site column)", (d["sites"], "has_poe" in d), ([], False))
chk("every device says which site answered for it, none for SSH ones", {x["name"]: x["site"] for x in d["devices"]}, {"Office AP": "Environment", "Switch": "Environment", "Garage AP": "Environment", "NAS": None})

print("== when the controller can't be used ==")
mode["key"] = "other"; cycle()
chk("a refused key is said plainly", (st()["ok"], st()["error"]), (False, "The controller refused the API key."))
chk("the last good numbers about the site are kept", (st()["devices"], st()["version"]), (3, "10.0.1"))
chk("the devices it knew show the problem, with the site's name", last("Office AP")["error"], "UniFi API (Environment): The controller refused the API key.")
chk("the API key is not in any message", "good-key" in json.dumps(st()), False)
chk("devices it never knew carry on over SSH", cycle(), ["NAS"])
mode["key"] = "good-key"; m.UF["conn"].clear(); os.environ["UNIFI_SITE"] = "Nowhere"; cycle()
chk("a wrong site lists the real ones", "default" in st()["error"], True)
del os.environ["UNIFI_SITE"]; os.environ["UNIFI_URL"] = url(S1) + "/nothing"; m.UF["conn"].clear(); cycle()
chk("a wrong address is an error, not a crash", st()["ok"], False)
os.environ["UNIFI_URL"] = url(S1); m.UF["conn"].clear(); cycle()
import socket as _s
z = _s.socket(); z.bind(("127.0.0.1", 0)); closed = z.getsockname()[1]; z.close()
def tried(u):
    try: m.unifi_get({"key": "k", "verify": False}, u, "/v1/info")
    except m.UnifiError as e: return str(e)
chk("a refused connection says where, and to use the UniFi OS Server web UI port", tried(f"http://127.0.0.2:{closed}/x"), f"Connection refused at 127.0.0.2:{closed}. Use the port of your UniFi OS Server's local web UI (usually 11443).")
chk("on localhost it adds the Docker hint", tried(f"http://127.0.0.1:{closed}/x").endswith(" In Docker, localhost is Beacon's own container."), True)
chk("https against a plain-http controller suggests http", tried(f"https://127.0.0.1:{S1.server_port}/x"), f"127.0.0.1:{S1.server_port} answered in plain HTTP. Try http://127.0.0.1:{S1.server_port}.")
r = a.post("/api/unifi/test", json={"url": f"127.0.0.1:{closed}", "key": "k"}).get_json()
chk("the Test button shows it, with the default https port when none is given", (r["ok"], "127.0.0.1:" + str(closed) in r["error"]), (False, True))

print("== sites set up in Settings ==")
a.post("/api/users", json={"name": "v", "password": "password1", "role": "viewer"}); v = m.app.test_client(); v.post("/api/login", json={"name": "v", "password": "password1"})
os.environ.pop("UNIFI_API_KEY"); os.environ.pop("UNIFI_URL")
chk("without the env vars and with no saved site, Beacon is back to SSH for everything", (m.unifi_sites(), a.get("/api/data").get_json()["sites"], a.get("/api/unifi").get_json()["sites"]), ([], [], []))
put = lambda sites, **kw: a.put("/api/unifi", json={"sites": sites, **kw})
one = {"name": "Home", "url": url(S1), "key": "good-key", "site": "default", "verify": False}
two = {"name": "Cabin", "url": url(S2), "key": "key-two", "site": "Default", "verify": False}
chk("a viewer cannot read or change them", (v.get("/api/unifi").status_code, v.put("/api/unifi", json={"sites": []}).status_code), (403, 403))
chk("a site needs a name", put([{**one, "name": " "}]).status_code, 400)
chk("names must differ", put([one, {**two, "name": "home"}]).status_code, 400)
chk("an address must look like one", put([{**one, "url": "ftp://x"}]).status_code, 400)
chk("a new site needs a key", put([{**one, "key": ""}]).status_code, 400)
r = put([one, two]); chk("two sites can be saved", r.status_code, 200)
chk("by default the device check is on, daily at 1am", {k: m.unifi_saved()["discover"][k] for k in ("enabled", "mode", "at")}, {"enabled": True, "mode": "daily", "at": "01:00"})
chk("the file is private", stat.S_IMODE(os.stat(m.UNIF).st_mode), 0o600)
ids = [x["id"] for x in a.get("/api/unifi").get_json()["sites"]]
chk("they are listed without their keys", ("good-key" in json.dumps(a.get("/api/unifi").get_json()), [x["name"] for x in a.get("/api/unifi").get_json()["sites"]]), (False, ["Home", "Cabin"]))
chk("both start out waiting", [x["status"] for x in a.get("/api/unifi").get_json()["sites"]], ["waiting", "waiting"])
chk("the first site that knows a device wins; the second only gets what's left", cycle(), ["NAS"])
info = {x["name"]: x for x in a.get("/api/unifi").get_json()["sites"]}
chk("Home: connected, UniFi OS console, 3 devices", (info["Home"]["status"], info["Home"]["kind"], info["Home"]["version"], info["Home"]["devices"], info["Home"]["matched"]), ("connected", "UniFi OS console", "10.0.1", 3, 3))
chk("Cabin: connected, standalone path found, nothing of the list matched", (info["Cabin"]["status"], info["Cabin"]["kind"], info["Cabin"]["version"], info["Cabin"]["devices"], info["Cabin"]["matched"]), ("connected", "Network application", "9.4.2", 2, 0))
chk("both report when they last answered", all(isinstance(x["last_ok"], float) for x in info.values()), True)
chk("a blank key keeps the saved one", (put([{**one, "id": ids[0], "key": ""}, {**two, "id": ids[1], "key": ""}]).status_code, [x["id"] for x in a.get("/api/unifi").get_json()["sites"]]), (200, ids))
chk("and the sites still connect", (cycle(), st(ids[0])["ok"]), (["NAS"], True))
t = a.post("/api/unifi/test", json={"id": ids[1], "url": url(S2), "key": "", "site": "default"}).get_json()
chk("a site can be tried without saving, using the saved key", (t["ok"], t["version"], t["devices"], t["kind"]), (True, "9.4.2", 2, "Network application"))
chk("a wrong key is reported by the test", a.post("/api/unifi/test", json={"url": url(S2), "key": "nope", "site": "default"}).get_json(), {"ok": False, "error": "The controller refused the API key."})
chk("the test changes nothing", [x["name"] for x in a.get("/api/unifi").get_json()["sites"]], ["Home", "Cabin"])
S2.cfg["key"] = "changed"; cycle()
chk("one site failing leaves the other working", (st(ids[0])["ok"], st(ids[1])["ok"], last("Office AP")["cpu"]), (True, False, 4.8))
S2.cfg["key"] = "key-two"
ids = [x["id"] for x in a.get("/api/unifi").get_json()["sites"]]; a.put("/api/unifi", json={"sites": [{**one, "id": ids[0], "key": ""}]})
chk("a removed site is forgotten", (list(m.UF["state"]), [x["name"] for x in a.get("/api/unifi").get_json()["sites"]]), ([ids[0]], ["Home"]))

print("== finding new devices ==")
S1.cfg["devs"] += [dev("n1", "Lounge AP", "10.0.0.7", ["accessPoint"]), dev("n2", "Switch", "10.0.0.8", ["switching"]), dev("n3", "No address", "", []), dev("n4", "Bad", "not an ip!", [])]
a.put("/api/unifi", json={"sites": [{**one, "id": ids[0], "key": ""}, two]})
chk("a check across both sites finds what is new, names clashes by address, skips the unusable", (lambda r: (sorted(x["name"] for x in r.get_json()["added"]), r.get_json()["errors"]))(a.post("/api/unifi/discover")), (["Lounge AP", "Shed AP", "Switch (10.0.0.8)"], {}))
chk("they are in the device list", {d["name"]: d["host"] for d in m.devices()}["Lounge AP"], "10.0.0.7")
chk("devices found by a check remember that, and which site found them", {d["name"]: (d.get("source"), d.get("source_site")) for d in m.devices() if d["name"] in ("Lounge AP", "Shed AP")}, {"Lounge AP": ("unifi", m.unifi_sites()[0]["name"]), "Shed AP": ("unifi", m.unifi_sites()[1]["name"])})
chk("the dialog is told the address and site of each", {x["name"]: (x["host"], x["site"]) for x in (lambda: (a.delete("/api/devices/Shed AP"), a.post("/api/unifi/forget"), a.post("/api/unifi/discover").get_json()["added"])[2])()}, {"Shed AP": ("10.0.1.2", "Cabin")})
chk("a second check finds nothing new", a.post("/api/unifi/discover").get_json()["added"], [])
cycle(); dd2 = a.get("/api/data").get_json()
chk("with two sites the page gets their names and each device's site", (dd2["sites"], {x["name"]: x["site"] for x in dd2["devices"]}["Office AP"], {x["name"]: x["site"] for x in dd2["devices"]}["Shed AP"], {x["name"]: x["site"] for x in dd2["devices"]}["NAS"]), (["Home", "Cabin"], "Home", "Cabin", None))
a.delete("/api/devices/Lounge AP")
chk("a device removed by hand is not brought back", (a.post("/api/unifi/discover").get_json()["added"], a.get("/api/unifi").get_json()["ignored"]), ([], 1))
a.post("/api/devices", json={"name": "Lounge AP", "host": "10.0.0.7"})
chk("adding it again lifts that", a.get("/api/unifi").get_json()["ignored"], 0)
a.delete("/api/devices/Lounge AP"); a.post("/api/unifi/forget")
chk("forgetting the removed devices brings them back on the next check", (a.get("/api/unifi").get_json()["ignored"], [x["name"] for x in a.post("/api/unifi/discover").get_json()["added"]]), (0, ["Lounge AP"]))
S1.cfg["devs"].append(dev("n5", "Late AP", "10.0.0.9", ["accessPoint"]))
chk("an address already in the list under another name is left alone", a.post("/api/unifi/discover").get_json()["added"], [])
S2.cfg["key"] = "nope"
chk("a site that can't be read is reported, the others still checked", a.post("/api/unifi/discover").get_json()["errors"], {"Cabin": "The controller refused the API key."})
S2.cfg["key"] = "key-two"
m.dlock.acquire(); chk("a check already running is not started twice", a.post("/api/unifi/discover").status_code, 409); m.dlock.release()
chk("the last check is remembered", (a.get("/api/unifi").get_json()["discover"]["last_added"], isinstance(a.get("/api/unifi").get_json()["discover"]["last_run"], float)), ([], True))

print("== the schedule ==")
T = lambda *x: time.mktime((2026, 11, *x, 0, 0, -1)[:6] + (0, 0, -1))
dd = lambda **k: {"mode": "daily", "at": "01:00", "hours": 24, "last_run": None, **k}
chk("no clock, nothing due", m.next_due(dd(), T(25, 12)), None)
chk("daily: after today's run, the next is tomorrow at 1", m.next_due(dd(last_run=T(25, 1, 2)), T(25, 12)), T(26, 1))
chk("daily: before 1am, the next is today's 1am", m.next_due(dd(last_run=T(24, 1, 2)), T(25, 0, 30)), T(25, 1))
chk("daily: a missed run is due now", m.next_due(dd(last_run=T(23, 1, 2)), T(25, 12)) <= T(25, 12), True)
chk("every N hours counts from the last check", m.next_due(dd(mode="hours", hours=6, last_run=T(25, 8)), T(25, 9)), T(25, 14))
now = time.time(); chk("a different time of day works", m.next_due(dd(at="23:30", last_run=now), now) > now, True)
chk("a bad schedule is refused", (put([one], discover={"at": "25:00"}).status_code, put([one], discover={"hours": 0}).status_code, put([one], discover={"hours": "x"}).status_code), (400, 400, 400))
put([one], discover={"enabled": True, "mode": "hours", "hours": 6, "at": "03:15"})
dsc = a.get("/api/unifi").get_json()["discover"]
chk("a schedule can be saved", (dsc["enabled"], dsc["mode"], dsc["hours"], dsc["at"]), (True, "hours", 6, "03:15"))
chk("changing it restarts its clock", dsc["last_run"], None)
chk("with no clock the next time is not shown", dsc["next"], None)
S1.cfg["devs"].append(dev("n6", "Night AP", "10.0.0.10", ["accessPoint"]))
t0 = time.time(); m.dtick(t0)
chk("the first look only starts the clock", ([d["name"] for d in m.devices() if d["name"] == "Night AP"], abs(a.get("/api/unifi").get_json()["discover"]["last_run"] - t0) < 1), ([], True))
chk("not due yet", ([d["name"] for d in (m.dtick(t0 + 3600), m.devices())[1] if d["name"] == "Night AP"]), [])
m.dtick(t0 + 6 * 3600 + 5)
chk("when due, it adds the new devices", [d["name"] for d in m.devices() if d["name"] == "Night AP"], ["Night AP"])
chk("and the next time is six hours on", abs(a.get("/api/unifi").get_json()["discover"]["next"] - (a.get("/api/unifi").get_json()["discover"]["last_run"] + 6 * 3600)) < 1, True)
put([one], discover={"enabled": False}); S1.cfg["devs"].append(dev("n7", "Off AP", "10.0.0.11", ["accessPoint"])); m.dtick(time.time() + 99 * 3600)
chk("switched off, nothing is added on a schedule", [d["name"] for d in m.devices() if d["name"] == "Off AP"], [])
chk("but a manual check still works", [x["name"] for x in a.post("/api/unifi/discover").get_json()["added"]], ["Off AP"])

print("== a gateway is known by its LAN address, not its WAN one ==")
gw = dev("gw-id", "Firewall", "8.8.4.4", ["switching"]); gw["model"] = "UDM-Pro"
S1.cfg["devs"] = [gw]; S1.cfg["lan"] = "10.0.0.1"; m.UF["lan"].clear(); put([one])
for d in m.devices(): a.delete("/api/devices/" + d["name"])
a.post("/api/unifi/forget")
F = lambda: {d["name"]: d for d in m.devices()}["Firewall"]
chk("discovery adds the LAN address of the default network", [x["host"] for x in a.post("/api/unifi/discover").get_json()["added"]], ["10.0.0.1"])
chk("and statistics still arrive", (cycle(), last("Firewall")["cpu"]), ([], 4.8))
m.save_items("devices", [{"name": "Firewall", "host": "8.8.4.4", "source": "unifi"}]); cycle()
chk("an entry saved with the WAN address is moved", F()["host"], "10.0.0.1")
m.save_items("devices", [{"name": "Firewall", "host": "1.1.1.1", "source": "unifi"}]); cycle()
chk("so is one whose WAN address has since changed", F()["host"], "10.0.0.1")
a.put("/api/devices/Firewall", json={"name": "Firewall", "host": "10.0.20.1"}); cycle()
chk("an address set by hand stays, with statistics", (F()["host"], last("Firewall")["cpu"]), ("10.0.20.1", 4.8))
chk("and discovery doesn't add it twice", a.post("/api/unifi/discover").get_json()["added"], [])
chk("a backup keeps the link", m.bk_items("devices.json", [F()], False)[0].get("unifi_id"), "gw-id")
a.delete("/api/devices/Firewall")
chk("removed by hand, it stays removed", a.post("/api/unifi/discover").get_json()["added"], [])
a.post("/api/unifi/forget"); S1.cfg["lan"] = None; m.UF["lan"].clear()
r = a.post("/api/unifi/discover").get_json()
chk("with no LAN address the WAN one is never stored, and it says why", (r["added"], "LAN address" in r["errors"].get("Home", "")), ([], True))
m.ssh_run = lambda d: (_ for _ in ()).throw(AssertionError("SSH was tried"))
m.poll({"name": "Far", "host": "8.8.4.4", "source": "unifi"})
chk("no SSH to a public address", "public address" in last("Far")["error"], True)
put([one])

print("== the old way still works alongside ==")
os.environ.update(UNIFI_URL=url(S2), UNIFI_API_KEY="key-two")
chk("env vars are one more site, listed as such, last", [(x["name"], x["env"]) for x in a.get("/api/unifi").get_json()["sites"]], [("Home", False), ("Environment", True)])
chk("a saved site can't take the environment's name", put([{**one, "name": "environment"}]).status_code, 400)
print(f"{bad[0] - bad[1]}/{bad[0]} passed"); sys.exit(1 if bad[1] else 0)
