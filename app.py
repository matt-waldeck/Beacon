import base64, errno, ftplib, functools, hashlib, io, ipaddress, json, os, queue, re, secrets, shutil, smtplib, socket, sqlite3, ssl, subprocess, threading, time, unicodedata, urllib.error, urllib.parse, urllib.request, zipfile, zlib
from concurrent.futures import ThreadPoolExecutor
import datetime as _dt
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import jwt
import paramiko
from flask import Flask, g, jsonify, redirect, request, send_file, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

DATA = os.environ.get("DATA_DIR", "/data")
VERSION = "1.1.2"
CFG, SET, DB, DEV, SRV, UNIF = (os.path.join(DATA, n) for n in ("config.json", "settings.json", "stats.db", "devices.json", "servers.json", "unifi.json"))
# Read-only /proc reads work on every UniFi device; mca-dump adds model/firmware/client count where present.
CMD = "for f in uptime loadavg meminfo stat net/dev; do echo @@$f; cat /proc/$f; done; echo @@mca; mca-dump 2>/dev/null"
app, wake, swake, dblock, prev = Flask(__name__), threading.Event(), threading.Event(), threading.Lock(), {}
jlock = threading.RLock()  # one change to the settings files at a time


def locked(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        with jlock:
            return fn(*a, **k)
    return wrapper


def read_json(path, default):  # a damaged file is restored from its backup instead of stopping the app
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except ValueError:
        try:
            with open(path + ".bak") as f:
                good = json.load(f)
        except (OSError, ValueError):
            print(f"WARNING: {path} is damaged and has no usable backup", flush=True)
            return default
        shutil.copyfile(path + ".bak", path)
        print(f"WARNING: {path} was damaged and has been restored from its backup", flush=True)
        return good


def write_json(path, obj, **kw):  # write beside, then swap in, so a crash can't leave half a file; keep a copy as .bak
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, **kw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    shutil.copyfile(path, path + ".bak")


def write_private(path, obj, **kw):  # like write_json, but never readable by other users on the host
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(obj, f, **kw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    with open(path, "rb") as src, os.fdopen(os.open(path + ".bak", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:  # not copyfile: that would make it readable by others for a moment
        shutil.copyfileobj(src, out)
    os.chmod(path + ".bak", 0o600)


def cfg():
    c = read_json(CFG, {})  # config.json is optional
    return c if isinstance(c, dict) else {}


def env_ssh():
    m = {"user": "SSH_USER", "password": "SSH_PASSWORD", "key_file": "SSH_KEY_FILE", "port": "SSH_PORT"}
    e = {k: os.environ[v] for k, v in m.items() if os.environ.get(v)}
    if "port" in e:
        try:
            e["port"] = int(e["port"])
        except ValueError:
            print("WARNING: SSH_PORT is not a number, ignoring it", flush=True)
            del e["port"]
    return e


PATHS = {"devices": DEV, "servers": SRV}


def items(kind):
    lst = read_json(PATHS[kind], None)
    if not isinstance(lst, list):
        seed = cfg().get("devices", [])  # first run: devices seed from config.json
        return [{**d, "source": "config"} if isinstance(d, dict) else d for d in seed] if kind == "devices" and isinstance(seed, list) else []
    return lst


def save_items(kind, lst):
    write_json(PATHS[kind], lst, indent=2)


def devices():
    return items("devices")


def whole(v, default, lo, hi):  # a hand-edited or damaged setting falls back to its default instead of breaking every request
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def conf():
    s = read_json(SET, {})
    s = s if isinstance(s, dict) else {}
    return {"interval": whole(s.get("interval", cfg().get("interval", 30)), 30, 5, 3600), "server_interval": whole(s.get("server_interval", 15), 15, 5, 3600), "guest": bool(s.get("guest", False)), "idle_minutes": whole(s.get("idle_minutes", 10), 10, 0, 1440), "max_attempts": whole(s.get("max_attempts", 5), 5, 1, 20), "retention_days": s.get("retention_days"), "icon_source": s.get("icon_source") if s.get("icon_source") in ICON_SOURCES else DEFAULT_ICONS}


def interval():
    return conf()["interval"]


def sql(q, a=()):
    with dblock:
        db = sqlite3.connect(DB)
        try:
            rows = db.execute(q, a).fetchall()
            db.commit()
            return rows
        finally:
            db.close()


METRICS = ("cpu", "mem", "load", "rx", "tx", "clients", "poe")  # numbers kept in their own columns so long graphs are quick


def migrate():
    sql("CREATE TABLE IF NOT EXISTS samples (dev TEXT, ts REAL, data TEXT)")
    sql("CREATE INDEX IF NOT EXISTS i ON samples (dev, ts)")
    sql("CREATE TABLE IF NOT EXISTS pings (dev TEXT, ts REAL, ms REAL)")
    sql("CREATE INDEX IF NOT EXISTS pi ON pings (dev, ts)")
    have = {r[1] for r in sql("PRAGMA table_info(samples)")}
    for k in METRICS:
        if "m_" + k not in have:
            sql(f"ALTER TABLE samples ADD COLUMN m_{k} REAL")
    if sql("PRAGMA user_version")[0][0] < 1:  # one time: copy the numbers out of the stored samples
        sql("UPDATE samples SET " + ", ".join(f"m_{k} = json_extract(data, '$.{k}')" for k in METRICS) + " WHERE json_extract(data, '$.error') IS NULL")
        sql("PRAGMA user_version = 1")


def save_sample(name, r, notify=True):  # notify=False: the controller is to blame, and it gets its own message
    sql("INSERT INTO samples (dev, ts, data, " + ", ".join("m_" + k for k in METRICS) + ") VALUES (?,?,?," + ",".join("?" * len(METRICS)) + ")",
        (name, r["ts"], json.dumps(r), *(r.get(k) for k in METRICS)))
    if isinstance(r.get("kind"), str):
        KINDS[name] = r["kind"]
    if notify:
        watch("device", name, "error" not in r, r.get("error", ""))


def retention():  # days of history to keep: Settings first, then config.json, then 7
    s = read_json(SET, {})
    for v in (s.get("retention_days") if isinstance(s, dict) else None, cfg().get("retention_days"), 7):
        try:
            return max(1, min(365, int(v)))
        except (TypeError, ValueError):
            continue


def prune():
    cutoff = time.time() - 86400 * retention()
    sql("DELETE FROM samples WHERE ts < ?", (cutoff,))
    sql("DELETE FROM pings WHERE ts < ?", (cutoff,))


def long_samples(name, mins):  # a long range: averaged into about 300 steps, plus the newest real sample so the details stay current
    b = max(60, mins * 60 // 300)
    rows = sql("SELECT CAST(ts / ? AS INTEGER) k, " + ", ".join(f"AVG(m_{k})" for k in METRICS) + " FROM samples WHERE dev=? AND ts>? GROUP BY k ORDER BY k", (b, name, time.time() - mins * 60))
    out = []
    for row in rows:
        r = {"ts": row[0] * b + b // 2}  # steps line up across devices, so combined graphs add up
        r.update({k: round(v, 2) for k, v in zip(METRICS, row[1:]) if v is not None})
        if len(r) > 1:
            out.append(r)
    last = sql("SELECT data FROM samples WHERE dev=? ORDER BY ts DESC LIMIT 1", (name,))
    return out + ([json.loads(last[0][0])] if last else [])


def long_pings(name, mins):
    b = max(60, mins * 60 // 300)
    rows = sql("SELECT CAST(ts / ? AS INTEGER) k, AVG(ms), MAX(ms), COUNT(*), SUM(ms IS NULL) FROM pings WHERE dev=? AND ts>? GROUP BY k ORDER BY k", (b, name, time.time() - mins * 60))
    out = [{"ts": k * b + b // 2, "ms": None if a is None else round(a, 2), "max": mx, "n": n, "d": d} for k, a, mx, n, d in rows]
    last = sql("SELECT ts, ms FROM pings WHERE dev=? ORDER BY ts DESC LIMIT 1", (name,))
    return out + ([{"ts": last[0][0], "ms": last[0][1], "max": last[0][1], "n": 1, "d": int(last[0][1] is None)}] if last else [])


KNOWN_HOSTS, hklock = os.path.join(DATA, "known_hosts"), threading.Lock()


class TrustFirst(paramiko.MissingHostKeyPolicy):
    """Trust a device the first time it is seen and remember its key; after that only that key is accepted."""
    def missing_host_key(self, client, hostname, key):
        with hklock:  # several devices are polled at once; each one re-reads the file so no addition is lost
            hk = paramiko.HostKeys()
            if os.path.exists(KNOWN_HOSTS):
                hk.load(KNOWN_HOSTS)
            old = hk.lookup(hostname)
            if old:  # already known under another key type: a mismatch, not a first visit
                raise paramiko.BadHostKeyException(hostname, key, next(iter(old.values())))
            hk.add(hostname, key.get_name(), key)
            hk.save(KNOWN_HOSTS)
            os.chmod(KNOWN_HOSTS, 0o600)
        client._host_keys.add(hostname, key.get_name(), key)  # lets this connection carry on


def ssh_run(d):
    if "user" not in d:
        raise ValueError("No SSH user set: use SSH_USER or the ssh block in config.json.")
    c = paramiko.SSHClient()
    with hklock:
        if os.path.exists(KNOWN_HOSTS):
            c.load_host_keys(KNOWN_HOSTS)
    c.set_missing_host_key_policy(TrustFirst())
    c.connect(d["host"], port=d.get("port", 22), username=d["user"], password=d.get("password"),
              key_filename=d.get("key_file"), timeout=8, look_for_keys=False, allow_agent=False)
    try:
        return c.exec_command(CMD, timeout=20)[1].read().decode(errors="replace")
    finally:
        c.close()


KINDS = {}  # device name -> "ap" | "switch" | "gateway" | "" (what the latest sample said it is), so the Type filter still works while a device is down


def dev_kind(model, feats=None):  # "ap", "switch", "gateway" or "" (unknown): from the model name, which both the API and mca-dump report, else from the controller's feature list
    m = re.sub(r"[^A-Z0-9]", "", str(model or "").upper())
    if m.startswith(("UDM", "UDR", "UDW", "UXG", "UCG", "UGW", "USG")):
        return "gateway"
    if m.startswith("US"):
        return "switch"
    if m.startswith(("UAP", "UAL", "UAE", "U5", "U6", "U7", "U8", "UWB", "E7", "BZ")):
        return "ap"
    feats = feats if isinstance(feats, list) else []
    return "ap" if "accessPoint" in feats else "switch" if "switching" in feats else ""


def mca(raw):  # what mca-dump adds: model, firmware, AP client counts by band, PoE draw. Any odd shape just means fewer extras.
    r = {}
    try:
        m = json.loads(raw)
        r.update(model=m.get("model"), version=m.get("version"), kind=dev_kind(m.get("model")))
        if "vap_table" in m:  # APs only
            r["clients"] = sum(v.get("num_sta", 0) for v in m["vap_table"])
            bands = {}
            for v in m["vap_table"]:  # radio codes: ng = 2.4 GHz, na = 5 GHz, 6e = 6 GHz
                b = {"ng": "2.4", "na": "5", "6e": "6"}.get(v.get("radio"))
                if b:
                    bands[b] = bands.get(b, 0) + v.get("num_sta", 0)
            if bands:
                r["bands"] = bands
        ports = [p for p in m.get("port_table", []) if "poe_power" in p]
        if ports:  # only PoE-capable devices report this; otherwise the field is left out
            r["poe"] = round(sum(float(p["poe_power"] or 0) for p in ports), 1)
    except (ValueError, AttributeError, TypeError):
        pass
    return r


def parse(out, d):
    s = dict(re.findall(r"@@(\S+)\n(.*?)(?=\n@@|\Z)", out, re.S))
    mem = {k: int(v) for k, v in re.findall(r"(\w+):\s+(\d+)", s["meminfo"])}
    avail = mem.get("MemAvailable", mem["MemFree"] + mem.get("Buffers", 0) + mem.get("Cached", 0))
    cpu = list(map(int, s["stat"].split("\n")[0].split()[1:]))
    idle, total = cpu[3] + cpu[4], sum(cpu)
    rx = tx = 0
    for line in s["net/dev"].split("\n")[2:]:
        name, _, vals = line.partition(":")
        if re.match(d.get("ifaces", r"eth\d+$"), name.strip()):  # per-device regex; avoids double-counting bridges
            v = vals.split()
            rx, tx = rx + int(v[0]), tx + int(v[8])
    now, p = time.time(), prev.get(d["name"])
    r = {"ts": now, "uptime": float(s["uptime"].split()[0]), "load": float(s["loadavg"].split()[0]),
         "mem": round(100 * (1 - avail / mem["MemTotal"]), 1), "cpu": None, "rx": None, "tx": None}
    if p and now > p["ts"] and total > p["total"]:
        dt = now - p["ts"]
        r["cpu"] = round(100 * (1 - (idle - p["idle"]) / (total - p["total"])), 1)
        r["rx"] = max(0, round(8 * (rx - p["rx"]) / dt))
        r["tx"] = max(0, round(8 * (tx - p["tx"]) / dt))
    prev[d["name"]] = {"ts": now, "idle": idle, "total": total, "rx": rx, "tx": tx}
    r.update(mca(s.get("mca", "")))
    return r


HOSTKEY_MSG = "The device's SSH host key has changed, so Beacon did not connect. If you reset or updated the device, use Settings > Security > Forget SSH host keys."


def poll(d):
    if d.get("source") == "unifi" and public_ip(d["host"]):  # discovered by WAN address: don't send the SSH login out over the internet
        return save_sample(d["name"], {"ts": time.time(), "error": "This is a public address, so Beacon won't try SSH on it. Edit the device and enter its LAN IP."})
    try:
        r = parse(ssh_run(d), d)
    except (KeyError, IndexError):
        r = {"ts": time.time(), "error": "Unexpected reply from the device. Is it a UniFi (Linux) device?"}
    except paramiko.BadHostKeyException:  # nothing was sent: the password is only offered once the key is accepted
        r = {"ts": time.time(), "error": HOSTKEY_MSG}
    except Exception as e:
        r = {"ts": time.time(), "error": str(e)[:200]}
    save_sample(d["name"], r)


# ---- UniFi Network API: the official Integration API with an API key, for as many controllers ("sites") as you like, set up in Settings > UniFi
# (or one more from UNIFI_URL and UNIFI_API_KEY). With none set up everything is polled over SSH as before.
RATE_MUL = 1  # the API's uplink rates are read as bits per second (a third-party client documents them so; UniFi's own spec doesn't say). Use 8 if they turn out to be bytes.
API_NAMES = {}  # device name -> id of the site that answered for it last cycle
UF = {"conn": {}, "state": {}, "lan": {}}  # per site id: where its API lives and how the last check went
dlock = threading.Lock()  # one device check at a time


class UnifiError(Exception):
    pass


def norm_url(u):
    u = str(u).strip().rstrip("/")
    if u and "://" not in u:
        u = "https://" + u
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError("Enter the controller's address, like https://192.168.1.1.")
    return u


def unifi_raw():
    j = read_json(UNIF, {})
    return j if isinstance(j, dict) else {}


def unifi_saved():  # the saved sites and device-check schedule, tidied so a hand-edited file can't break anything
    j = unifi_raw()
    sites = [{"id": str(x["id"]), "name": str(x.get("name") or x["url"])[:40], "url": str(x["url"]), "key": str(x["key"]), "site": str(x.get("site") or "default"), "verify": x.get("verify") is True}
             for x in (j.get("sites") if isinstance(j.get("sites"), list) else []) if isinstance(x, dict) and x.get("id") and x.get("url") and x.get("key")]
    d = j.get("discover") if isinstance(j.get("discover"), dict) else {}
    at, last = str(d.get("at", "")), d.get("last_run")
    disc = {"enabled": d.get("enabled") is not False, "mode": "hours" if d.get("mode") == "hours" else "daily", "hours": whole(d.get("hours", 24), 24, 1, 168),
            "at": at if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at) else "01:00", "last_run": last if isinstance(last, (int, float)) else None,
            "last_added": [str(n) for n in d["last_added"]][:50] if isinstance(d.get("last_added"), list) else [], "last_errors": d["last_errors"] if isinstance(d.get("last_errors"), dict) else {}}
    return {"sites": sites, "discover": disc, "ignored": [str(i) for i in j["ignored"]] if isinstance(j.get("ignored"), list) else []}


def unifi_env():  # the first way of setting this up: UNIFI_URL and UNIFI_API_KEY in the environment count as one more site
    url, key = os.environ.get("UNIFI_URL", "").strip(), os.environ.get("UNIFI_API_KEY", "").strip()
    try:
        url = norm_url(url) if url and key else ""
    except ValueError:
        url = ""
    return {"id": "env", "name": "Environment", "url": url, "key": key, "site": os.environ.get("UNIFI_SITE", "").strip() or "default", "verify": flag("UNIFI_VERIFY_TLS"), "env": True} if url else None


def unifi_sites():
    env = unifi_env()
    return [{**x, "env": False} for x in unifi_saved()["sites"]] + ([env] if env else [])


def addr(host):
    try:
        return socket.gethostbyname(host)
    except OSError:
        return host


def unreachable(url, e):  # says where Beacon looked and, for the usual mistakes, what to change
    u = urllib.parse.urlparse(url)
    host, port = u.hostname or "?", u.port or (443 if u.scheme == "https" else 80)
    why, at = getattr(e, "reason", e), f"{host}:{port}"
    if isinstance(why, ConnectionRefusedError):
        return f"Connection refused at {at}. Use the port of your UniFi OS Server's local web UI (usually 11443)." + (" In Docker, localhost is Beacon's own container." if host in ("localhost", "127.0.0.1", "::1") else "")
    if "WRONG_VERSION_NUMBER" in str(why):
        return f"{at} answered in plain HTTP. Try http://{at}."
    if isinstance(why, (TimeoutError, socket.timeout)):
        return f"No answer from {at}. Check the address and that Beacon can reach it."
    return f"Could not reach {at}: {str(why)[:150]}"


class SameHostRedirects(urllib.request.HTTPRedirectHandler):  # a redirect to another host doesn't take an API key or access token along
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        r = super().redirect_request(req, fp, code, msg, headers, newurl)
        if r is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            for h in ("X-api-key", "Authorization"):
                r.headers.pop(h, None)
                r.unredirected_hdrs.pop(h, None)
        return r


def open_nocreds(req, ctx, timeout=10):  # urlopen, minus handing credentials to another host
    return urllib.request.build_opener(SameHostRedirects, urllib.request.HTTPSHandler(context=ctx)).open(req, timeout=timeout)


def unifi_get(c, base, path, params=None):
    ctx = ssl.create_default_context()
    if not c["verify"]:  # most controllers use a self-signed certificate
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    req = urllib.request.Request(base + path + ("?" + urllib.parse.urlencode(params) if params else ""), headers={"X-API-KEY": c["key"], "Accept": "application/json"})
    try:
        with open_nocreds(req, ctx) as f:
            return json.load(f)
    except urllib.error.HTTPError as e:
        raise UnifiError("The controller refused the API key." if e.code in (401, 403) else f"The controller answered HTTP {e.code} for {path}.")
    except ValueError:
        raise UnifiError("The controller's reply was not JSON. Check UNIFI_URL.")
    except OSError as e:
        raise UnifiError(unreachable(req.full_url, e))


def unifi_all(c, base, path, params=None):  # every page of a list
    out = []
    while True:
        page = unifi_get(c, base, path, {**(params or {}), "offset": len(out), "limit": 200})
        if not isinstance(page, dict):
            raise UnifiError("The controller's reply wasn't what its API documents.")
        out += page.get("data") or []
        total = page.get("totalCount")
        if not page.get("data") or len(out) >= (total if isinstance(total, int) else 0) or len(out) >= 20000:
            return out


def unifi_connect(c, cache=True):  # finds the API's base path and the site, then remembers them until the address or site changes -> (base, site id, version, kind)
    key, hit = (c["url"], c["site"]), UF["conn"].get(c["id"])
    if cache and hit and hit[0] == key:
        return hit[1:]
    path = urllib.parse.urlparse(c["url"]).path
    errs = []
    for base in [c["url"]] if "integration" in path else [c["url"] + "/proxy/network/integration", c["url"] + "/integration"]:  # UniFi OS consoles and standalone installs differ
        try:
            ver = unifi_get(c, base, "/v1/info").get("applicationVersion", "")
            break
        except UnifiError as e:
            errs.append(e)
    else:
        raise next((e for e in errs if "HTTP 404" not in str(e)), errs[-1])
    sites, want = unifi_all(c, base, "/v1/sites"), c["site"].lower()
    site = next((x for x in sites if want in (x["id"].lower(), str(x.get("internalReference", "")).lower(), str(x.get("name", "")).lower())), None)
    if not site:
        raise UnifiError(f"Site '{c['site']}' was not found. The controller has: " + ", ".join(str(x.get("internalReference") or x.get("name")) for x in sites) + ".")
    kind = "UniFi OS console" if "/proxy/network" in base else "Network application"  # inferred from which path answered; the API doesn't say
    if cache:
        UF["conn"][c["id"]] = (key, base, site["id"], ver, kind)
    return base, site["id"], ver, kind


def public_ip(h):  # a literal internet address (a hostname or a private address is not)
    try:
        return ipaddress.ip_address(h).is_global
    except ValueError:
        return False


def lan_ip(c, base, site):  # the gateway's own address on the main network, from the site's network list; "" when the controller can't say
    key, hit = (base, site), UF["lan"].get(c["id"])
    if hit and hit[0] == key and time.time() - hit[2] < (3600 if hit[1] else 300):
        return hit[1]
    found = ""
    try:
        nets = [n for n in unifi_all(c, base, f"/v1/sites/{site}/networks") if n.get("management") == "GATEWAY" and n.get("enabled") is not False]
        for n in sorted(nets, key=lambda n: (not n.get("default"), whole(n.get("vlanId"), 9999, 0, 9999))):  # the default network first, then the lowest VLAN
            v4 = unifi_get(c, base, f"/v1/sites/{site}/networks/{n['id']}").get("ipv4Configuration")
            try:
                ip = ipaddress.IPv4Address(str((v4 or {}).get("hostIpAddress")))
            except ValueError:
                continue
            if ip.is_private:
                found = str(ip)
                break
    except (UnifiError, KeyError, TypeError, AttributeError):
        pass  # older Network versions have no network list; the device list still works
    UF["lan"][c["id"]] = (key, found, time.time())
    return found


def unifi_devices(c, base, site):  # the controller's device list. It gives a gateway's WAN address, so that is swapped for its LAN one (the old one is kept as wanIp)
    out = unifi_all(c, base, f"/v1/sites/{site}/devices")
    for x in out:
        if dev_kind(x.get("model"), x.get("features")) == "gateway":
            wan = x.get("ipAddress") or ""
            lan = lan_ip(c, base, site)
            x.update(gateway=True, wanIp=wan, lan=bool(lan), ipAddress=lan or ("" if public_ip(wan) else wan))  # never hand on a public address
    return out


def link(c, mine):  # remembers which controller device each entry is, so its address can be changed, and moves a gateway off its WAN address
    with jlock:
        lst, changed = items("devices"), False
        for d in lst:
            x = mine.get(d["name"])
            if not x:
                continue
            new = {**d, "unifi_id": x["id"], "unifi_site": c["id"]}
            if x.get("gateway"):
                new["gateway"] = True
                if x["lan"] and d.get("source") == "unifi" and (d["host"] == x["wanIp"] or public_ip(d["host"])):
                    new["host"] = x["ipAddress"]
            if new != d:
                d.update(new)
                changed = True
        if changed:
            save_items("devices", lst)


def unifi_read(c, devs, ex):  # {device name: (controller's device record, its latest statistics or an error text, wireless client count or None)}
    base, site, ver, kind = unifi_connect(c)
    found = unifi_devices(c, base, site)
    ids = {x["id"]: x for x in found}
    ctl = {x["wanIp"]: x for x in found if x.get("wanIp")}  # entries saved with a gateway's WAN address still match
    ctl.update({x["ipAddress"]: x for x in found if x.get("ipAddress")})
    live = {s["id"] for s in unifi_sites()}
    mine = {}
    for d in devs:  # matched by the controller's own id once known, else by IP address
        x = ids.get(d.get("unifi_id"))
        if not x and (d.get("unifi_site") not in live or d.get("unifi_site") == c["id"]):  # another site's device may share a LAN address
            x = ctl.get(addr(d["host"]))
            if not x and public_ip(d["host"]):  # a gateway whose WAN address has changed since it was added
                x = next((g for g in found if g.get("gateway") and g.get("name") == d["name"]), None)
        if x:
            mine[d["name"]] = x
    link(c, mine)
    def stats(name):
        try:
            return unifi_get(c, base, f"/v1/sites/{site}/devices/{mine[name]['id']}/statistics/latest")
        except UnifiError as e:
            return str(e)
    got, counts, warn = dict(zip(mine, ex.map(stats, mine))), {}, ""
    ap = lambda x: "accessPoint" in x.get("features", [])
    if any(ap(x) for x in mine.values()):  # one list of wireless clients, counted per access point
        try:
            for cl in unifi_all(c, base, f"/v1/sites/{site}/clients", {"filter": "type.eq('WIRELESS')"}):
                counts[cl.get("uplinkDeviceId")] = counts.get(cl.get("uplinkDeviceId"), 0) + 1
        except UnifiError as e:
            warn = "Client counts are missing: " + str(e)
    now = time.time()
    UF["state"][c["id"]] = {"ok": True, "version": ver, "kind": kind, "devices": len(found), "matched": len(mine), "warn": warn, "last_ok": now, "ts": now}
    return {n: (x, got[n], counts.get(x["id"], 0) if ap(x) and not warn else None) for n, x in mine.items()}


def api_sample(x, st):
    now = time.time()
    if x.get("state") != "ONLINE":
        return {"ts": now, "error": "The controller reports this device as " + str(x.get("state", "unknown")).replace("_", " ").lower() + "."}
    if isinstance(st, str):
        return {"ts": now, "error": "UniFi API: " + st}
    up = st.get("uplink") if isinstance(st.get("uplink"), dict) else {}
    def num(v, n=1):  # a number, or None for anything else
        try:
            return None if v is None or isinstance(v, bool) else round(float(v), n)
        except (TypeError, ValueError, OverflowError):
            return None
    return {"ts": now, "uptime": num(st.get("uptimeSec"), 0), "load": num(st.get("loadAverage1Min"), 2), "mem": num(st.get("memoryUtilizationPct")), "cpu": num(st.get("cpuUtilizationPct")),
            "rx": num(up.get("rxRateBps") and num(up["rxRateBps"], 6) * RATE_MUL, 0), "tx": num(up.get("txRateBps") and num(up["txRateBps"], 6) * RATE_MUL, 0), "model": x.get("model"), "version": x.get("firmwareVersion"), "kind": dev_kind(x.get("model"), x.get("features"))}


def poll_unifi(devs, ex):  # saves a sample for every device a site knows about and returns the rest, which are polled over SSH
    got, names, rest = {}, {}, devs
    for c in unifi_sites():  # the first site that knows a device wins
        try:
            part = unifi_read(c, rest, ex)
        except (UnifiError, KeyError, TypeError, AttributeError) as e:
            msg = str(e) if isinstance(e, UnifiError) else "Unexpected reply from the controller."
            UF["state"][c["id"]] = {**UF["state"].get(c["id"], {}), "ok": False, "error": msg, "ts": time.time()}
            watch("unifi", c["name"], False, msg)
            for d in rest:  # during an outage the devices it answered for last time show the problem; the others carry on over SSH
                if API_NAMES.get(d["name"]) == c["id"]:
                    names[d["name"]] = c["id"]
                    save_sample(d["name"], {"ts": time.time(), "error": f"UniFi API ({c['name']}): {msg}"}, notify=False)
            rest = [d for d in rest if d["name"] not in names]
            continue
        watch("unifi", c["name"], True)
        got.update(part)
        names.update({n: c["id"] for n in part})
        rest = [d for d in rest if d["name"] not in part]
    API_NAMES.clear()
    API_NAMES.update(names)
    for k in [k for k in UF["state"] if k not in {c["id"] for c in unifi_sites()}]:  # a removed site is forgotten
        UF["state"].pop(k, None)
        UF["conn"].pop(k, None)
        UF["lan"].pop(k, None)
    notify_prune("unifi", {c["name"] for c in unifi_sites()})

    def one(name):
        try:
            x, st, n = got[name]
            r = api_sample(x, st)
            if n is not None and "error" not in r:
                r["clients"] = n
            save_sample(name, r)
        except Exception as e:  # one device's odd data doesn't stop the others
            print(f"UniFi sample for {name} failed: {e!r}", flush=True)
    list(ex.map(one, got))
    return rest


# ---- finding new devices: the sites' device lists are added to the device list by hand or on a schedule
def ignore(host, on):  # hosts removed from the list by hand are skipped by the device check until they are added back
    if not unifi_sites():
        return
    ip = addr(host)
    with jlock:
        j = unifi_raw()
        ig = set(j.get("ignored") if isinstance(j.get("ignored"), list) else [])
        if (ip in ig) != on:
            ig.add(ip) if on else ig.discard(ip)
            j["ignored"] = sorted(ig)
            write_private(UNIF, j)


def discover():  # adds devices the sites know about that aren't in the list yet -> ([{name, host, site} added], {site name: error})
    found, errs = [], {}
    for c in unifi_sites():
        try:
            base, site, ver, kind = unifi_connect(c)
            found += [(c, x) for x in unifi_devices(c, base, site)]
        except (UnifiError, KeyError, TypeError, AttributeError) as e:
            errs[c["name"]] = str(e) if isinstance(e, UnifiError) else "Unexpected reply from the controller."
    added = []
    with jlock:
        lst, skip = items("devices"), set(unifi_saved()["ignored"])
        ids, names = {d.get("unifi_id") for d in lst}, {d["name"] for d in lst}
        known = {}  # address -> the site it was matched to, if any
        for d in lst:
            known[addr(d["host"])] = d.get("unifi_site")
        for c, x in found:
            site, ip, i = c["name"], x.get("ipAddress"), x.get("id")
            if i in ids or i in skip or x.get("wanIp") in skip or x.get("wanIp") in known:
                continue
            if not ip:
                if x.get("gateway") and str(x.get("name"))[:60] not in names:
                    errs.setdefault(site, f"{x.get('name') or 'The gateway'} wasn't added: the controller didn't give its LAN address. Add it by hand under the same name.")
                continue
            taken = ip in known and not (x.get("gateway") and known[ip] not in (None, c["id"]))  # two sites' gateways can both be 192.168.1.1
            if taken or ip in skip or not HOST.match(ip):
                continue
            name = (str(x.get("name") or x.get("model") or ip).strip() or ip)[:60]
            if name in names:  # a clash: tell them apart by address, and by site if that isn't enough
                name = f"{name[:50]} ({ip})"
                if name in names:
                    name = f"{name[:45]} ({site[:12]})"
            lst.append({"name": name, "host": ip, "source": "unifi", "source_site": site, **({"unifi_id": i, "unifi_site": c["id"]} if i else {}), **({"gateway": True} if x.get("gateway") else {})})
            known[ip] = c["id"]
            ids.add(i)
            names.add(name)
            added.append({"name": name, "host": ip, "site": site})
        if added:
            save_items("devices", lst)
            wake.set()
    return added, errs


def run_discovery():  # one device check, remembered in the settings file; None when another is already running
    if not dlock.acquire(False):
        return None
    try:
        added, errs = discover()
        with jlock:
            j = unifi_raw()
            j["discover"] = {**(j["discover"] if isinstance(j.get("discover"), dict) else {}), "last_run": time.time(), "last_added": [a["name"] for a in added], "last_errors": errs}
            write_private(UNIF, j)
        return added, errs
    finally:
        dlock.release()


def slot(at, now, days=0):  # the daily time HH:MM (server time) on today's date, moved by days
    h, m = map(int, at.split(":"))
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + days, h, m, 0, 0, 0, -1))


def next_due(d, now):  # when the next automatic check is due (a time in the past means due now); None until the clock has started
    last = d["last_run"]
    if last is None:
        return None
    if d["mode"] == "hours":
        return last + d["hours"] * 3600
    today = slot(d["at"], now)
    prev = today if today <= now else slot(d["at"], now, -1)  # the most recent scheduled time
    if last < prev:
        return prev  # missed (the container was down, say): due now
    return slot(d["at"], now, 1) if today <= now else today


def dtick(now):  # one look at the schedule
    d = unifi_saved()["discover"]
    if not (d["enabled"] and unifi_sites()):
        return
    if d["last_run"] is None:  # starts the clock: the first automatic check is the next scheduled time, not right away
        with jlock:
            j = unifi_raw()
            j["discover"] = {**(j["discover"] if isinstance(j.get("discover"), dict) else {}), "last_run": now}
            write_private(UNIF, j)
    elif next_due(d, now) <= now:
        run_discovery()


def dloop():
    while True:
        time.sleep(30)
        try:
            dtick(time.time())
        except Exception as e:
            print("device check error:", e, flush=True)


def loop():
    sql("CREATE TABLE IF NOT EXISTS samples (dev TEXT, ts REAL, data TEXT)")
    sql("CREATE INDEX IF NOT EXISTS i ON samples (dev, ts)")
    while True:
        t0 = time.time()
        try:
            shared = {**cfg().get("ssh", {}), **env_ssh()}  # config.json "ssh" block, overridden by SSH_* env vars; a device's own keys win
            devs = [{**shared, **d} for d in devices()]
            with ThreadPoolExecutor(8) as ex:
                if unifi_sites():
                    devs = poll_unifi(devs, ex)
                list(ex.map(poll, devs))
            prune()
            notify_prune("device", {d["name"] for d in devices()})
        except Exception as e:
            print("poll error:", e, flush=True)
        wake.wait(max(1, interval() - (time.time() - t0)))
        wake.clear()


@app.get("/")
def index():
    return send_file("index.html")


def minutes_arg():  # ?minutes= from the page, kept to something sensible
    try:
        return max(1, min(max(1440, retention() * 1440), int(request.args.get("minutes", 60))))
    except ValueError:
        return 60


@app.get("/api/data")
def data():
    mins, out, names = minutes_arg(), [], {c["id"]: c["name"] for c in unifi_sites()}
    for d in devices():  # passwords never leave the server
        if mins > 1440:
            series = long_samples(d["name"], mins)
        else:
            rows = sql("SELECT data FROM samples WHERE dev=? AND ts>? ORDER BY ts", (d["name"], time.time() - mins * 60))
            series = [json.loads(r[0]) for r in rows]
            step = max(1, len(series) // 300)  # downsample, always keeping the newest sample
            series = series[::-1][::step][::-1]
        out.append({"name": d["name"], "host": d["host"], "site": names.get(API_NAMES.get(d["name"])), "kind": KINDS.get(d["name"], ""), "source": d.get("source", ""), "source_site": d.get("source_site", ""), "series": series})  # site: the one that answered for it last, none when it is polled over SSH
    return jsonify(interval=interval(), server_interval=conf()["server_interval"], version=VERSION, retention_days=retention(), sites=list(names.values()) if len(names) > 1 else [], devices=out)


@app.post("/api/settings")
@locked
def set_settings():
    j, s = jbody(), conf()
    try:
        for k in ("interval", "server_interval"):
            if k in j:
                s[k] = max(5, min(3600, int(j[k])))
        if "idle_minutes" in j:
            s["idle_minutes"] = max(0, min(1440, int(j["idle_minutes"])))  # 0 = never sign out
        if "retention_days" in j:
            s["retention_days"] = max(1, min(365, int(j["retention_days"])))
        if "max_attempts" in j:  # wrong passwords allowed in five minutes before a lock-out
            s["max_attempts"] = max(1, min(20, int(j["max_attempts"])))
    except (TypeError, ValueError):
        return bad("Enter a whole number.")
    if "guest" in j:
        s["guest"] = bool(j["guest"])
    if "icon_source" in j:  # which icon collection names are looked up in; a change clears the cache so icons are found again
        k = str(j["icon_source"])
        if k not in ICON_SOURCES:
            return bad("Unknown icon source.")
        if k != s["icon_source"]:
            s["icon_source"] = k
            clear_icons()
    write_json(SET, s)
    wake.set()
    swake.set()
    return jsonify(s)


HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,251}$")
USER = os.environ.get("UI_USER", "admin")
AUTH_FILE = os.path.join(DATA, "auth.json")  # 0.2.x generated login, carried over once
USERS_FILE = os.path.join(DATA, "users.json")
BRAND_FILE = os.path.join(DATA, "brand.json")
AUTH_OFF = os.environ.get("UI_AUTH", "").lower() == "off"
LEVEL = {"admin": 3, "user": 2, "viewer": 1, "guest": 1}  # admin: everything, user: edit layouts and apps, viewer/guest: view only
fails = {}  # recent failed sign-ins per client


def flag(name):  # "1", "true", "yes" or "on" turn a switch on; "0" or blank leave it off
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


if flag("TRUST_PROXY"):  # behind a reverse proxy: take the client IP from X-Forwarded-For
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


def secret():
    p = os.path.join(DATA, "secret.key")
    try:
        with open(p) as f:
            return f.read().strip()
    except FileNotFoundError:
        key = secrets.token_hex(32)
        with open(p, "w") as f:
            f.write(key)
        os.chmod(p, 0o600)
        return key


app.secret_key = secret()
app.config.update(SESSION_COOKIE_NAME="beacon_session", SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=flag("COOKIE_SECURE"), PERMANENT_SESSION_LIFETIME=timedelta(days=30),
                  MAX_CONTENT_LENGTH=3_000_000)


def users():
    lst = read_json(USERS_FILE, [])
    return lst if isinstance(lst, list) else []


def save_users(lst):  # password hashes, and the links to single sign-on accounts: private to Beacon, like every file with a secret in it
    write_private(USERS_FILE, lst, indent=2)


def setup_users():
    lst, pw = users(), os.environ.get("UI_PASSWORD")
    before = json.dumps(lst)
    if not lst and os.path.exists(AUTH_FILE):  # 0.2.x: carry the generated password over
        try:
            with open(AUTH_FILE) as f:
                lst = [{"name": USER, "hash": json.load(f)["hash"], "role": "admin"}]
        except (KeyError, ValueError):
            pass
    if pw:  # UI_PASSWORD always sets that user's password: also the way back in if it is forgotten
        u = next((x for x in lst if x["name"] == USER), None)
        if not u:
            lst.append({"name": USER, "hash": generate_password_hash(pw), "role": "admin"})
        elif not check_password_hash(u["hash"], pw):
            u["hash"], u["role"] = generate_password_hash(pw), "admin"
    elif not lst:  # nobody yet: the first person to open the web UI creates the admin (POST /api/setup)
        print("First start: open Beacon in your browser to create the admin account (or set UI_PASSWORD to skip that step).", flush=True)
    if json.dumps(lst) != before:
        save_users(lst)


def needs_setup():
    return not AUTH_OFF and not users()


EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")
DUMMY = generate_password_hash("not-a-real-password")  # keeps timing similar when the name is unknown
def tighten():  # the files that hold secrets are private to Beacon, including ones written by earlier versions, which left some readable by everyone
    for n in ("users.json", "unifi.json", "notify.json", "sso.json", "secret.key"):
        for p in (os.path.join(DATA, n), os.path.join(DATA, n + ".bak")):
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass  # not there (yet)


tighten()
if AUTH_OFF:
    print("WARNING: sign-in disabled (UI_AUTH=off). Protect this app another way.", flush=True)
else:
    setup_users()


def who():
    if AUTH_OFF:
        return {"name": "admin", "role": "admin"}
    n = session.get("u")
    if n:
        u = next((x for x in users() if x["name"] == n), None)
        if u and session.get("h") == u["hash"][-12:]:
            now, idle = int(time.time()), conf()["idle_minutes"] * 60
            if idle and not session.get("r") and now - session.get("t", now) > idle:  # no "keep me signed in", and idle too long
                session.clear()
                g.expired = True
                return None
            return {"name": n, "role": u["role"], "display": u.get("display", ""), "email": u.get("email", ""), "avatar": (u.get("avatar") or {}).get("v", 0), **({"sso": u["sso"].get("n", "")} if isinstance(u.get("sso"), dict) else {})}
        session.clear()
    if session.get("g") and conf()["guest"]:
        return {"name": "Guest", "role": "guest"}
    return None


ADMIN_GET = ("/api/users", "/api/storage", "/api/hostkeys", "/api/security", "/api/unifi", "/api/notify", "/api/sso", "/api/backup", "/api/backups", "/api/backups/net", "/api/backups/file", "/api/autobackup")  # reading these needs an admin
PASSIVE = {"/api/data", "/api/servers"}  # background polling: does not count as someone using the page
OPEN = {("GET", "/vendor/chart.umd.min.js"), ("GET", "/"), ("GET", "/healthz"), ("GET", "/api/me"), ("GET", "/api/brand"), ("POST", "/api/login"), ("POST", "/api/setup"), ("GET", "/api/sso/providers")}


@app.before_request
def guard():
    m, p = ("GET" if request.method == "HEAD" else request.method), request.path
    if (m, p) in OPEN or (m == "GET" and SSO_PATH.match(p)):
        return None
    me = who()
    if not me:
        exp = bool(g.get("expired"))
        return jsonify(error="You were signed out after a period of inactivity." if exp else "Please sign in.", expired=exp), 401
    need = 1 if p in ("/api/logout", "/api/me/password", "/api/me/profile", "/api/me/avatar", "/api/activity", "/api/me/view") or (m == "GET" and p not in ADMIN_GET) else 2 if (m, p) in (("PUT", "/api/dash"), ("POST", "/api/icon/resolve")) or (m in ("POST", "DELETE") and p.startswith("/api/appicon/")) else 3
    if LEVEL[me["role"]] < need:
        return jsonify(error="You don't have permission to do that."), 403
    if session.get("u") and not (m == "GET" and p in PASSIVE) and time.time() - session.get("t", 0) > 15:
        session["t"] = int(time.time())  # real use keeps a session alive


@app.after_request
def headers(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    r.headers.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline'; img-src * data:; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
    r.headers.setdefault("Cache-Control", "no-store" if request.path.startswith("/api/") else "no-cache")
    return r


@app.get("/api/unifi")
def unifi_info():  # admin: each site's status, and the device-check schedule (API keys are never sent)
    u, now, out = unifi_saved(), time.time(), []
    for c in unifi_sites():
        st = UF["state"].get(c["id"], {})
        out.append({"id": c["id"], "name": c["name"], "url": c["url"], "site": c["site"], "verify": c["verify"], "env": c["env"], "key": True,
                    "status": "waiting" if "ok" not in st else "connected" if st["ok"] else "error", "error": "" if st.get("ok", True) else st.get("error", ""), "warn": st.get("warn", ""),
                    **{k: st.get(k) for k in ("kind", "version", "devices", "matched", "last_ok")}})
    d = u["discover"]
    return jsonify(sites=out, discover={**d, "next": next_due(d, now) if d["enabled"] and out else None}, ignored=len(u["ignored"]), now=now, server_time=time.strftime("%H:%M %Z"))


@app.put("/api/unifi")
@locked
def set_unifi():  # replaces the list of sites and the schedule; a blank API key keeps the saved one
    j, cur, raw = jbody(), unifi_saved(), unifi_raw()
    old, rows, out, ids, names = {x["id"]: x for x in cur["sites"]}, j.get("sites", []), [], set(), {"environment"} if unifi_env() else set()
    if not isinstance(rows, list) or len(rows) > 20:
        return bad("Add up to 20 sites.")
    for r in rows:
        r = r if isinstance(r, dict) else {}
        name = str(r.get("name", "")).strip()[:40]
        if not name or name.lower() in names:
            return bad("Give every site its own name." if name else "Give every site a name.")
        names.add(name.lower())
        try:
            url = norm_url(r.get("url", ""))
        except ValueError as e:
            return bad(f"{name}: {e}")
        rid = str(r.get("id") or "")
        key = str(r.get("key") or "").strip() or old.get(rid, {}).get("key", "")
        if not re.fullmatch(r"\S{1,200}", key):
            return bad(f"Enter the API key for {name}.")
        rid = rid if rid in old and rid not in ids else secrets.token_hex(4)
        ids.add(rid)
        out.append({"id": rid, "name": name, "url": url, "key": key, "site": str(r.get("site") or "default").strip()[:80] or "default", "verify": r.get("verify") is True})
    d, new = j.get("discover") if isinstance(j.get("discover"), dict) else {}, dict(cur["discover"])
    if "enabled" in d:
        new["enabled"] = d["enabled"] is True
    if d.get("mode") in ("daily", "hours"):
        new["mode"] = d["mode"]
    if "hours" in d:
        try:
            new["hours"] = int(d["hours"])
        except (TypeError, ValueError):
            new["hours"] = 0
        if not 1 <= new["hours"] <= 168:
            return bad("Check every 1 to 168 hours.")
    if "at" in d:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(d["at"])):
            return bad("Enter the time as HH:MM.")
        new["at"] = d["at"]
    if any(new[k] != cur["discover"][k] for k in ("enabled", "mode", "hours", "at")):
        new["last_run"] = None  # a changed schedule starts its clock again
    raw["sites"] = out
    raw["discover"] = {**(raw["discover"] if isinstance(raw.get("discover"), dict) else {}), **{k: new[k] for k in ("enabled", "mode", "hours", "at", "last_run")}}
    write_private(UNIF, raw)
    for k in [k for k in UF["conn"] if k not in ids | {"env"}]:
        UF["conn"].pop(k, None)
        UF["lan"].pop(k, None)
        UF["state"].pop(k, None)
    wake.set()
    return jsonify(ok=True)


@app.post("/api/unifi/test")
def test_unifi():  # tries one site's settings without saving anything
    j = jbody()
    try:
        url = norm_url(j.get("url", ""))
    except ValueError as e:
        return bad(str(e))
    key = str(j.get("key") or "").strip() or next((x["key"] for x in unifi_saved()["sites"] if x["id"] == j.get("id")), "")
    if not key:
        return bad("Enter the API key.")
    c = {"id": "test", "name": "test", "url": url, "key": key, "site": str(j.get("site") or "").strip() or "default", "verify": j.get("verify") is True}
    try:
        base, site, ver, kind = unifi_connect(c, cache=False)
        n = len(unifi_all(c, base, f"/v1/sites/{site}/devices"))
    except (UnifiError, KeyError, TypeError, AttributeError) as e:
        return jsonify(ok=False, error=str(e) if isinstance(e, UnifiError) else "Unexpected reply from the controller.")
    return jsonify(ok=True, version=ver, kind=kind, devices=n)


@app.post("/api/unifi/discover")
def unifi_discover():  # look for new devices once, now
    if not unifi_sites():
        return bad("Set up a site first.")
    r = run_discovery()
    if r is None:
        return bad("A device check is already running.", 409)
    return jsonify(added=r[0], errors=r[1])


@app.post("/api/unifi/forget")
@locked
def unifi_forget():  # devices removed by hand can be found again
    j = unifi_raw()
    j["ignored"] = []
    write_private(UNIF, j)
    return jsonify(ok=True)


# ---- Notifications: a message to webhooks and/or email (through your own mail server) when something stops answering and when it comes back.
# Set up in Settings > Notifications (notify.json, 0600: webhook addresses and mail passwords never leave the server).
NOTIFY = os.path.join(DATA, "notify.json")
NEVENTS = ("device", "server", "unifi")  # network devices, servers and VMs, UniFi controllers
NFORMATS = ("generic", "discord", "slack", "ntfy")
NBLANK = {"webhook": {"url": "", "format": "generic", "verify": True},
          "email": {"host": "", "port": 587, "security": "starttls", "user": "", "password": "", "verify": True, "sender": "", "to": ""}}  # what a new destination starts from
NW = {}  # (kind, name) -> {"fails": checks failed in a row, "first": when the run began, "sent": whether it was reported}
NQ = queue.Queue()  # messages waiting to go out, so a slow mail server never holds up the checks
NLAST = {}  # destination id -> how its last message went
BATCH_WAIT = 15  # with batching on, seconds a message is held so that others arriving with it can be combined
nlock = threading.Lock()
ADDR = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+")


def notify_tidy(d):  # one saved destination, tidied so a hand-edited file can't break anything
    t = d.get("type") if d.get("type") in NBLANK else "webhook"
    b = {"id": str(d.get("id") or "")[:20], "type": t, "name": str(d.get("name") or "")[:40], "enabled": d.get("enabled") is True, "verify": d.get("verify") is not False}
    if t == "webhook":
        return {**b, "url": str(d.get("url") or ""), "format": d.get("format") if d.get("format") in NFORMATS else "generic"}
    return {**b, "host": str(d.get("host") or ""), "port": whole(d.get("port", 587), 587, 1, 65535), "security": d.get("security") if d.get("security") in ("none", "starttls", "ssl") else "starttls",
            "user": str(d.get("user") or ""), "password": str(d.get("password") or ""), "sender": str(d.get("sender") or ""), "to": str(d.get("to") or "")}


def notify_saved():
    j = read_json(NOTIFY, {})
    j = j if isinstance(j, dict) else {}
    ev, rows = j.get("events") if isinstance(j.get("events"), dict) else {}, j.get("destinations")
    if not isinstance(rows, list):  # the first version kept one webhook and one email
        rows = [{**j[k], "type": k, "id": k, "name": k.capitalize()} for k in ("webhook", "email") if isinstance(j.get(k), dict)]
    batch = whole(j.get("batch", 0), 0, 0, 50)
    return {"events": {k: ev.get(k, True) is not False for k in NEVENTS}, "after": whole(j.get("after", 3), 3, 1, 20), "batch": batch if batch >= 2 else 0,
            "destinations": [notify_tidy(d) for d in rows if isinstance(d, dict) and d.get("id")]}


def span(s):  # "5 min", "2 h", "3 days"
    return f"{int(s)} s" if s < 90 else f"{round(s / 60)} min" if s < 5400 else f"{round(s / 3600)} h" if s < 129600 else f"{round(s / 86400)} days"


def notify_msg(kind, name, state, since, fails, why, now):
    noun, host = {"device": "Device", "server": "Server", "unifi": "UniFi controller"}[kind], ""
    if kind != "unifi":
        e = next((x for x in items("devices" if kind == "device" else "servers") if x.get("name") == name), {})
        host, noun = str(e.get("host", "")), "VM" if e.get("type") == "vm" else noun
    one = lambda t: re.sub(r"\s+", " ", str(t)).strip()  # one line, so a name can't break a header
    name, host, why = one(name), one(host), one(why)
    who, when = f"{name} ({host})" if host else name, time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(since))
    if state == "down":
        title = f"{name} is " + ("unreachable" if kind == "unifi" else "offline")
        text, line = f"{noun} {who} has failed {fails} check{'' if fails == 1 else 's'} in a row, since {when}." + (f" {why}" if why else ""), f"{noun} {who}" + (f": {why}" if why else "")
    else:
        title = f"{name} is " + ("reachable again" if kind == "unifi" else "back online")
        text, why = f"{noun} {who} is answering again after {span(now - since)} (down since {when}).", ""
        line = f"{noun} {who} (down for {span(now - since)})"
    return {"event": f"{kind}_{state}", "state": state, "kind": kind, "name": name, "host": host, "reason": why, "since": since, "ts": now, "title": f"{brand()['name']}: {title}", "text": text, "line": line}


def notify_digest(ms):  # several messages as one
    down, up = [x for x in ms if x["state"] == "down"], [x for x in ms if x["state"] == "up"]
    parts = [(f"{len(down)} offline", "Offline", down), (f"{len(up)} back online", "Back online", up)]
    return {"event": "digest", "state": "down" if down else "up", "kind": "multiple", "name": "", "host": "", "reason": "", "since": min(x["since"] for x in ms), "ts": time.time(),
            "title": f"{brand()['name']}: " + ", ".join(t for t, _, g in parts if g),
            "text": "\n\n".join(f"{h} ({len(g)}):\n" + "\n".join("- " + x["line"] for x in g) for _, h, g in parts if g),
            "items": [{**{k: x[k] for k in ("event", "state", "kind", "name", "host", "reason", "since")}, "time": x["ts"]} for x in ms]}


def watch(kind, name, ok, why=""):  # every check's result comes through here: after `after` failures in a row it is reported, and again when it answers
    try:
        now = time.time()
        with nlock:
            w = NW.setdefault((kind, name), {"fails": 0, "first": None, "sent": False})
            if ok:
                first, sent, w["fails"], w["first"], w["sent"] = w["first"], w["sent"], 0, None, False
                if not sent:
                    return
                state, fails = "up", 0
            else:
                w["fails"] += 1
                w["first"] = w["first"] or now
                if w["sent"] is not False:  # already reported (True), or muted because that kind was switched off (None): then its recovery isn't reported either
                    return
                c = notify_saved()
                if w["fails"] < c["after"]:
                    return
                w["sent"], first, state, fails = True if c["events"].get(kind) else None, w["first"], "down", w["fails"]
                if not w["sent"]:
                    return
        NQ.put(notify_msg(kind, name, state, first, fails, why, now))
    except Exception as e:
        print("notification error:", e, flush=True)


def notify_prune(kind, keep):  # a removed device, server or site is forgotten
    with nlock:
        for k in [k for k in NW if k[0] == kind and k[1] not in keep]:
            del NW[k]


def mime_header(t):  # ntfy reads non-ASCII header text in this form
    return t if t.isascii() else "=?UTF-8?B?" + base64.b64encode(t.encode()).decode() + "?="


def tls_context(verify):
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    return ctx


def post_webhook(w, m):
    h, f, down = {"User-Agent": f"Beacon/{VERSION}"}, w["format"], m["state"] == "down"
    if f == "ntfy":  # plain text, with the title and a priority in headers
        body = m["text"].encode()
        h.update({"Content-Type": "text/plain; charset=utf-8", "Title": mime_header(m["title"]), "Priority": "high" if down else "default", "Tags": "rotating_light" if down else "white_check_mark"})
    else:
        obj = {"discord": {"content": f"**{m['title']}**\n{m['text']}"[:2000]}, "slack": {"text": f"*{m['title']}*\n{m['text']}"}}.get(f) or {
            "source": "beacon", "version": VERSION, "event": m["event"], "state": m["state"], "kind": m["kind"], "name": m["name"], "host": m["host"], "reason": m["reason"], "since": m["since"], "time": m["ts"], "title": m["title"], "message": m["text"],
            **({"items": m["items"]} if "items" in m else {})}
        body, h["Content-Type"] = json.dumps(obj).encode(), "application/json"
    with urllib.request.urlopen(urllib.request.Request(w["url"], data=body, headers=h, method="POST"), timeout=10, context=tls_context(w["verify"])) as r:
        r.read(1000)


def send_mail(c, m):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"], msg["Date"], msg["Message-ID"] = m["title"], c["sender"], c["to"], formatdate(localtime=True), make_msgid()
    msg.set_content(m["text"] + f"\n\nSent by {brand()['name']}.")
    ctx = tls_context(c["verify"])
    with (smtplib.SMTP_SSL(c["host"], c["port"], timeout=15, context=ctx) if c["security"] == "ssl" else smtplib.SMTP(c["host"], c["port"], timeout=15)) as s:
        if c["security"] == "starttls":
            s.starttls(context=ctx)
        if c["user"]:
            s.login(c["user"], c["password"])
        s.send_message(msg)


def notify_error(e):  # a short reason a message didn't go out; never the webhook address or the password
    if isinstance(e, urllib.error.HTTPError):
        return f"The webhook answered with an error ({e.code} {e.reason})."
    if isinstance(e, urllib.error.URLError) and isinstance(e.reason, Exception):
        e = e.reason
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return "The mail server refused the user name or password."
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "The mail server refused the To address."
    if isinstance(e, smtplib.SMTPSenderRefused):
        return "The mail server refused the From address."
    if isinstance(e, ssl.SSLError):
        return f"The secure connection failed ({str(getattr(e, 'reason', None) or e)[:80]}). Check the Security setting and port, or untick Check the certificate."
    if isinstance(e, smtplib.SMTPException):
        return "The mail server said: " + str(e)[:150]
    if isinstance(e, TimeoutError):
        return "It took too long to answer."
    if isinstance(e, OSError):
        return "Couldn't connect: " + str(e.strerror or e)[:100]
    return "Unexpected error: " + type(e).__name__


def notify_worker():
    while True:
        msgs = [NQ.get()]
        try:
            if notify_saved()["batch"]:  # hold on a moment, so that messages arriving together can go out as one
                time.sleep(BATCH_WAIT)
                while not NQ.empty():
                    msgs.append(NQ.get_nowait())
            c = notify_saved()
            msgs = [x for x in msgs if c["events"].get(x["kind"])]
            for group in [msgs] if c["batch"] and len(msgs) >= c["batch"] else [[x] for x in msgs]:
                m = group[0] if len(group) == 1 else notify_digest(group)
                for d in c["destinations"]:
                    if d["enabled"]:
                        try:
                            (post_webhook if d["type"] == "webhook" else send_mail)(d, m)
                            NLAST[d["id"]] = {"ts": time.time(), "ok": True, "error": ""}
                        except Exception as e:
                            NLAST[d["id"]] = {"ts": time.time(), "ok": False, "error": notify_error(e)}
                            print(f"notification to {d['name']} failed: {NLAST[d['id']]['error']}", flush=True)
        except Exception as e:
            print("notification error:", e, flush=True)


def notify_dest(j, cur, test=False):  # one destination's settings as the page sends them, checked; a blank secret keeps the saved one -> (settings, error)
    t, on = j["type"], j.get("enabled") is True
    need, ver = test or on, j.get("verify") is not False
    if t == "webhook":
        url = (j["url"].strip() if isinstance(j.get("url"), str) else "") or cur["url"]
        try:
            p = urllib.parse.urlsplit(url)
            good = p.scheme in ("http", "https") and bool(p.hostname) and len(url) <= 500
        except ValueError:
            good = False
        if (url and not good) or (need and not url):
            return None, "Enter the webhook address, starting with http:// or https://."
        return {"enabled": on, "verify": ver, "url": url, "format": j.get("format") if j.get("format") in NFORMATS else "generic"}, None
    host, sec = str(j.get("host") or "").strip(), j.get("security") if j.get("security") in ("none", "starttls", "ssl") else "starttls"
    try:
        port = int(j["port"]) if str(j.get("port", "")).strip() else 587
    except (TypeError, ValueError):
        port = 0
    user = str(j.get("user") or "").strip()[:200]
    pw = ((j["password"] if isinstance(j.get("password"), str) else "") or cur["password"])[:200] if user else ""
    sender, to = str(j.get("sender") or "").strip(), [x for x in re.split(r"[,;\s]+", str(j.get("to") or "")) if x]
    if host and not HOST.match(host):
        return None, "That doesn't look like a mail server name or address."
    if not 1 <= port <= 65535:
        return None, "Enter a port from 1 to 65535."
    if sender and not ADDR.fullmatch(sender):
        return None, "Enter the From address as name@example.com."
    if len(to) > 10 or not all(ADDR.fullmatch(x) for x in to):
        return None, "Check the To addresses: up to 10, separated by commas."
    if need and not (host and sender and to):
        return None, "Fill in the server, the From address and at least one To address."
    if need and user and not pw:
        return None, "Enter the password for that user name."
    return {"enabled": on, "verify": ver, "host": host, "port": port, "security": sec, "user": user, "password": pw, "sender": sender, "to": ", ".join(to)}, None


def notify_pub(d):  # a destination as the page sees it: no webhook address, no password
    b = {k: d[k] for k in ("id", "type", "name", "enabled", "verify")}
    if d["type"] == "webhook":
        try:
            hint = urllib.parse.urlsplit(d["url"]).hostname or ""
        except ValueError:
            hint = ""
        return {**b, "format": d["format"], "set": bool(d["url"]), "hint": hint}
    return {**b, **{k: d[k] for k in ("host", "port", "security", "user", "sender", "to")}, "password": bool(d["password"])}


@app.get("/api/notify")
def notify_info():  # admin: what is sent and where
    c = notify_saved()
    return jsonify(events=c["events"], after=c["after"], batch=c["batch"], batch_wait=BATCH_WAIT, now=time.time(), last=NLAST, destinations=[notify_pub(d) for d in c["destinations"]])


@app.put("/api/notify")
@locked
def set_notify():  # events, the number of failed checks and batching, and/or the whole list of destinations; anything left out stays as it is
    j, cur = jbody(), notify_saved()
    ev = j.get("events") if isinstance(j.get("events"), dict) else {}
    new = {"events": {k: ev[k] is True if k in ev else cur["events"][k] for k in NEVENTS}, "after": cur["after"], "batch": cur["batch"], "destinations": cur["destinations"]}
    for k, lo, hi, msg in (("after", 1, 20, "Wait for 1 to 20 failed checks before sending."), ("batch", 2, 50, "Combine from 2 to 50 messages, or switch it off.")):
        if k in j:
            try:
                new[k] = int(j[k])
            except (TypeError, ValueError):
                new[k] = -1
            if not lo <= new[k] <= hi and not (k == "batch" and new[k] == 0):
                return bad(msg)
    if "destinations" in j:
        rows, old, out, ids, names = j["destinations"], {d["id"]: d for d in cur["destinations"]}, [], set(), set()
        if not isinstance(rows, list) or len(rows) > 20:
            return bad("Add up to 20 destinations.")
        for r in rows:
            r = r if isinstance(r, dict) else {}
            name = str(r.get("name", "")).strip()[:40]
            if not name or name.lower() in names:
                return bad("Give every destination its own name." if name else "Give every destination a name.")
            names.add(name.lower())
            t, rid = r.get("type"), str(r.get("id") or "")
            if t not in NBLANK:
                return bad(f"{name}: unknown kind of destination.")
            was = old.get(rid) if old.get(rid, {}).get("type") == t else None
            d, err = notify_dest({**r, "type": t}, was or NBLANK[t])
            if err:
                return bad(f"{name}: {err}")
            rid = rid if was and rid not in ids else secrets.token_hex(4)
            ids.add(rid)
            out.append({"id": rid, "name": name, "type": t, **d})
        new["destinations"] = out
        for k in [k for k in NLAST if k not in ids]:
            del NLAST[k]
    write_private(NOTIFY, new)
    return notify_info()


@app.post("/api/notify/test")
def test_notify():  # sends one message using one destination's settings as they are on the page, saving nothing
    j = jbody()
    t = j.get("type")
    if t not in NBLANK:
        return bad("Unknown kind of destination.")
    was = next((d for d in notify_saved()["destinations"] if d["id"] == j.get("id") and d["type"] == t), None)
    d, err = notify_dest(j, was or NBLANK[t], test=True)
    if err:
        return jsonify(ok=False, error=err)
    m = {"event": "test", "state": "test", "kind": "test", "name": brand()["name"], "host": "", "reason": "", "since": None, "ts": time.time(), "line": "",
         "title": f"{brand()['name']}: test message", "text": "If you can read this, notifications from Beacon will reach you here."}
    try:
        (post_webhook if t == "webhook" else send_mail)(d, m)
    except Exception as e:
        return jsonify(ok=False, error=notify_error(e))
    return jsonify(ok=True)


# ---- Profiles: a display name, an email address and a picture for each account, next to the account name that signs in.
# A local account edits its own from the menu at the top right. An account that signs in through single sign-on gets all three from the provider at every sign-in, and they can't be changed here.
AVATARS = os.path.join(DATA, "avatars")
AVATAR_MAX = 400_000  # the page sends a 256-pixel square, a small fraction of this
IMG_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}


def clean_text(s, n):  # one line, no control or direction-changing characters
    s = "".join(ch for ch in str(s) if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf"))
    return re.sub(r"\s+", " ", s).strip()[:n]


def image_type(b):  # what the bytes are, never what the sender says; SVG is left out on purpose, since it can carry scripts
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if b[:3] == b"\xff\xd8\xff":
        return "jpg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"
    return None


def avatar_file(name, ext):
    return os.path.join(AVATARS, hashlib.sha256(name.encode()).hexdigest()[:24] + "." + ext)


def drop_avatar_file(name):
    for ext in IMG_MIME:
        try:
            os.remove(avatar_file(name, ext))
        except OSError:
            pass


def store_avatar(u, data):  # u: the account's record (the caller saves it); data: the image, or None to remove it
    drop_avatar_file(u["name"])
    u.pop("avatar", None)
    if data:
        ext = image_type(data)
        os.makedirs(AVATARS, exist_ok=True)
        with open(avatar_file(u["name"], ext), "wb") as f:
            f.write(data)
        u["avatar"] = {"t": ext, "v": int(time.time() * 1000)}  # the version is in the picture's address, so a new one isn't hidden behind a cached old one


def me_record(lst):
    n = session.get("u")
    return next((x for x in lst if x["name"] == n), None) if n and not AUTH_OFF else None


def profile_refusal(u):  # why this account's profile can't be edited here, or None
    if u is None:
        return bad("Guests don't have a profile.", 403)
    if u.get("sso"):
        return bad(f"Your name, email and picture come from {u['sso'].get('n') or 'your sign-in provider'}, so they can't be changed here.", 403)
    return None


@app.put("/api/me/profile")
@locked
def put_profile():
    lst = users()
    u = me_record(lst)
    if (r := profile_refusal(u)) is not None:
        return r
    j = jbody()
    if "display" in j:
        if not isinstance(j["display"], str):
            return bad("Enter a display name.")
        u["display"] = clean_text(j["display"], 60)
    if "email" in j:
        e = j["email"].strip() if isinstance(j["email"], str) else None
        if e is None or (e and (len(e) > 254 or not EMAIL.match(e))):
            return bad("Enter a valid email address, or leave it blank.")
        u["email"] = e
    save_users(lst)
    return jsonify(user=who())


@app.post("/api/me/avatar")
def post_avatar():  # the picture itself as the body (the page sends a small square)
    if (request.content_length or 0) > AVATAR_MAX:
        return bad("Pick a smaller picture (under 400 KB).", 413)
    data = request.get_data(cache=False)  # read before taking the lock, so a slow upload holds nothing up (and the app's own body limit applies however it is sent)
    with jlock:
        lst = users()
        u = me_record(lst)
        if (r := profile_refusal(u)) is not None:
            return r
        if len(data) > AVATAR_MAX:
            return bad("Pick a smaller picture (under 400 KB).", 413)
        if not image_type(data):
            return bad("Pick a PNG, JPEG or WebP picture.")
        store_avatar(u, data)
        save_users(lst)
    return jsonify(user=who())


@app.delete("/api/me/avatar")
@locked
def delete_avatar():
    lst = users()
    u = me_record(lst)
    if (r := profile_refusal(u)) is not None:
        return r
    store_avatar(u, None)
    save_users(lst)
    return jsonify(user=who())


@app.get("/api/avatar/<path:name>")
def get_avatar(name):  # your own picture, or anyone's if you're an admin
    if name != session.get("u") and who()["role"] != "admin":
        return bad("Not allowed.", 403)
    u = next((x for x in users() if x["name"] == name), None)
    a = u.get("avatar") if u else None
    p = avatar_file(name, a["t"]) if isinstance(a, dict) and a.get("t") in IMG_MIME else None
    if not p or not os.path.exists(p):
        return bad("No picture.", 404)
    r = send_file(p, mimetype=IMG_MIME[a["t"]])
    r.headers["Cache-Control"] = "private, max-age=86400"
    r.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return r


# ---- Single sign-on (OpenID Connect): "Sign in with Microsoft / Okta / Keycloak / Authentik / ..." on the sign-in screen.
# Set up in Settings > Single sign-on (sso.json, 0600). The authorization code flow with PKCE; the ID token's signature, issuer, audience, expiry and nonce are all checked.
# A signed-in person gets their own Beacon account, kept apart from the password accounts: it is never matched to one by name or email (an email claim can be changed or unverified), and has no password.
SSO_FILE = os.path.join(DATA, "sso.json")
SSO_TYPES = ("microsoft", "okta", "keycloak", "authentik", "oidc")
MS_HOST, MS_GRAPH = "https://login.microsoftonline.com", "https://graph.microsoft.com/v1.0"
SSO_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "HS256", "HS384", "HS512")  # HS*: signed with the client secret, as Authentik does without a signing key
SSO_DOCS, SSO_KEYS, SSO_LAST, SSO_BAD = {}, {}, {}, {}  # the provider's configuration and signing keys (cached), how each provider's last sign-in went, and providers that couldn't be reached (not asked again for 20 seconds)
SSO_ID = re.compile(r"^[0-9a-f]{8}$")
SSO_PATH = re.compile(r"^/api/sso/[0-9a-f]{8}/(login|callback)$")
SSO_CLAIM = re.compile(r"^[A-Za-z0-9_.:/\-]{1,100}$")
TENANT = re.compile(r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+)$")  # a tenant ID, or a domain such as contoso.onmicrosoft.com


class SsoError(Exception):  # a reason that can be shown to the person signing in
    pass


def sso_list(v):  # "a, b" or ["a", "b"] -> ["a", "b"]
    parts = re.split(r"[,\n]", v) if isinstance(v, str) else v if isinstance(v, list) else []
    return [str(x).strip()[:200] for x in parts if str(x).strip()][:50]


def sso_tidy(d):  # one saved provider, tidied so a hand-edited file can't break anything
    t = d.get("type") if d.get("type") in SSO_TYPES else "oidc"
    claim = d["claim"] if isinstance(d.get("claim"), str) and SSO_CLAIM.match(d["claim"]) else "roles" if t == "microsoft" else "groups"
    return {"id": str(d.get("id") or "")[:8], "type": t, "name": str(d.get("name") or "")[:40], "enabled": d.get("enabled") is True, "tenant": str(d.get("tenant") or ""), "issuer": str(d.get("issuer") or ""),
            "client_id": str(d.get("client_id") or ""), "client_secret": str(d.get("client_secret") or ""), "verify": t == "microsoft" or d.get("verify") is not False, "scopes": str(d.get("scopes") or "")[:200],
            "claim": claim, "allow": sso_list(d.get("allow")), "admins": sso_list(d.get("admins")), "role": d.get("role") if d.get("role") in ("viewer", "user") else "viewer", "domains": sso_list(d.get("domains"))}


def sso_saved():
    j = read_json(SSO_FILE, {})
    j = j if isinstance(j, dict) else {}
    rows = j.get("providers") if isinstance(j.get("providers"), list) else []
    return {"public_url": str(j.get("public_url") or ""), "providers": [sso_tidy(d) for d in rows if isinstance(d, dict) and SSO_ID.match(str(d.get("id") or ""))]}


def sso_issuer(p):
    return f"{MS_HOST}/{p['tenant']}/v2.0" if p["type"] == "microsoft" else p["issuer"]  # always the v2.0 endpoint for Microsoft: v1.0 tokens look different


def sso_base(c):  # Beacon's public address: what is set, else the address this request came to
    return c["public_url"] or request.host_url.rstrip("/")


def sso_redirect(c, pid):
    return f"{sso_base(c)}/api/sso/{pid}/callback"


def sso_check(j, cur, test=False):  # one provider as the page sends it, checked; a blank client secret keeps the saved one -> (settings, error)
    t, on = j["type"], j.get("enabled") is True
    need = test or on
    secret = (j["client_secret"] if isinstance(j.get("client_secret"), str) else "") or cur["client_secret"]
    tenant, issuer, client_id = (str(j.get(k) or "").strip() for k in ("tenant", "issuer", "client_id"))
    claim, scopes = str(j.get("claim") or "").strip(), str(j.get("scopes") or "").strip()
    if t == "microsoft":
        if tenant.lower() in ("common", "organizations", "consumers") or (tenant and not TENANT.match(tenant)) or (need and not tenant):
            return None, "Enter your Microsoft tenant ID or domain (such as contoso.onmicrosoft.com). Common, organizations and consumers aren't supported, because they would let in people from any organization."
        issuer = ""
    else:
        try:
            p = urllib.parse.urlsplit(issuer)
            good = p.scheme in ("http", "https") and bool(p.hostname) and not p.query and not p.fragment and len(issuer) <= 300
        except ValueError:
            good = False
        if (issuer and not good) or (need and not issuer):
            return None, "Enter the issuer URL, starting with https://."
        tenant = ""
    if need and not client_id:
        return None, "Enter the client ID."
    if claim and not SSO_CLAIM.match(claim):
        return None, "The role claim can only contain letters, numbers and . _ : / -"
    if not re.fullmatch(r"[\w:./\- ]{0,200}", scopes):
        return None, "Extra scopes are separated by spaces."
    domains = [x.lstrip("@") for x in sso_list(j.get("domains"))]
    if not all(re.fullmatch(r"[A-Za-z0-9.-]+", x) for x in domains):
        return None, "Email domains are separated by commas, such as example.com, example.org."
    d = sso_tidy({**j, "type": t, "enabled": on, "tenant": tenant, "issuer": issuer, "client_id": client_id, "client_secret": secret, "claim": claim, "scopes": scopes, "domains": domains})
    return d, None


def sso_neterr(e):
    if isinstance(e, ssl.SSLError):
        return f"The secure connection failed ({str(getattr(e, 'reason', None) or e)[:80]}). If the provider uses a private certificate, untick Check the certificate."
    if isinstance(e, urllib.error.URLError) and isinstance(e.reason, Exception):
        return sso_neterr(e.reason)
    if isinstance(e, TimeoutError):
        return "The provider took too long to answer."
    return "Couldn't connect to the provider: " + str(getattr(e, "strerror", None) or e)[:100]


def sso_call(url, verify, form=None, body=None, headers=None):  # one request to the provider -> its JSON answer; a refusal becomes the provider's own explanation
    h = {"User-Agent": f"Beacon/{VERSION}", "Accept": "application/json", **(headers or {})}
    data = None
    if form is not None:
        data, h["Content-Type"] = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
    elif body is not None:
        data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
    try:
        with open_nocreds(urllib.request.Request(url, data=data, headers=h), tls_context(verify)) as r:
            raw = r.read(2_000_000)
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read(100_000))
        except ValueError:
            j = {}
        err = j.get("error") if isinstance(j, dict) else ""
        why = str((j.get("error_description") if isinstance(j, dict) else "") or (err.get("message") if isinstance(err, dict) else err) or "")  # Microsoft Graph nests its message
        raise SsoError((why.splitlines() or [""])[0][:200] or f"The provider answered {e.code} {e.reason}.")
    except OSError as e:
        raise SsoError(sso_neterr(e))
    try:
        return json.loads(raw)
    except ValueError:
        raise SsoError("The provider didn't answer with JSON.")


def sso_doc(p, fresh=False):  # the provider's OpenID configuration, kept for an hour
    iss, now = sso_issuer(p), time.time()
    key = (p["id"], iss)
    if not fresh and key in SSO_DOCS and now - SSO_DOCS[key][0] < 3600:
        return SSO_DOCS[key][1]
    if not fresh and key in SSO_BAD and now - SSO_BAD[key][0] < 20:  # anyone can start a sign-in, so a provider that is down is not asked again at once (each try can hold a worker for 10 seconds)
        raise SsoError(SSO_BAD[key][1])
    try:
        doc = sso_discover(p, iss, fresh)
    except SsoError as e:
        if not fresh:
            SSO_BAD[key] = (now, str(e))
        raise
    if not fresh:
        SSO_DOCS[key] = (now, doc)
    return doc


def sso_discover(p, iss, fresh):
    try:
        doc = sso_call(iss.rstrip("/") + "/.well-known/openid-configuration", p["verify"])
    except SsoError as e:
        raise SsoError(f"Couldn't read the provider's configuration: {e} Check the {'tenant' if p['type'] == 'microsoft' else 'issuer URL'}.")
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) and doc[k].startswith("http") for k in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri")):
        raise SsoError("That address didn't return an OpenID Connect configuration. Check the issuer URL.")
    if p["type"] == "microsoft":  # asked for by tenant name or ID, Microsoft names the tenant by its ID in the issuer
        good = re.fullmatch(re.escape(MS_HOST) + r"/[0-9a-fA-F-]{36}/v2\.0", doc["issuer"]) is not None
    else:
        good = doc["issuer"].rstrip("/") == iss.rstrip("/")
    if not good:
        raise SsoError(f"The provider names its issuer as {doc['issuer'][:100]}, which isn't the address entered here.")
    return doc


def sso_jwk(keys, kid):
    ks = [k for k in keys if isinstance(k, dict) and k.get("use", "sig") == "sig" and k.get("kty") in ("RSA", "EC")]
    if kid:
        ks = [k for k in ks if k.get("kid") == kid]
    return ks[0] if ks and (kid or len(ks) == 1) else None


def sso_key(p, doc, kid):  # the signing key for a token, fetched again (at most every 30 seconds) when it isn't known: providers rotate them
    uri, now = doc["jwks_uri"], time.time()
    stamp, keys = SSO_KEYS.get(uri, (0, []))
    jwk = sso_jwk(keys, kid) if now - stamp < 3600 else None
    if not jwk and now - stamp > 30:
        j = sso_call(uri, p["verify"])
        keys = j.get("keys") if isinstance(j, dict) and isinstance(j.get("keys"), list) else []
        SSO_KEYS[uri] = (now, keys)
        jwk = sso_jwk(keys, kid)
    if not jwk:
        raise SsoError("The provider's signing key for this sign-in wasn't found.")
    try:
        return jwt.PyJWK(jwk).key
    except Exception:
        raise SsoError("The provider's signing key couldn't be read.")


def sso_verify(p, doc, token, nonce):  # the ID token's signature, issuer, audience, expiry and nonce -> its claims
    try:
        alg = jwt.get_unverified_header(token).get("alg")
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError:
        raise SsoError("The provider's ID token couldn't be read.")
    if alg not in SSO_ALGS:
        raise SsoError(f"The ID token is signed with {str(alg)[:20]}, which Beacon doesn't accept.")
    if alg.startswith("HS"):  # only ever checked against the client secret, never against a published key
        if not p["client_secret"]:
            raise SsoError("The ID token is signed with the client secret, but none is set here.")
        key = p["client_secret"]
    else:
        key = sso_key(p, doc, kid)
    try:
        claims = jwt.decode(token, key, algorithms=[alg], audience=p["client_id"], issuer=doc["issuer"], leeway=60, options={"require": ["exp", "iss", "aud", "sub"]})
    except jwt.ExpiredSignatureError:
        raise SsoError("The ID token has already expired. Check that this server's clock is right.")
    except jwt.ImmatureSignatureError:
        raise SsoError("The ID token isn't valid yet. Check that this server's clock is right.")
    except jwt.InvalidAudienceError:
        raise SsoError("The ID token was issued for a different client ID.")
    except jwt.InvalidIssuerError:
        raise SsoError("The ID token came from a different issuer than expected.")
    except jwt.InvalidSignatureError:
        raise SsoError("The ID token's signature didn't check out.")
    except jwt.PyJWTError:
        raise SsoError("The ID token didn't check out.")
    aud = claims.get("aud")
    if not isinstance(claims.get("sub"), str) or (isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != p["client_id"]):
        raise SsoError("The ID token didn't check out.")
    if not isinstance(claims.get("nonce"), str) or not secrets.compare_digest(claims["nonce"].encode(), nonce.encode()):
        raise SsoError("That sign-in didn't match the one that was started. Please try again.")
    return claims


def claim_values(claims, path):  # a claim as a list of strings: "roles", or a nested one such as "realm_access.roles"
    v = claims.get(path) if path in claims else None
    if v is None:
        v = claims
        for k in path.split("."):
            v = v.get(k) if isinstance(v, dict) else None
    return [str(x) for x in v] if isinstance(v, list) else [str(v)] if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v) else []


def sso_role(p, vals):  # admin if one of the admin values is there; otherwise the default role, unless "allowed" is set and nothing in it is -> None
    low = {x.lower() for x in vals}
    if any(a.lower() in low for a in p["admins"]):
        return "admin"
    if p["allow"] and not any(a.lower() in low for a in p["allow"]):
        return None
    return p["role"]


def sso_scope(p):
    s = ["openid", "profile", "email"] + (["User.Read"] if p["type"] == "microsoft" else []) + p["scopes"].split()  # User.Read (the default permission) lets Beacon fetch the profile picture from Microsoft Graph, and the groups when there are too many for the token
    return " ".join(dict.fromkeys(s))


@locked
def sso_user(p, sub, role, email, display, pic=("keep", None)):  # find or create this person's account, bring it up to date with the provider (role, name, email, picture), and sign them in
    lst = users()
    u = next((x for x in lst if isinstance(x.get("sso"), dict) and x["sso"].get("p") == p["id"] and x["sso"].get("s") == sub), None)
    if u is None:
        display = "".join(ch for ch in display if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf"))  # nothing invisible, and nothing that reverses the direction of the text after it
        taken, base, n = {x["name"].lower() for x in lst} | {"guest", USER.lower()}, (re.sub(r"\s+", " ", display).strip()[:36] or "SSO user"), 1
        name = base
        while name.lower() in taken:
            n += 1
            name = f"{base} {n}"
        u = {"name": name, "hash": "!" + secrets.token_hex(16), "role": role, "email": email, "sso": {"p": p["id"], "s": sub, "n": p["name"]}, "view": {}}  # the hash can never match a password; it also ties the session to this account
        lst.append(u)
    else:
        u["role"], u["sso"]["n"] = role, p["name"]
    u["email"], u["display"] = email, clean_text(display, 60)  # shown as the provider has them, and they can't be edited here
    if pic[0] == "set":
        store_avatar(u, pic[1])
    elif pic[0] == "none":
        store_avatar(u, None)
    save_users(lst)
    session.clear()
    session["u"], session["h"], session.permanent = u["name"], u["hash"][-12:], False
    session["t"], session["r"] = int(time.time()), 0
    return u


class SsoMissing(SsoError):  # the provider has no such thing (a 404)
    pass


class NoRedirects(urllib.request.HTTPRedirectHandler):  # a picture's address could be made to redirect to an internal one
    def redirect_request(self, *a, **k):
        return None


def sso_image(url, verify, headers=None):  # the bytes at an address, never following a redirect
    req = urllib.request.Request(url, headers={"User-Agent": f"Beacon/{VERSION}", "Accept": "image/*", **(headers or {})})
    try:
        with urllib.request.build_opener(NoRedirects, urllib.request.HTTPSHandler(context=tls_context(verify))).open(req, timeout=5) as r:
            data = r.read(AVATAR_MAX + 1)
    except urllib.error.HTTPError as e:
        raise SsoMissing("No picture.") if e.code == 404 else SsoError(f"The provider answered {e.code}.")
    except OSError as e:
        raise SsoError(sso_neterr(e))
    if len(data) > AVATAR_MAX:
        raise SsoError("The picture is too big.")
    return data


def picture_ok(url, doc):  # may Beacon fetch this address? Anything on the provider's own host, or else https to a public address: a person can often set their own picture address at the provider, and it mustn't make Beacon reach into the network
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        return False
    if u.netloc == urllib.parse.urlsplit(doc["authorization_endpoint"]).netloc:
        return True
    if u.scheme != "https":
        return False
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(u.hostname, u.port or 443, type=socket.SOCK_STREAM)}
        return bool(addrs) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)
    except (OSError, ValueError):
        return False


def sso_picture(p, doc, c, access):  # (what to do, image): "set", "none" (the provider has no picture, so ours goes too) or "keep" (couldn't tell: leave it as it is)
    try:
        if p["type"] == "microsoft":  # not in the token: Microsoft Graph has it
            if not access:
                return "keep", None
            data = sso_image(f"{MS_GRAPH}/me/photo/$value", True, {"Authorization": "Bearer " + access})
        else:
            pic = c.get("picture")
            if not isinstance(pic, str) or not pic.strip():
                return "none", None
            pic = pic.strip()
            if pic.startswith("data:"):
                m_ = re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/=]+)", pic) if len(pic) < AVATAR_MAX * 2 else None
                data = base64.b64decode(m_.group(1), validate=True) if m_ else b""
            elif picture_ok(pic, doc):
                data = sso_image(pic, p["verify"])
            else:
                return "none", None
        return ("set", data) if len(data) <= AVATAR_MAX and image_type(data) else ("none", None)
    except SsoMissing:
        return "none", None
    except (SsoError, ValueError):
        return "keep", None


def sso_signin(p, doc, claims, access):
    c = claims
    want = p["allow"] or p["admins"]
    if (want and not claim_values(c, p["claim"])) or not any(isinstance(c.get(k), str) for k in ("email", "preferred_username", "name")):  # something the ID token lacks may be in userinfo
        if access and isinstance(doc.get("userinfo_endpoint"), str):
            try:
                info = sso_call(doc["userinfo_endpoint"], p["verify"], headers={"Authorization": "Bearer " + access})
                if isinstance(info, dict) and str(info.get("sub")) == c["sub"]:
                    for k, v in info.items():
                        c.setdefault(k, v)
            except SsoError:
                pass  # the ID token alone is enough to sign in
    vals = claim_values(c, p["claim"])
    if p["type"] == "microsoft" and p["claim"] == "groups" and not vals and "groups" in (c.get("_claim_names") or {}) and access:  # in too many groups for the token: ask Graph
        try:
            vals = [str(x) for x in sso_call(f"{MS_GRAPH}/me/getMemberObjects", True, body={"securityEnabledOnly": False}, headers={"Authorization": "Bearer " + access}).get("value", [])]
        except SsoError as e:
            raise SsoError(f"This account is in too many groups for the sign-in token, and the list couldn't be fetched from Microsoft Graph ({e}). Use an app role instead.")
    role = sso_role(p, vals)
    if not role:
        raise SsoError("You signed in, but this account isn't allowed to use Beacon. Ask an admin to give you access at the identity provider.")
    email = next((c[k].strip() for k in ("email", "preferred_username", "upn") if isinstance(c.get(k), str) and EMAIL.match(c[k].strip())), "")
    if p["domains"]:
        if email.rsplit("@", 1)[-1].lower() not in {x.lower() for x in p["domains"]}:
            raise SsoError("Sign-in is limited to certain email domains, and this account's isn't one of them.")
        if c.get("email_verified") is False:
            raise SsoError("The identity provider hasn't verified this account's email address.")
    display = next((c[k].strip() for k in ("name", "preferred_username", "email") if isinstance(c.get(k), str) and c[k].strip()), "") or email.split("@")[0]
    return sso_user(p, c["sub"], role, email, display, sso_picture(p, doc, c, access))


def sso_fail(pid, msg):  # back to the sign-in screen with the reason, which it reads from a short-lived cookie (a link can't put words on that screen)
    msg = re.sub(r"\s+", " ", str(msg)).strip()[:300]
    if SSO_ID.match(pid):
        SSO_LAST[pid] = {"ts": time.time(), "ok": False, "error": msg, "user": ""}
    print(f"single sign-on failed: {msg}", flush=True)
    r = redirect("/")
    r.set_cookie("beacon_sso_err", urllib.parse.quote(msg), max_age=120, samesite="Lax", secure=flag("COOKIE_SECURE"), path="/")
    return r


@app.get("/api/sso/providers")
def sso_providers():  # public: the sign-in screen's buttons
    return jsonify(providers=[{"id": p["id"], "name": p["name"], "type": p["type"]} for p in sso_saved()["providers"] if p["enabled"]])


@app.get("/api/sso/<pid>/login")
def sso_login(pid):
    try:
        c = sso_saved()
        p = next((x for x in c["providers"] if x["id"] == pid and x["enabled"]), None)
        if not p:
            raise SsoError("That sign-in option isn't available.")
        doc, now = sso_doc(p), time.time()
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        session["sso"] = {"p": pid, "s": state, "n": nonce, "v": verifier, "t": now}  # in this browser's own signed cookie: nothing here for an anonymous flood to fill up, and the sign-in can only be finished in this browser
        q = {"response_type": "code", "client_id": p["client_id"], "redirect_uri": sso_redirect(c, pid), "scope": sso_scope(p), "state": state, "nonce": nonce,
             "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(), "code_challenge_method": "S256"}
        if p["type"] == "microsoft":
            q["response_mode"] = "query"
        url = doc["authorization_endpoint"]
        return redirect(url + ("&" if "?" in url else "?") + urllib.parse.urlencode(q))
    except SsoError as e:
        return sso_fail(pid, str(e))


@app.get("/api/sso/<pid>/callback")
def sso_callback(pid):
    try:
        c = sso_saved()
        p = next((x for x in c["providers"] if x["id"] == pid and x["enabled"]), None)
        state, pend = request.args.get("state", ""), session.pop("sso", None)  # a sign-in can be completed once, and only in the browser that started it
        if not (p and isinstance(pend, dict) and pend.get("p") == pid and time.time() - pend.get("t", 0) < 600 and state.isascii() and secrets.compare_digest(str(pend.get("s", "")).encode(), state.encode())):
            raise SsoError("That sign-in expired, or it was started in a different browser. Please try again.")
        if request.args.get("error"):
            why = request.args.get("error_description") or request.args["error"]
            raise SsoError(((why.splitlines() or [""])[0])[:200])
        code = request.args.get("code", "")
        if not code:
            raise SsoError("The provider didn't send a sign-in code.")
        doc = sso_doc(p)
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": sso_redirect(c, pid), "client_id": p["client_id"], "code_verifier": pend["v"]}
        h, methods = {}, doc.get("token_endpoint_auth_methods_supported")
        if p["client_secret"]:
            if isinstance(methods, list) and "client_secret_post" not in methods and "client_secret_basic" in methods:
                h["Authorization"] = "Basic " + base64.b64encode(f"{urllib.parse.quote(p['client_id'], safe='')}:{urllib.parse.quote(p['client_secret'], safe='')}".encode()).decode()
            else:
                form["client_secret"] = p["client_secret"]
        tok = sso_call(doc["token_endpoint"], p["verify"], form=form, headers=h)
        if not isinstance(tok, dict) or not isinstance(tok.get("id_token"), str):
            raise SsoError("The provider didn't return an ID token. Check that it allows the openid scope for this client.")
        u = sso_signin(p, doc, sso_verify(p, doc, tok["id_token"], pend["n"]), tok.get("access_token") if isinstance(tok.get("access_token"), str) else "")
        SSO_LAST[pid] = {"ts": time.time(), "ok": True, "error": "", "user": u["name"]}
        r = redirect("/")
    except SsoError as e:
        r = sso_fail(pid, str(e))
    except Exception as e:  # the log has the details; the person sees something short
        print("single sign-on error:", repr(e), flush=True)
        r = sso_fail(pid, "Sign-in failed. The Beacon log has the details.")
    return r


def sso_pub(p, c):  # a provider as the page sees it: no client secret
    return {**{k: p[k] for k in ("id", "type", "name", "enabled", "tenant", "issuer", "client_id", "verify", "scopes", "claim", "role")}, "allow": ", ".join(p["allow"]), "admins": ", ".join(p["admins"]),
            "domains": ", ".join(p["domains"]), "secret": bool(p["client_secret"]), "redirect": sso_redirect(c, p["id"])}


@app.get("/api/sso")
def sso_info():  # admin
    c = sso_saved()
    return jsonify(public_url=c["public_url"], base=sso_base(c), now=time.time(), last=SSO_LAST, providers=[sso_pub(p, c) for p in c["providers"]])


@app.put("/api/sso")
@locked
def set_sso():  # Beacon's public address and/or the whole list of providers; anything left out stays as it is
    j, cur = jbody(), sso_saved()
    new = {"public_url": cur["public_url"], "providers": cur["providers"]}
    if "public_url" in j:
        u = str(j["public_url"] or "").strip().rstrip("/")
        try:
            s = urllib.parse.urlsplit(u)
            good = not u or (s.scheme in ("http", "https") and bool(s.hostname) and not s.query and not s.fragment and len(u) <= 300)
        except ValueError:
            good = False
        if not good:
            return bad("Enter Beacon's address like https://beacon.example.com, or leave it blank.")
        new["public_url"] = u
    if "providers" in j:
        rows, old, out, ids, names = j["providers"], {p["id"]: p for p in cur["providers"]}, [], set(), set()
        if not isinstance(rows, list) or len(rows) > 20:
            return bad("Add up to 20 providers.")
        for r in rows:
            r = r if isinstance(r, dict) else {}
            name = str(r.get("name", "")).strip()[:40]
            if not name or name.lower() in names:
                return bad("Give every provider its own name." if name else "Give every provider a name.")
            names.add(name.lower())
            t, rid = r.get("type"), str(r.get("id") or "")
            if t not in SSO_TYPES:
                return bad(f"{name}: unknown kind of provider.")
            was = old.get(rid) if old.get(rid, {}).get("type") == t else None
            d, err = sso_check({**r, "type": t}, was or sso_tidy({"type": t}))
            if err:
                return bad(f"{name}: {err}")
            if not (rid not in ids and (was or (SSO_ID.match(rid) and rid not in old))):  # a new provider may bring its own id (the page shows its redirect address before saving)
                rid = secrets.token_hex(4)
            ids.add(rid)
            out.append({**d, "id": rid, "name": name})
        new["providers"] = out
        for k in [k for k in SSO_LAST if k not in ids]:
            del SSO_LAST[k]
    write_private(SSO_FILE, new)
    SSO_DOCS.clear()
    SSO_KEYS.clear()
    SSO_BAD.clear()
    return sso_info()


@app.post("/api/sso/test")
def test_sso():  # checks that the provider can be reached and answers like an OpenID Connect provider, using the settings as they are on the page
    j, c = jbody(), sso_saved()
    t = j.get("type")
    if t not in SSO_TYPES:
        return bad("Unknown kind of provider.")
    was = next((p for p in c["providers"] if p["id"] == j.get("id") and p["type"] == t), None)
    d, err = sso_check({**j, "type": t}, was or sso_tidy({"type": t}), test=True)
    if err:
        return jsonify(ok=False, error=err)
    d["id"] = str(j.get("id") or "")
    try:
        doc = sso_doc(d, fresh=True)
        keys = sso_call(doc["jwks_uri"], d["verify"])
    except SsoError as e:
        return jsonify(ok=False, error=str(e))
    return jsonify(ok=True, issuer=doc["issuer"], host=urllib.parse.urlsplit(doc["authorization_endpoint"]).netloc, keys=len(keys.get("keys", [])) if isinstance(keys, dict) and isinstance(keys.get("keys"), list) else 0)


@app.get("/healthz")
def healthz():
    return "ok"


def fields():
    j = jbody()
    name, host = str(j.get("name", "")).strip()[:60], str(j.get("host", "")).strip()
    if not name or not HOST.match(host):
        raise ValueError("Enter a name and a valid IP address or hostname.")
    return name, host


def extra(kind):  # a server entry can be a physical server or a virtual machine
    if kind != "servers":
        return {}
    return {"type": "vm" if (jbody()).get("type") == "vm" else "server"}


def bad(m, code=400):
    return jsonify(error=m), code


def jbody():  # the request's JSON when it is an object; anything else counts as empty, so a wrongly shaped body gets the ordinary "enter ..." message instead of a crash
    j = request.get_json(silent=True)
    return j if isinstance(j, dict) else {}


TABLES = {"devices": ("samples", wake), "servers": ("pings", swake)}  # history table and wake-up event per list


@app.post("/api/<kind>")
@locked
def add_item(kind):
    if kind not in TABLES:
        return bad("Unknown list.", 404)
    try:
        name, host = fields()
    except ValueError as e:
        return bad(str(e))
    lst = items(kind)
    if any(d["name"] == name for d in lst):
        return bad("That name is already in use.")
    save_items(kind, lst + [{"name": name, "host": host, **extra(kind), **({"source": "manual"} if kind == "devices" else {})}])  # a device remembers how it got on the list
    if kind == "devices":
        ignore(host, False)
    TABLES[kind][1].set()  # check right away
    return jsonify(ok=True)


@app.put("/api/<kind>/<path:old>")
@locked
def edit_item(kind, old):
    if kind not in TABLES:
        return bad("Unknown list.", 404)
    try:
        name, host = fields()
    except ValueError as e:
        return bad(str(e))
    lst = items(kind)
    cur = next((d for d in lst if d["name"] == old), None)
    if not cur:
        return bad("Not found.", 404)
    if name != old and any(d["name"] == name for d in lst):
        return bad("That name is already in use.")
    if host != cur["host"] and not cur.get("gateway"):
        cur.pop("unifi_id", None)  # a new address means a different device; a gateway stays linked, whatever address you give it
        cur.pop("unifi_site", None)
    cur.update(name=name, host=host, **extra(kind))
    save_items(kind, lst)
    if kind == "devices":
        ignore(host, False)
    if name != old:
        sql(f"UPDATE {TABLES[kind][0]} SET dev=? WHERE dev=?", (name, old))  # history follows the rename
    prev.pop(old, None)
    TABLES[kind][1].set()
    return jsonify(ok=True)


@app.delete("/api/<kind>/<path:name>")
@locked
def delete_item(kind, name):
    if kind not in TABLES:
        return bad("Unknown list.", 404)
    gone = next((d for d in items(kind) if d["name"] == name), None)
    save_items(kind, [d for d in items(kind) if d["name"] != name])
    if kind == "devices" and gone:
        ignore(gone["host"], True)
        if gone.get("gateway") and gone.get("unifi_id"):
            ignore(gone["unifi_id"], True)  # its address here may not be one the controller knows
    sql(f"DELETE FROM {TABLES[kind][0]} WHERE dev=?", (name,))
    prev.pop(name, None)
    return jsonify(ok=True)


TILE_TYPES = ("stat", "chart", "summary", "app", "list")


def clean_tile(x):
    if not isinstance(x, dict) or x.get("type") not in TILE_TYPES:
        return None
    def num(k, lo, hi, d):
        try:
            return max(lo, min(hi, int(x.get(k))))
        except (TypeError, ValueError):
            return d
    w = num("w", 1, 12, 3)
    t = {"id": str(x.get("id") or secrets.token_hex(3))[:16], "type": x["type"], "ref": str(x.get("ref", ""))[:40],
         "x": num("x", 0, 12 - w, 0), "y": num("y", 0, 400, 0), "w": w, "h": num("h", 1, 40, 3)}
    if x.get("mode") in ("total", "rx", "tx"):  # the throughput tile: show total, received or sent
        t["mode"] = x["mode"]
    return t


def clean_dash(d):  # whatever is sent, only well-formed tiles and apps are kept
    apps, tabs = {}, {}
    if isinstance(d.get("apps"), dict):
        for k, a in list(d["apps"].items())[:500]:
            if isinstance(a, dict) and re.fullmatch(r"[\w-]{1,32}", str(k)):
                apps[str(k)] = {f: str(a.get(f, ""))[:n] for f, n in (("name", 60), ("url", 500), ("icon", 500))}
                apps[str(k)]["name"] = apps[str(k)]["name"].strip() or "App"
    if isinstance(d.get("tabs"), dict):
        for t in ("home", "network", "servers", "apps"):
            if isinstance(d["tabs"].get(t), list):
                tabs[t] = [c for c in (clean_tile(x) for x in d["tabs"][t][:200]) if c]
    return {"v": str(d.get("v", ""))[:8], "apps": apps, "tabs": tabs}


# ---- each account's own view: its Home layout and look, kept in its users.json record so it goes when the account does ----
ACCENTS = ("rose", "peach", "honey", "sage", "teal", "sky", "stone")
VIEW_PREFS = {"style": ("honeycrisp", "pastel", "stark"), "theme": ("auto", "light", "dark"), "hover": ("none", "glow", "bounce"), "accent": ("lilac", *ACCENTS),
              "accent_honeycrisp": ("blue", *ACCENTS), "fun": ("0", "1"), "bands": ("0", "1"), "range": ("15", "60", "360", "1440", "10080", "43200")}


def clean_view(v):
    v = v if isinstance(v, dict) else {}
    out = {}
    if isinstance(v.get("tabs"), dict):
        out["tabs"] = clean_dash({"tabs": v["tabs"]})["tabs"]
    if isinstance(v.get("prefs"), dict):
        out["prefs"] = {k: x for k, x in v["prefs"].items() if k in VIEW_PREFS and x in VIEW_PREFS[k]}
    if v.get("adopt") is True:  # an account from before views: takes on the look saved in its browser at the next sign-in
        out["adopt"] = True
    return out


def stored_dash():  # the shared app list, and the default layout
    d = read_json(os.path.join(DATA, "dash.json"), {})
    return clean_dash(d) if isinstance(d, dict) and d else {}


def my_record(lst):  # the signed-in account; None for a guest, or with sign-in off
    me = who()
    return None if AUTH_OFF or me["role"] == "guest" else next((x for x in lst if x["name"] == me["name"]), None)


@locked
def migrate_views():  # accounts from before views keep the layout everyone shared until now; new accounts have an empty view and start on the default
    if AUTH_OFF:
        return
    lst, tabs, changed = users(), stored_dash().get("tabs"), False
    for u in lst:
        if "view" not in u:
            u["view"] = {"adopt": True, **({"tabs": tabs} if tabs else {})}
            changed = True
    if changed:
        save_users(lst)


@app.get("/api/dash")
def get_dash():  # the app list, plus the caller's layout and look (or the default layout)
    d = stored_dash()
    u = my_record(users())
    if u is not None:
        view = clean_view(u.get("view"))
        d = {"v": d.get("v", ""), "apps": d.get("apps", {}), "tabs": d.get("tabs", {}), "prefs": view.get("prefs", {}), "adopt": view.get("adopt", False)}
        if "tabs" in view:
            d.update(v="1.0", tabs=view["tabs"])
    for k, tiles in d.get("tabs", {}).items():  # an app someone else removed leaves no empty tile behind
        d["tabs"][k] = [t for t in tiles if t["type"] != "app" or not t["ref"] or t["ref"] in d["apps"]]
    return jsonify(d)


def put_view(u, j):  # saves what was sent of a layout and a look (caller holds the lock and saves the accounts)
    view = clean_view(u.get("view"))
    new = clean_view({k: j[k] for k in ("tabs", "prefs") if k in j})
    if "prefs" in new:
        view.pop("adopt", None)
    u["view"] = {**view, **new}


@app.put("/api/me/view")
@locked
def put_my_view():  # any account, whatever its role, can arrange its own Home and pick its own look
    j, lst = jbody(), users()
    if AUTH_OFF:  # there are no accounts: the layout is the one everybody sees
        if "tabs" in j:
            write_json(os.path.join(DATA, "dash.json"), {**stored_dash(), "v": "1.0", "tabs": clean_view(j).get("tabs", {})})
        return jsonify(ok=True)
    u = my_record(lst)
    if u is None:
        return bad("Guests can't save a view.", 403)
    put_view(u, j)
    save_users(lst)
    return jsonify(ok=True)


@app.put("/api/dash")
@locked
def put_dash():  # editors: the shared app list. A layout sent along goes to the editor's own view, never over the default
    j = request.get_json(silent=True)
    if not isinstance(j, dict):
        return bad("Expected an object.")
    old, d, lst = stored_dash(), clean_dash(j), users()
    u = my_record(lst)
    if "apps" not in j:
        d["apps"] = old.get("apps", {})
    if u is not None and "tabs" in j:
        put_view(u, {"tabs": j["tabs"]})
        save_users(lst)
    if u is not None or "tabs" not in j:
        d["tabs"] = old.get("tabs", {})
    write_json(os.path.join(DATA, "dash.json"), d)
    appicon_sweep(d["apps"])
    for a in d["apps"].values():  # look icons up in the background so they're ready
        if not a["icon"]:
            queue_icon(a["name"])
    return jsonify(ok=True)


@app.get("/api/me")
def me():
    return jsonify(user=who(), setup=needs_setup(), guest=conf()["guest"], auth=not AUTH_OFF, version=VERSION, idle=conf()["idle_minutes"], icons=conf()["icon_source"], remember=bool(session.get("r")))


def recent_fails(key):  # failed attempts in the last five minutes for an address (sign-in) or a name (password change)
    now = time.time()
    if len(fails) > 500:  # forget keys with no recent failures
        for k in [k for k, v in fails.items() if not [t for t in v if now - t < 300]]:
            del fails[k]
    fails[key] = [t for t in fails.get(key, []) if now - t < 300]
    return fails[key]


@app.post("/api/login")
def login():
    j = jbody()
    if j.get("guest"):
        if not conf()["guest"]:
            return bad("Guest access is turned off.", 403)
        session.clear()
        session["g"], session.permanent = 1, True
        return jsonify(ok=True)
    now = time.time()
    recent = recent_fails(request.remote_addr)
    if len(recent) >= conf()["max_attempts"]:
        return bad("Too many attempts. Try again in a few minutes.", 429)
    name = str(j.get("name", "")).strip().lower()
    u = next((x for x in users() if x["name"].lower() == name), None)
    ok = check_password_hash(u["hash"] if u else DUMMY, str(j.get("password", "")))
    if not (u and ok):
        recent.append(now)
        return bad("Wrong name or password.", 401)
    session.clear()
    session["u"], session["h"], session.permanent = u["name"], u["hash"][-12:], bool(j.get("remember"))
    session["t"], session["r"] = int(time.time()), 1 if j.get("remember") else 0
    return jsonify(ok=True)


@app.post("/api/setup")
@locked
def setup():  # first run only: create the admin, then sign them in. Closed for good once any user exists.
    if not needs_setup():
        return bad("Setup is already complete.", 403)
    j = jbody()
    name, email, pw = str(j.get("name", "")).strip()[:40] or USER, str(j.get("email", "")).strip()[:320], str(j.get("password", ""))
    if not EMAIL.match(email):
        return bad("Enter a valid email address.")
    if len(pw) < 8:
        return bad("Use at least 8 characters.")
    u = {"name": name, "hash": generate_password_hash(pw), "role": "admin", "email": email, "view": {}}
    save_users([u])
    session.clear()
    session["u"], session["h"], session.permanent = u["name"], u["hash"][-12:], True
    session["t"], session["r"] = int(time.time()), 1
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.post("/api/me/password")
@locked
def change_password():
    j, lst = jbody(), users()
    u = next((x for x in lst if x["name"] == who()["name"]), None)
    if not u:
        return bad("Guests can't change a password.", 403)
    if u.get("sso"):
        return bad("This account signs in through " + str(u["sso"].get("n", "single sign-on")) + ", so its password is managed there.", 403)
    recent = recent_fails("pw:" + u["name"])  # guessing the current password is limited like signing in
    if len(recent) >= conf()["max_attempts"]:
        return bad("Too many attempts. Try again in a few minutes.", 429)
    if not check_password_hash(u["hash"], str(j.get("current", ""))):
        recent.append(time.time())
        return bad("Current password is wrong.")
    if len(str(j.get("new", ""))) < 8:
        return bad("Use at least 8 characters.")
    u["hash"] = generate_password_hash(str(j["new"]))
    save_users(lst)
    session["h"] = u["hash"][-12:]  # this session stays signed in, others are signed out
    return jsonify(ok=True)


@app.get("/api/users")
def list_users():
    return jsonify(users=[{"name": u["name"], "role": u["role"], "email": u.get("email", ""), "display": u.get("display", ""), "sso": str(u["sso"].get("n", "")) if isinstance(u.get("sso"), dict) else ""} for u in users()], guest=conf()["guest"])


@app.post("/api/users")
@locked
def add_user():
    j, lst = jbody(), users()
    name, pw, role = str(j.get("name", "")).strip()[:40], str(j.get("password", "")), j.get("role", "viewer")
    if not name or role not in ("admin", "user", "viewer"):
        return bad("Enter a name and a role.")
    if len(pw) < 8:
        return bad("Use at least 8 characters.")
    if any(u["name"].lower() == name.lower() for u in lst):
        return bad("That name is already in use.")
    save_users(lst + [{"name": name, "hash": generate_password_hash(pw), "role": role, "view": {}}])
    return jsonify(ok=True)


@app.put("/api/users/<path:name>")
@locked
def edit_user(name):
    j, lst = jbody(), users()
    u = next((x for x in lst if x["name"] == name), None)
    if not u:
        return bad("Not found.", 404)
    if u.get("sso"):
        return bad("Roles for single sign-on accounts come from the identity provider, and they have no password.")
    if "role" in j:
        if j["role"] not in ("admin", "user", "viewer"):
            return bad("Unknown role.")
        if u["role"] == "admin" and j["role"] != "admin" and sum(x["role"] == "admin" and not x.get("sso") for x in lst) < 2:
            return bad("There has to be at least one admin.")
        u["role"] = j["role"]
    if j.get("password"):
        if len(str(j["password"])) < 8:
            return bad("Use at least 8 characters.")
        u["hash"] = generate_password_hash(str(j["password"]))
        if who()["name"] == name:
            session["h"] = u["hash"][-12:]
    save_users(lst)
    return jsonify(ok=True)


@app.delete("/api/users/<path:name>")
@locked
def delete_user(name):
    lst = users()
    u = next((x for x in lst if x["name"] == name), None)
    if not u:
        return bad("Not found.", 404)
    if u["role"] == "admin" and not u.get("sso") and sum(x["role"] == "admin" and not x.get("sso") for x in lst) < 2:  # single sign-on admins don't count: their role can change at their next sign-in
        return bad("There has to be at least one admin.")
    save_users([x for x in lst if x is not u])
    drop_avatar_file(u["name"])
    return jsonify(ok=True)


BRAND_DEF = {"name": "Beacon", "tab": "", "tagline": "", "logo": "", "favicon": ""}
IMG = re.compile(r"^data:image/(png|jpeg|webp|gif|svg\+xml|x-icon|vnd\.microsoft\.icon);base64,[A-Za-z0-9+/=]+$")


def brand():
    b = read_json(BRAND_FILE, {})
    return {**BRAND_DEF, **(b if isinstance(b, dict) else {})}


@app.get("/api/brand")
def get_brand():  # public: the sign-in screen needs it
    return jsonify(brand())


@app.put("/api/brand")
@locked
def put_brand():
    j, b = jbody(), brand()
    for k, n in (("name", 40), ("tab", 80), ("tagline", 140)):
        if k in j:
            b[k] = str(j[k]).strip()[:n]
    for k in ("logo", "favicon"):
        if k in j:
            v = j[k] or ""
            if v and (len(v) > 700000 or not IMG.match(v)):
                return bad("Use a PNG, JPG, WebP, GIF, SVG or ICO image under 500 KB.")
            b[k] = v
    b["name"] = b["name"] or "Beacon"
    write_json(BRAND_FILE, b)
    return jsonify(b)


def ping(host):
    try:
        out = subprocess.run(["ping", "-c", "1", "-W", "2", host], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"time[=<]([\d.]+)", out)
        return float(m.group(1)) if m else None  # None = no reply
    except FileNotFoundError:
        print("WARNING: the ping program is not installed, so servers will show as offline", flush=True)
        return None
    except Exception:
        return None


def sloop():
    sql("CREATE TABLE IF NOT EXISTS pings (dev TEXT, ts REAL, ms REAL)")
    sql("CREATE INDEX IF NOT EXISTS pi ON pings (dev, ts)")
    while True:
        t0 = time.time()
        try:
            with ThreadPoolExecutor(16) as ex:
                res = list(ex.map(lambda s: (s["name"], ping(s["host"])), items("servers")))
            for n, ms in res:
                sql("INSERT INTO pings VALUES (?,?,?)", (n, t0, ms))
                watch("server", n, ms is not None, "It doesn't answer ping.")
            notify_prune("server", {n for n, _ in res})
        except Exception as e:
            print("ping error:", e, flush=True)
        swake.wait(max(1, conf()["server_interval"] - (time.time() - t0)))
        swake.clear()


@app.get("/api/servers")
def servers_data():
    mins, out = minutes_arg(), []
    for s in items("servers"):
        if mins > 1440:
            series = long_pings(s["name"], mins)
        else:
            rows = sql("SELECT ts, ms FROM pings WHERE dev=? AND ts>? ORDER BY ts", (s["name"], time.time() - mins * 60))
            series = [{"ts": r[0], "ms": r[1]} for r in rows]
            step = max(1, len(series) // 300)  # downsample, keeping the newest sample
            series = series[::-1][::step][::-1]
        out.append({"name": s["name"], "host": s["host"], "type": s.get("type", "server"), "series": series})
    return jsonify(interval=conf()["server_interval"], servers=out)


ICON_DIR = os.path.join(DATA, "icons")


def source_url(env, default):
    return (os.environ.get(env) or default).rstrip("/") + "/"


ICON_SOURCES = {  # key: (name shown, base address). Both serve /svg/<name>.svg and /png/<name>.png with lowercase-hyphen names
    "selfhst": ("selfh.st", source_url("SELFHST_ICONS_SOURCE", "https://cdn.jsdelivr.net/gh/selfhst/icons")),  # CC BY 4.0: credit is shown in Settings > About and the README
    "dashboard": ("Dashboard Icons", source_url("DASHBOARD_ICONS_SOURCE", "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons")),  # Apache-2.0
}
DEFAULT_ICONS = "selfhst"
MIME = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "ico": "image/x-icon", "webp": "image/webp", "svg": "image/svg+xml"}
SIGNATURES = {b"\x89PNG": "png", b"\xff\xd8\xff": "jpg", b"GIF8": "gif", b"\x00\x00\x01\x00": "ico"}
iconq, pending, icon_sem = queue.Queue(), set(), threading.BoundedSemaphore(3)


def norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())[:60]


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:60]


def fetch(url, limit=400_000):  # (bytes, None), or (None, "missing" | "network")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Beacon"}), timeout=4) as r:
            data = r.read(limit + 1)
        return (data, None) if len(data) <= limit else (None, "missing")
    except urllib.error.HTTPError as e:
        return None, "missing" if e.code in (403, 404, 410) else "network"
    except Exception:
        return None, "network"


UNSAFE_SVG = re.compile(rb"<script|<foreignobject|<iframe|<embed|<object|<!entity|javascript:|\bon[a-z]+\s*=")  # scripts, embedded pages and event handlers never belong in an icon


def image_kind(data):  # what the bytes really are, or None when they aren't a safe image
    for sig, kind in SIGNATURES.items():
        if data.startswith(sig):
            return kind
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    low = data.lower()
    if data[:600].lstrip().lower().startswith((b"<svg", b"<?xml")) and b"<svg" in data[:2000].lower() and not UNSAFE_SVG.search(low):
        return "svg"
    return None


def icon_candidates(name):  # the chosen collection only (Settings > About); icon names are lowercase with hyphens
    label, base = ICON_SOURCES[conf()["icon_source"]]
    out, n, sl = [], norm(name), slug(name)
    for k in dict.fromkeys([sl, n]):
        if k:
            out += [(label, f"{base}svg/{k}.svg"), (label, f"{base}png/{k}.png")]
    return out


def clear_icons():  # cached icons and remembered misses; icons are fetched again when needed
    files = os.listdir(ICON_DIR) if os.path.isdir(ICON_DIR) else []
    for f in files:
        os.remove(os.path.join(ICON_DIR, f))
    return len([f for f in files if f.rsplit(".", 1)[-1] in MIME])


def icon_path(key):
    for ext in MIME:
        p = os.path.join(ICON_DIR, f"{key}.{ext}")
        if os.path.exists(p):
            return p


def resolve_icon(name):  # find an icon for an app name and keep a copy; remembers misses so it doesn't keep asking
    key = norm(name)
    if not key:
        return {"found": False, "why": "missing"}
    p = icon_path(key)
    if p:
        return {"found": True, "source": read_json(os.path.join(ICON_DIR, key + ".src"), {}).get("source", "cache")}
    miss_file = os.path.join(ICON_DIR, key + ".none")
    miss = read_json(miss_file, None)
    if isinstance(miss, dict) and time.time() - miss.get("t", 0) < (7 * 86400 if miss.get("why") == "missing" else 600):
        return {"found": False, "why": miss.get("why", "missing")}
    if not icon_sem.acquire(timeout=15):
        return {"found": False, "why": "busy"}
    try:
        os.makedirs(ICON_DIR, exist_ok=True)
        net, until = False, time.time() + 10  # give up after about ten seconds in total
        for source, url in icon_candidates(name):
            if time.time() > until:
                net = True
                break
            data, err = fetch(url)
            net = net or err == "network"
            kind = image_kind(data) if data else None
            if kind:
                with open(os.path.join(ICON_DIR, f"{key}.{kind}"), "wb") as f:
                    f.write(data)
                write_json(os.path.join(ICON_DIR, key + ".src"), {"source": source})
                return {"found": True, "source": source}
        why = "network" if net else "missing"
        write_json(miss_file, {"t": time.time(), "why": why})
        return {"found": False, "why": why}
    finally:
        icon_sem.release()


def queue_icon(name):  # fetched in the background, so a slow network never holds up the page
    k = norm(name)
    if k and k not in pending and not icon_path(k):
        pending.add(k)
        iconq.put(name)


def icon_worker():
    while True:
        name = iconq.get()
        try:
            resolve_icon(name)
        except Exception as e:
            print("icon error:", e, flush=True)
        finally:
            pending.discard(norm(name))


@app.get("/api/icon")
def get_icon():
    name = request.args.get("name", "")[:100]
    p = icon_path(norm(name))
    if not p:
        d = read_json(os.path.join(DATA, "dash.json"), {})  # only apps on the Apps page are looked up, so nobody can make the server fetch or store arbitrary names
        if isinstance(d, dict) and norm(name) in {norm(a.get("name", "")) for a in (d.get("apps") or {}).values() if isinstance(a, dict)}:
            queue_icon(name)
        return bad("No icon yet.", 404)
    r = send_file(p, mimetype=MIME[p.rsplit(".", 1)[1]])
    r.headers["Cache-Control"] = "private, max-age=86400"
    r.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return r


@app.post("/api/icon/resolve")
def post_icon():
    name = str((jbody()).get("name", "")).strip()[:100]
    return jsonify(resolve_icon(name)) if name else bad("Enter a name first.")


# Custom app icons: a picture uploaded for one app (Apps > Edit). Kept apart from the icon cache, so "Clear icon cache" and a change of icon source leave them alone.
APPICONS = os.path.join(DATA, "appicons")
APPICON_MAX = 200_000
APPICON_ID = re.compile(r"[\w-]{1,32}")  # the same ids the Apps page gives its apps (see clean_dash), so an id never reaches the file system as a path


def appicon_files(aid):
    return [os.path.join(APPICONS, f"{aid}.{ext}") for ext in MIME if os.path.exists(os.path.join(APPICONS, f"{aid}.{ext}"))]


def appicon_sweep(apps):  # forget pictures no app uses any more; a young file is left alone, since its app may not be saved yet
    keep = {k for k, a in apps.items() if str(a.get("icon", "")).startswith(f"/api/appicon/{k}")}
    for f in os.listdir(APPICONS) if os.path.isdir(APPICONS) else []:
        p = os.path.join(APPICONS, f)
        if f.rsplit(".", 1)[0] not in keep and time.time() - os.path.getmtime(p) > 600:
            try:
                os.remove(p)
            except OSError:
                pass


@app.post("/api/appicon/<aid>")
def post_appicon(aid):  # the picture itself as the body; answers with the address to put in the app's icon field
    if not APPICON_ID.fullmatch(aid):
        return bad("Not a valid app.", 404)
    if (request.content_length or 0) > APPICON_MAX:
        return bad("Pick a smaller picture (under 200 KB).", 413)
    data = request.get_data(cache=False)
    if len(data) > APPICON_MAX:
        return bad("Pick a smaller picture (under 200 KB).", 413)
    kind = image_kind(data)
    if not kind:
        return bad("Pick a PNG, JPEG, WebP, GIF, ICO or SVG picture (an SVG can't contain scripts).")
    os.makedirs(APPICONS, exist_ok=True)
    for p in appicon_files(aid):
        os.remove(p)
    tmp = os.path.join(APPICONS, f"{aid}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, os.path.join(APPICONS, f"{aid}.{kind}"))
    return jsonify(url=f"/api/appicon/{aid}?v={int(time.time() * 1000)}")


@app.delete("/api/appicon/<aid>")
def delete_appicon(aid):
    if not APPICON_ID.fullmatch(aid):
        return bad("Not a valid app.", 404)
    for p in appicon_files(aid):
        os.remove(p)
    return jsonify(ok=True)


@app.get("/api/appicon/<aid>")
def get_appicon(aid):
    p = appicon_files(aid)[0] if APPICON_ID.fullmatch(aid) and appicon_files(aid) else None
    if not p:
        return bad("No icon.", 404)
    r = send_file(p, mimetype=MIME[p.rsplit(".", 1)[1]])
    r.headers["Cache-Control"] = "private, max-age=86400"  # the address carries a version, so a new picture is never hidden behind an old one
    r.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return r


# ---- Backup and restore: the settings (not the history) as one zip file, Settings > Backup.
# A backup holds the settings files, the pinned SSH keys and the pictures people uploaded. It leaves out the history database and the icon cache (both are rebuilt by monitoring) and secret.key (restoring only signs everyone out).
# Devices found through the UniFi API are in it like any other: after discovery they are the user's own entries (they can be renamed, and history follows the name), and discovery can't give back a rename.
BACKUPS = os.path.join(DATA, "backups")  # the settings as they were just before each restore
BACKUP_FORMAT = 1
BACKUP_JSON = ("config.json", "devices.json", "servers.json", "dash.json", "settings.json", "brand.json", "unifi.json", "notify.json", "sso.json", "autobackup.json", "users.json")
BACKUP_PRIVATE = ("config.json", "unifi.json", "notify.json", "sso.json", "autobackup.json", "users.json")  # kept readable by Beacon only, like the originals
BACKUP_LABEL = {"devices.json": "Network devices", "servers.json": "Servers", "dash.json": "Apps and layouts", "settings.json": "Monitoring settings", "brand.json": "Branding", "unifi.json": "UniFi sites", "notify.json": "Notifications", "sso.json": "Single sign-on", "autobackup.json": "Automatic backups", "users.json": "Accounts", "config.json": "config.json", "known_hosts": "Pinned SSH keys"}
BACKUP_DIRS = {"appicons": (APPICONS, re.compile(r"[\w-]{1,32}\.(?:png|jpg|webp|gif|svg|ico)")), "avatars": (AVATARS, re.compile(r"[0-9a-f]{24}\.(?:png|jpg|webp)"))}
BACKUP_MAX = 25_000_000  # the file (the page's ordinary limit is smaller; see post_restore)
BACKUP_UNPACKED = 40_000_000  # everything in it, once unpacked: a small zip can hold a huge file
BACKUP_PART = 2_000_000  # one settings file
BACKUP_PIC = 600_000  # one picture


class BackupError(Exception):
    pass


def bk_items(name, v, server):  # the device or server list, cut down to what Beacon reads
    if not isinstance(v, list) or len(v) > 1000:
        raise BackupError(f"{name} in the backup isn't a list Beacon can read.")
    out, seen = [], set()
    for d in v:
        n, h = (d.get("name"), d.get("host")) if isinstance(d, dict) else (None, None)
        if not isinstance(n, str) or not n.strip() or len(n) > 60 or not isinstance(h, str) or not HOST.match(h) or n in seen:
            raise BackupError(f"{name} in the backup has an entry without a valid name and address, or a name that is used twice.")
        seen.add(n)
        e = {"name": n, "host": h}
        if server:
            e["type"] = "vm" if d.get("type") == "vm" else "server"
        else:  # what the SSH check reads, set by hand in devices.json or config.json, and how the device was added
            e.update({k: d[k][:m] for k, m in (("user", 64), ("password", 200), ("key_file", 300)) if isinstance(d.get(k), str) and d[k]})
            if isinstance(d.get("port"), int) and not isinstance(d["port"], bool) and 1 <= d["port"] <= 65535:
                e["port"] = d["port"]
            if d.get("source") in ("manual", "unifi", "config"):
                e["source"] = d["source"]
            e.update({k: d[k][:m] for k, m in (("source_site", 40), ("unifi_id", 64), ("unifi_site", 64)) if isinstance(d.get(k), str) and d[k]})
            if d.get("gateway") is True:
                e["gateway"] = True
        out.append(e)
    return out


def bk_dict(name, v):
    if not isinstance(v, dict):
        raise BackupError(f"{name} in the backup isn't in the form Beacon expects.")
    return v


def bk_users(v):
    if not isinstance(v, list) or not 1 <= len(v) <= 500:
        raise BackupError("The backup has no accounts, so nobody could sign in after restoring it.")
    out, seen = [], set()
    for u in v:
        if not (isinstance(u, dict) and isinstance(u.get("name"), str) and 0 < len(u["name"]) <= 80 and isinstance(u.get("hash"), str) and u["hash"] and u.get("role") in ("admin", "user", "viewer") and u["name"] not in seen):
            raise BackupError("users.json in the backup has a damaged account.")
        seen.add(u["name"])
        u = dict(u)
        for k in ("display", "email"):
            if k in u and not isinstance(u[k], str):
                del u[k]
        if "sso" in u and not isinstance(u["sso"], dict):
            del u["sso"]
        a = u.get("avatar")
        if "avatar" in u and not (isinstance(a, dict) and a.get("t") in IMG_MIME and isinstance(a.get("v"), int)):
            del u["avatar"]
        if "view" in u:
            u["view"] = clean_view(u["view"])
        out.append(u)
    if not any(u["role"] == "admin" for u in out):
        raise BackupError("The backup has no administrator account, so nobody could manage Beacon after restoring it.")
    return out


def bk_unifi(v):
    v = bk_dict("unifi.json", v)
    sites = v.get("sites", [])
    if not isinstance(sites, list) or len(sites) > 20 or not all(isinstance(s, dict) and all(isinstance(s.get(k, ""), str) for k in ("id", "name", "url", "key", "site")) for s in sites):
        raise BackupError("The UniFi sites in the backup are damaged.")
    return v


def bk_auto(v):  # the schedules and the share's details come back; how the last runs went doesn't, and the network copy stays off until someone turns it on (a doctored backup can't make Beacon send its secrets somewhere new)
    v = ab_tidy(bk_dict("autobackup.json", v))
    for c in v.values():
        c.update({"last_run": None, "last_ok": None, "last_try": 0.0, "last_error": "", "last_warn": "", "last_name": "", "last_size": 0})
    v["network"]["enabled"] = False
    return v


def bk_brand(v):
    v = bk_dict("brand.json", v)
    for k in ("logo", "favicon"):
        x = v.get(k)
        if x and (not isinstance(x, str) or len(x) > 700000 or not IMG.match(x)):
            raise BackupError("The logo in the backup isn't a picture Beacon accepts.")
    return v


BACKUP_CHECK = {"devices.json": lambda v: bk_items("devices.json", v, False), "servers.json": lambda v: bk_items("servers.json", v, True), "dash.json": lambda v: clean_dash(bk_dict("dash.json", v)),
                "users.json": bk_users, "unifi.json": bk_unifi, "autobackup.json": lambda v: bk_auto(v), "brand.json": bk_brand, **{n: (lambda v, n=n: bk_dict(n, v)) for n in ("config.json", "settings.json", "notify.json", "sso.json")}}


def describe(p):  # what a set of parsed backup files holds, for the manifest and for the preview before a restore
    lst = lambda v: v if isinstance(v, list) else []
    dev, by = lst(p.get("devices.json")), {}
    for d in dev:
        k = d.get("source") if isinstance(d, dict) and d.get("source") in ("manual", "unifi", "config") else "unknown"
        by[k] = by.get(k, 0) + 1
    users, apps = lst(p.get("users.json")), p.get("dash.json", {}).get("apps", {}) if isinstance(p.get("dash.json"), dict) else {}
    return {"devices": len(dev), "devices_by": by, "servers": len(lst(p.get("servers.json"))), "apps": len(apps) if isinstance(apps, dict) else 0, "users": len(users),
            "sites": len(lst(p.get("unifi.json", {}).get("sites"))) if isinstance(p.get("unifi.json"), dict) else 0, "notify": "notify.json" in p, "sso": "sso.json" in p,
            "autobackup": {"local": bool(((p.get("autobackup.json") or {}).get("local") or {}).get("enabled")), "network": bool(((p.get("autobackup.json") or {}).get("network") or {}).get("host"))} if isinstance(p.get("autobackup.json"), dict) else None,
            "hostkeys": len([x for x in str(p.get("known_hosts", "")).splitlines() if x.strip() and not x.startswith("#")]), "icons": len(p.get("appicons", {})), "avatars": len(p.get("avatars", {}))}


def make_backup():  # the zip's bytes
    buf, parts = io.BytesIO(), {}
    with jlock, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n in BACKUP_JSON + ("known_hosts",):
            p = os.path.join(DATA, n)
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    b = f.read()
                z.writestr(n, b)
                try:
                    parts[n] = json.loads(b) if n != "known_hosts" else b.decode("utf-8", "replace")
                except ValueError:
                    pass
        for d, (path, pat) in BACKUP_DIRS.items():
            parts[d] = {}
            for f in sorted(os.listdir(path)) if os.path.isdir(path) else []:
                if pat.fullmatch(f):
                    with open(os.path.join(path, f), "rb") as fh:
                        parts[d][f] = fh.read()
                    z.writestr(f"{d}/{f}", parts[d][f])
        z.writestr("backup.json", json.dumps({"app": "beacon", "format": BACKUP_FORMAT, "version": VERSION, "created": time.time(), "contents": describe(parts)}, indent=2))
    return buf.getvalue()


def read_backup(data):  # -> (the files, cleaned and checked, and the manifest); nothing is written
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise BackupError("That isn't a Beacon backup: it isn't a zip file.")
    infos = {i.filename: i for i in z.infolist() if not i.is_dir()}
    if len(infos) > 2000 or sum(i.file_size for i in infos.values()) > BACKUP_UNPACKED:
        raise BackupError("That file is too big to be a Beacon backup.")
    used = [0]

    def read(name, limit):  # never more than limit bytes, whatever the zip claims about itself
        if infos[name].flag_bits & 1:
            raise BackupError("That backup is password protected, which Beacon doesn't support.")
        try:
            with z.open(infos[name]) as f:
                b = f.read(limit + 1)
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError, ValueError):
            raise BackupError(f"{name} in the backup is damaged.")
        used[0] += len(b)
        if len(b) > limit or used[0] > BACKUP_UNPACKED:
            raise BackupError(f"{name} in the backup is too large.")
        return b

    if "backup.json" not in infos:
        raise BackupError("That zip has no backup.json, so it isn't a Beacon backup.")
    try:
        man = json.loads(read("backup.json", 200_000))
    except ValueError:
        man = None
    if not isinstance(man, dict) or man.get("app") != "beacon" or not isinstance(man.get("format"), int) or isinstance(man.get("format"), bool) or man["format"] < 1:
        raise BackupError("That isn't a Beacon backup.")
    if man["format"] > BACKUP_FORMAT:
        raise BackupError("This backup was made by a newer Beacon. Update Beacon first, then restore it.")
    parts = {}
    for n in BACKUP_JSON:
        if n in infos:
            try:
                v = json.loads(read(n, BACKUP_PART).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise BackupError(f"{n} in the backup is damaged.")
            if n == "autobackup.json":
                parts["_net_was_on"] = isinstance(v, dict) and isinstance(v.get("network"), dict) and v["network"].get("enabled") is True
            try:
                parts[n] = BACKUP_CHECK[n](v)
            except (KeyError, TypeError, AttributeError, ValueError):
                raise BackupError(f"{n} in the backup is damaged.")
    if "known_hosts" in infos:
        try:
            parts["known_hosts"] = read("known_hosts", BACKUP_PART).decode("utf-8")
        except UnicodeDecodeError:
            raise BackupError("known_hosts in the backup is damaged.")
    for d, (_, pat) in BACKUP_DIRS.items():  # pictures are checked by what they are; one that isn't what its name says is left out
        kind = image_kind if d == "appicons" else image_type
        parts[d] = {}
        for n in infos:
            h, _, f = n.partition("/")
            if h == d and pat.fullmatch(f):
                b = read(n, BACKUP_PIC)
                if kind(b) == f.rsplit(".", 1)[1]:
                    parts[d][f] = b
    return parts, man


def put_file(path, data, mode=0o600):  # whole or not at all
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def apply_backup(parts):  # replaces what the backup holds; what it doesn't hold stays as it is -> the name of the safety copy
    with jlock:
        safety, _ = snap_new("before-restore")
        for f in [x[0] for x in snap_files() if x[1] == "before-restore"][5:]:  # the five latest are kept
            os.remove(os.path.join(BACKUPS, f))
        for d, (path, pat) in BACKUP_DIRS.items():
            if parts.get(d):
                os.makedirs(path, exist_ok=True)
                for f, b in parts[d].items():
                    put_file(os.path.join(path, f), b, 0o644)
        users = parts.get("users.json")
        if users is not None:  # a picture the backup didn't bring is dropped from the account, and pictures nobody uses any more go
            have = set(os.listdir(AVATARS)) if os.path.isdir(AVATARS) else set()
            for u in users:
                if "avatar" in u and os.path.basename(avatar_file(u["name"], u["avatar"]["t"])) not in have:
                    del u["avatar"]
            used = {os.path.basename(avatar_file(u["name"], u["avatar"]["t"])) for u in users if "avatar" in u}
            for f in have - used:
                try:
                    os.remove(os.path.join(AVATARS, f))
                except OSError:
                    pass
        for n in BACKUP_JSON:  # accounts last: if anything fails before that, the people who can sign in now still can
            if n in parts and n != "users.json":
                (write_private if n in BACKUP_PRIVATE else write_json)(os.path.join(DATA, n), parts[n], indent=2)
        if "known_hosts" in parts:
            with hklock:
                put_file(KNOWN_HOSTS, parts["known_hosts"].encode())
        if users is not None:
            save_users(users)
            migrate_views()  # accounts from an older backup
        if "dash.json" in parts:
            appicon_sweep(parts["dash.json"]["apps"])
            for a in parts["dash.json"]["apps"].values():
                if not a["icon"]:
                    queue_icon(a["name"])
        for m in (UF["conn"], UF["state"], API_NAMES, KINDS, prev):  # what was worked out from the old settings
            m.clear()
        wake.set()
        swake.set()
    return safety


@app.errorhandler(413)
def too_big(e):
    return bad("That file is too big.", 413)


@app.get("/api/backup")
def get_backup():  # admin: the settings as a zip
    name = bk_slug()
    r = send_file(io.BytesIO(make_backup()), mimetype="application/zip", as_attachment=True, download_name=f"{name}-backup-{time.strftime('%Y%m%d-%H%M')}.zip")
    r.headers["Cache-Control"] = "no-store"  # it holds password hashes and API keys
    return r


def restore_data(data, dry):  # the zip's bytes -> the response: what is in it (dry) or the restore itself
    try:
        parts, man = read_backup(data)
    except BackupError as e:
        return bad(str(e))
    users, me = parts.get("users.json"), who()
    stays = AUTH_OFF or users is None or any(u["name"] == me["name"] and u["role"] == "admin" and u["hash"][-12:] == session.get("h") for u in users)
    info = {**describe(parts), "version": str(man.get("version", ""))[:20], "created": man["created"] if isinstance(man.get("created"), (int, float)) and not isinstance(man.get("created"), bool) else None, "net_off": parts.get("_net_was_on") is True}
    left = [BACKUP_LABEL[n] for n in BACKUP_LABEL if n not in parts and os.path.exists(os.path.join(DATA, n))]  # settings here that the backup knows nothing about
    if dry:
        return jsonify(ok=True, dry=True, info=info, signed_out=not stays, left=left)
    try:
        safety = apply_backup(parts)
    except OSError as e:
        return bad("Couldn't write the restored files: " + str(e), 500)
    return jsonify(ok=True, info=info, safety=safety, signed_out=not stays, left=left)


@app.post("/api/backup/restore")
@locked
def post_restore():  # admin: the zip as the body; ?dry=1 only says what is in it and what would change
    try:
        request.max_content_length = BACKUP_MAX  # a backup can be bigger than anything else the page sends
    except AttributeError:
        pass
    data = request.get_data(cache=False)
    if not data:
        return bad("Choose a backup file.")
    return restore_data(data, bool(request.args.get("dry")))


# ---- Automatic backups: snapshots kept on this server, and copies sent to a network share (SMB, FTP or FTPS). Each has its own schedule and its own retention.
# The schedule follows the UniFi device check's rules (server time; the first automatic run is the next scheduled time; a changed schedule starts its clock again).
# Retention only ever removes AUTOMATIC backups (never manual ones, never a copy made before a restore), and never the newest one.
AB_FILE = os.path.join(DATA, "autobackup.json")
AB_FREQ = ("daily", "weekly", "biweekly", "monthly")
AB_UNITS = {"days": 1, "weeks": 7, "months": 30, "years": 365}
AB_MAXN = {"days": 3650, "weeks": 520, "months": 120, "years": 10}
AB_RETRY = 1800  # after a failed automatic backup, try again no sooner than this
AB_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
AB_LOCAL = {"enabled": True, "freq": "biweekly", "weekday": 6, "day": 1, "at": "03:00", "keep": {"mode": "age", "n": 1, "unit": "years"}}  # every other Sunday, kept for a year
AB_NET = {"enabled": False, "freq": "weekly", "weekday": 6, "day": 1, "at": "03:30", "keep": {"mode": "forever", "n": 1, "unit": "years"}}  # every Sunday, kept forever
AB_STATE = ("last_run", "last_ok", "last_try", "last_error", "last_warn", "last_name", "last_size")
SNAP = re.compile(r"(auto|manual|before-restore)-(\d{8})-(\d{6})(?:-\d+)?\.zip")  # a snapshot kept on this server
NETNAME = re.compile(r"([a-z0-9-]{1,40})-(auto|manual)-(\d{8})-(\d{6})\.zip")  # a copy on the share: <name of this Beacon>-<kind>-<when>.zip
NETPORT = {"smb": 445, "ftp": 21, "ftps": 21}
AB_RUN = {"local": threading.Lock(), "network": threading.Lock()}  # one backup of each kind at a time
NETLOCK = threading.Lock()  # and one conversation with the share at a time


class NetError(BackupError):
    pass


def bk_slug():  # what this Beacon is called in file names
    return re.sub(r"[^a-z0-9]+", "-", str(brand().get("name", "")).lower()).strip("-")[:30] or "beacon"


def ab_folder(v):  # a folder on the share like "beacon/home" ("" = the top), or None when it isn't one
    v = str(v or "").strip().strip("/")
    if not v:
        return ""
    segs = v.split("/")
    return v if len(segs) <= 5 and all(re.fullmatch(r"\w[\w .-]{0,59}", s) and not s.endswith((" ", ".")) for s in segs) else None


def ab_keep(v, d):  # how long automatic backups are kept: forever, for N days/weeks/months/years, or the latest N
    v = v if isinstance(v, dict) else {}
    mode = v.get("mode") if v.get("mode") in ("forever", "age", "count") else d["mode"]
    unit = v.get("unit") if v.get("unit") in AB_UNITS else d["unit"]
    return {"mode": mode, "n": whole(v.get("n", d["n"]), d["n"], 1, 1000 if mode == "count" else AB_MAXN[unit]), "unit": unit}


def ab_tidy(raw):  # both targets, tidied so a hand-edited file can't break anything
    raw = raw if isinstance(raw, dict) else {}
    num = lambda x: x if isinstance(x, (int, float)) and not isinstance(x, bool) else None
    out = {}
    for t, d in (("local", AB_LOCAL), ("network", AB_NET)):
        c = raw.get(t) if isinstance(raw.get(t), dict) else {}
        at = str(c.get("at", ""))
        o = {"enabled": c.get("enabled", d["enabled"]) is True, "freq": c.get("freq") if c.get("freq") in AB_FREQ else d["freq"], "weekday": whole(c.get("weekday", d["weekday"]), d["weekday"], 0, 6),
             "day": whole(c.get("day", d["day"]), d["day"], 1, 28), "at": at if AB_TIME.fullmatch(at) else d["at"], "keep": ab_keep(c.get("keep"), d["keep"]),
             "last_run": num(c.get("last_run")), "last_ok": num(c.get("last_ok")), "last_try": num(c.get("last_try")) or 0.0, "last_error": str(c.get("last_error") or "")[:300],
             "last_warn": str(c.get("last_warn") or "")[:300], "last_name": str(c.get("last_name") or "")[:100], "last_size": whole(c.get("last_size", 0), 0, 0, 10 ** 12)}
        if t == "network":
            host, share, folder = str(c.get("host", "")).strip(), str(c.get("share", "")).strip(), ab_folder(c.get("folder", "beacon"))
            o.update({"protocol": c.get("protocol") if c.get("protocol") in NETPORT else "smb", "host": host if HOST.match(host) else "", "port": ab_int(c.get("port", 0), 0, 65535) or 0,
                      "share": share if re.fullmatch(r"[\w$ .-]{1,80}", share) else "", "folder": "beacon" if folder is None else folder, "user": str(c.get("user", ""))[:128],
                      "password": str(c.get("password", ""))[:200], "domain": str(c.get("domain", ""))[:64], "verify": c.get("verify") is True})
        out[t] = o
    return out


def ab_saved():
    return ab_tidy(read_json(AB_FILE, {}))


def ab_record(t, **kw):  # how a backup went (under the lock, on top of whatever was saved meanwhile)
    with jlock:
        cfg = ab_saved()
        cfg[t].update(kw)
        write_private(AB_FILE, cfg)


def ab_times(c, now):  # the most recent scheduled time at or before now, and the first one after it (server time)
    h, m = map(int, c["at"].split(":"))
    at = lambda day: time.mktime(_dt.datetime.combine(day, _dt.time(h, m)).timetuple())
    today, step = _dt.date.fromtimestamp(now), _dt.timedelta
    if c["freq"] == "daily":
        day = today if at(today) <= now else today - step(days=1)
        return at(day), at(day + step(days=1))
    if c["freq"] in ("weekly", "biweekly"):
        day = today - step(days=(today.weekday() - c["weekday"]) % 7)
        if at(day) > now:
            day -= step(days=7)
        if c["freq"] == "biweekly" and ((day.toordinal() - 1) // 7) % 2:  # every other week, always the same weeks
            day -= step(days=7)
        return at(day), at(day + step(days=7 if c["freq"] == "weekly" else 14))
    day = _dt.date(today.year, today.month, c["day"])
    if at(day) > now:
        day = _dt.date(today.year - (today.month == 1), (today.month - 2) % 12 + 1, c["day"])
    return at(day), at(_dt.date(day.year + (day.month == 12), day.month % 12 + 1, c["day"]))


def ab_ready(t, c):  # is the target set up well enough to run?
    return c["enabled"] and (t == "local" or not ab_net_need(c))


def ab_due(c, now):  # a backup has been missed (the container was down, say) and it isn't just waiting to retry; None-clock = not started
    return c["last_run"] is not None and c["last_run"] < ab_times(c, now)[0] and now - c["last_try"] >= AB_RETRY


def ab_next(t, c, now):  # when the next automatic backup happens (now = due); None when off
    if not ab_ready(t, c):
        return None
    prev, nxt = ab_times(c, now)
    return nxt if c["last_run"] is None or c["last_run"] >= prev else now


def ab_expired(items, keep, now):  # which automatic backups, given as (name, time), to remove; the newest is never one of them
    items = sorted(items, key=lambda x: -x[1])[1:]
    if keep["mode"] == "age":
        cut = now - keep["n"] * AB_UNITS[keep["unit"]] * 86400
        return [n for n, ts in items if ts < cut]
    if keep["mode"] == "count":
        return [n for n, ts in items[keep["n"] - 1:]]
    return []


def stamp_time(s):  # "20261227030000" -> when
    return time.mktime(time.strptime(s, "%Y%m%d%H%M%S"))


# -- snapshots kept on this server (/data/backups)
def snap_new(kind, now=None):  # writes a snapshot of the settings -> (its name, its size)
    data = make_backup()
    os.makedirs(BACKUPS, mode=0o700, exist_ok=True)
    stamp, n = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)), 1
    name = f"{kind}-{stamp}.zip"
    while os.path.exists(os.path.join(BACKUPS, name)):  # two in one second still keep both
        n += 1
        name = f"{kind}-{stamp}-{n}.zip"
    put_file(os.path.join(BACKUPS, name), data)
    return name, len(data)


def snap_files():  # every snapshot on this server, newest first: (name, kind, when, size)
    out = []
    for f in os.listdir(BACKUPS) if os.path.isdir(BACKUPS) else []:
        m = SNAP.fullmatch(f)
        try:
            if m:
                out.append((f, m[1], stamp_time(m[2] + m[3]), os.path.getsize(os.path.join(BACKUPS, f))))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda x: (x[2], x[0]), reverse=True)


def snap_info(path):  # what a snapshot says about itself, or None when it can't be read
    try:
        with zipfile.ZipFile(path) as z, z.open("backup.json") as f:
            man = json.loads(f.read(200_001))
        c = man.get("contents") if isinstance(man.get("contents"), dict) else {}
        return {"version": str(man.get("version", ""))[:20], **{k: c.get(k) for k in ("devices", "servers", "apps", "users")}}
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return None


def snap_prune(keep, now):
    for n in ab_expired([(f[0], f[2]) for f in snap_files() if f[1] == "auto"], keep, now):
        try:
            os.remove(os.path.join(BACKUPS, n))
        except OSError:
            pass


# -- copies on a network share
def net_need(c):  # what is missing before a share can be used, in words ("" = nothing)
    if not c["host"]:
        return "Enter the server to back up to."
    if c["protocol"] == "smb" and not c["share"]:
        return "Enter the name of the share."
    if c["protocol"] == "smb" and not c["user"]:
        return "Enter a user name for the share."
    return ""


ab_net_need = net_need


def net_msg(e, c):  # a failure from either protocol, in words
    s = str(e)
    low, where = s.lower(), f"{c['host']}:{c['port'] or NETPORT[c['protocol']]}"
    if isinstance(e, socket.gaierror) or "name or service not known" in low or "getaddrinfo" in low or "nodename nor servname" in low:
        return f"Couldn't find a server called {c['host']}."
    if isinstance(e, (socket.timeout, TimeoutError)) or "timed out" in low:
        return f"{where} didn't answer in time."
    if isinstance(e, ConnectionRefusedError) or "connection refused" in low or "failed to connect" in low or "no route to host" in low or "unreachable" in low:
        return f"Couldn't connect to {where}. Check the server, the port and that sharing is switched on."
    if "logon_failure" in low or "login incorrect" in low or low.startswith("530") or "authentication" in low or "password" in low and "wrong" in low:
        return "The server refused the user name or password."
    if "access_denied" in low or "permission denied" in low or low.startswith("550") and "denied" in low:
        return "That account isn't allowed to read and write there."
    if isinstance(e, ssl.SSLError) or "certificate" in low:
        return "The server's certificate wasn't accepted. If you trust it, untick \"Check the server's certificate\"."
    if "no such file" in low or "not_found" in low or "bad_network_name" in low:
        return "The share or folder wasn't found. Check the share name."
    return s[:200] or e.__class__.__name__


def guarded(fn):  # every failure inside a store becomes a NetError with a plain message
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        try:
            return fn(self, *a, **k)
        except NetError:
            raise
        except Exception as e:
            raise NetError(net_msg(e, self.c))
    return wrapper


class NetStore:  # one conversation with a share: open it with `with`, then ls / read / write / rm
    def __init__(self, c):
        self.c = c

    def __enter__(self):
        if not NETLOCK.acquire(timeout=120):
            raise NetError("Another network backup is still running.")
        try:
            self.open()
        except BaseException:
            self.close()
            NETLOCK.release()
            raise
        return self

    def __exit__(self, *a):
        try:
            self.close()
        finally:
            NETLOCK.release()


class FtpStore(NetStore):  # FTP, or FTP over TLS ("explicit" FTPS)
    f = None

    @guarded
    def open(self):
        c = self.c
        if c["protocol"] == "ftps":
            ctx = ssl.create_default_context()
            if not c["verify"]:
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            self.f = ftplib.FTP_TLS(context=ctx, timeout=30, encoding="utf-8")
        else:
            self.f = ftplib.FTP(timeout=30, encoding="utf-8")
        self.f.connect(c["host"], c["port"] or 21)
        self.f.login(c["user"] or "anonymous", c["password"])
        if c["protocol"] == "ftps":
            self.f.prot_p()
        self.f.voidcmd("TYPE I")
        self.home = self.f.pwd()  # where every folder is counted from

    def close(self):
        if self.f:
            try:
                self.f.quit()
            except Exception:
                try:
                    self.f.close()
                except Exception:
                    pass

    def cd(self, create):  # into the folder, from the top each time (False = it isn't there)
        self.f.cwd(self.home)
        for seg in self.c["folder"].split("/") if self.c["folder"] else []:
            try:
                self.f.cwd(seg)
            except ftplib.error_perm:
                if not create:
                    return False
                self.f.mkd(seg)
                self.f.cwd(seg)
        return True

    @guarded
    def ls(self):
        if not self.cd(False):
            return []
        try:
            return [(n, int(x.get("size") or -1)) for n, x in self.f.mlsd(facts=["type", "size"]) if x.get("type") == "file"]
        except ftplib.error_perm:  # no MLSD (vsftpd, for one): names, then sizes
            try:
                names = [n.rsplit("/", 1)[-1] for n in self.f.nlst()]
            except ftplib.error_perm as e:
                if str(e).startswith("550"):  # "no files"
                    return []
                raise
            return [(n, self.f.size(n) or -1) for n in names]

    @guarded
    def read(self, name, limit):
        if not self.cd(False):
            raise NetError("The folder wasn't found.")
        buf = io.BytesIO()

        def take(b):
            buf.write(b)
            if buf.tell() > limit:
                raise NetError("That file is too big to be a Beacon backup.")
        self.f.retrbinary("RETR " + name, take)
        return buf.getvalue()

    @guarded
    def write(self, name, data):  # whole or not at all: sent under another name, then renamed
        self.cd(True)
        self.f.storbinary(f"STOR {name}.part", io.BytesIO(data))
        try:
            self.f.delete(name)
        except ftplib.error_perm:
            pass
        self.f.rename(f"{name}.part", name)

    @guarded
    def rm(self, name):
        if self.cd(False):
            self.f.delete(name)


class SmbStore(NetStore):  # a Windows/Samba share (SMB 2/3), through the smbprotocol package
    s = None

    @guarded
    def open(self):
        try:
            import smbclient
        except ImportError:
            raise NetError("SMB isn't available in this Beacon (the smbprotocol package is missing).")
        c, self.s = self.c, smbclient
        self.kw = {"username": f"{c['domain']}\\{c['user']}" if c["domain"] else c["user"], "password": c["password"], "connection_timeout": 30}
        if c["port"]:
            self.kw["port"] = c["port"]
        self.root = f"\\\\{c['host']}\\{c['share']}"
        self.base = self.root + ("\\" + c["folder"].replace("/", "\\") if c["folder"] else "")
        self.s.listdir(self.root, **self.kw)  # the share exists and the sign-in works

    def close(self):
        if self.s:
            try:
                self.s.reset_connection_cache()
            except Exception:
                pass

    @guarded
    def ls(self):
        try:
            return [(e.name, e.stat().st_size) for e in self.s.scandir(self.base, **self.kw) if e.is_file()]
        except OSError as e:
            if e.errno == errno.ENOENT:
                return []
            raise

    @guarded
    def read(self, name, limit):
        with self.s.open_file(f"{self.base}\\{name}", mode="rb", **self.kw) as f:
            b = f.read(limit + 1)
        if len(b) > limit:
            raise NetError("That file is too big to be a Beacon backup.")
        return b

    @guarded
    def write(self, name, data):
        if self.c["folder"]:
            self.s.makedirs(self.base, exist_ok=True, **self.kw)
        with self.s.open_file(f"{self.base}\\{name}.part", mode="wb", **self.kw) as f:
            f.write(data)
        self.s.replace(f"{self.base}\\{name}.part", f"{self.base}\\{name}", **self.kw)

    @guarded
    def rm(self, name):
        self.s.remove(f"{self.base}\\{name}", **self.kw)


def net_store(c):
    return (SmbStore if c["protocol"] == "smb" else FtpStore)(c)


def net_entries(files):  # [(name, size)] from the share -> the Beacon backups among them, newest first
    out = []
    for n, size in files:
        m = NETNAME.fullmatch(n)
        try:
            if m:
                out.append({"name": n, "slug": m[1], "kind": m[2], "ts": stamp_time(m[3] + m[4]), "size": size})
        except ValueError:
            pass
    return sorted(out, key=lambda x: x["ts"], reverse=True)


def net_send(kind, now):  # uploads a backup; an automatic one then removes what the retention no longer keeps -> (name, size, a warning)
    c = ab_saved()["network"]
    data, name, warn = make_backup(), f"{bk_slug()}-{kind}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}.zip", ""
    with net_store(c) as s:
        s.write(name, data)
        if kind == "auto":
            try:
                mine = [(e["name"], e["ts"]) for e in net_entries(s.ls()) if e["kind"] == "auto" and e["slug"] == bk_slug()]
                for n in ab_expired(mine, c["keep"], now):
                    s.rm(n)
            except NetError as e:
                warn = "The backup was sent, but old backups couldn't be removed: " + str(e)
    return name, len(data), warn


def ab_do(t, kind, now):  # one backup now, recorded -> {name, size, warn}; raises with a message for the person
    if not AB_RUN[t].acquire(blocking=False):
        raise BackupError("A backup is already running.")
    auto = kind == "auto"
    try:
        try:
            if t == "local":
                (name, size), warn = snap_new(kind, now), ""
                if auto:
                    snap_prune(ab_saved()["local"]["keep"], now)
            else:
                name, size, warn = net_send(kind, now)
        except (OSError, BackupError) as e:
            ab_record(t, last_error=str(e)[:300], **({"last_try": now} if auto else {}))
            raise
        ab_record(t, last_ok=now, last_name=name, last_size=size, last_error="", last_warn=warn, **({"last_run": now, "last_try": now} if auto else {}))
        return {"name": name, "size": size, "warn": warn}
    finally:
        AB_RUN[t].release()


def ab_tick(now):  # one look at both schedules
    for t, c in ab_saved().items():
        if not ab_ready(t, c):
            continue
        if c["last_run"] is None:  # starts the clock: the first automatic backup is the next scheduled time, not right away
            ab_record(t, last_run=now)
        elif ab_due(c, now):
            try:
                ab_do(t, "auto", now)
            except (OSError, BackupError) as e:
                print(f"automatic {t} backup failed: {e}", flush=True)


def abloop():
    while True:
        time.sleep(30)
        try:
            ab_tick(time.time())
        except Exception as e:
            print("automatic backup error:", e, flush=True)


def ab_int(v, lo, hi):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi else None


def ab_sched_from(d, cur):  # a target's schedule and retention with the page's fields applied -> (target, error)
    n = dict(cur)
    if "enabled" in d:
        n["enabled"] = d["enabled"] is True
    if "freq" in d:
        if d["freq"] not in AB_FREQ:
            return None, "Choose how often to back up."
        n["freq"] = d["freq"]
    if "weekday" in d:
        w = ab_int(d["weekday"], 0, 6)
        if w is None:
            return None, "Choose a day of the week."
        n["weekday"] = w
    if "day" in d:
        w = ab_int(d["day"], 1, 28)
        if w is None:
            return None, "Choose a day of the month from 1 to 28."
        n["day"] = w
    if "at" in d:
        if not AB_TIME.fullmatch(str(d["at"])):
            return None, "Enter the time as HH:MM."
        n["at"] = d["at"]
    k = d.get("keep")
    if isinstance(k, dict):
        mode, unit = k.get("mode", n["keep"]["mode"]), k.get("unit", n["keep"]["unit"])
        if mode not in ("forever", "age", "count") or unit not in AB_UNITS:
            return None, "Choose how long to keep backups."
        hi = 1000 if mode == "count" else AB_MAXN[unit]
        v = ab_int(k.get("n", n["keep"]["n"]), 1, hi)
        if v is None:
            return None, f"Keep the latest 1 to {hi} backups." if mode == "count" else f"Keep backups for 1 to {hi} {unit}."
        n["keep"] = {"mode": mode, "n": v, "unit": unit}
    return n, ""


def ab_net_from(d, cur):  # the network target with the page's fields applied -> (target, error)
    n, err = ab_sched_from(d, cur)
    if err:
        return None, err
    if "protocol" in d:
        if d["protocol"] not in NETPORT:
            return None, "Choose SMB, FTP or FTPS."
        n["protocol"] = d["protocol"]
    if "host" in d:
        h = str(d["host"] or "").strip()
        if h and not HOST.match(h):
            return None, "Enter the server as a name or an IP address."
        n["host"] = h
    if "port" in d:
        p = ab_int(d["port"] or 0, 0, 65535)
        if p is None:
            return None, "The port must be 1 to 65535, or blank for the usual one."
        n["port"] = p
    if "share" in d:
        s = str(d["share"] or "").strip()
        if s and not re.fullmatch(r"[\w$ .-]{1,80}", s):
            return None, "The share name can't contain slashes or other special characters."
        n["share"] = s
    if "folder" in d:
        f = ab_folder(d["folder"])
        if f is None:
            return None, "The folder can use letters, numbers, spaces, dots, dashes and / (up to 5 levels)."
        n["folder"] = f
    if "user" in d:
        n["user"] = str(d["user"] or "").strip()[:128]
    if str(d.get("password") or ""):  # blank keeps the saved one
        n["password"] = str(d["password"])[:200]
    if "domain" in d:
        n["domain"] = str(d["domain"] or "").strip()[:64]
    if "verify" in d:
        n["verify"] = d["verify"] is True
    return n, ""


def ab_fmt(ts):
    return time.strftime("%a %b %d, %H:%M %Z", time.localtime(ts)) if ts else ""


def ab_out(cfg, now):  # what the page is told: no passwords
    out = {}
    for t, c in cfg.items():
        o = {k: v for k, v in c.items() if k != "password"}
        o["next"] = ab_next(t, c, now)
        o["next_text"], o["last_text"] = ab_fmt(o["next"]), ab_fmt(c["last_ok"])  # in the server's time, which is what the schedule is in
        if t == "network":
            o["has_password"] = bool(c["password"])
        out[t] = o
    snaps = snap_files()
    smb = True
    try:
        import smbclient  # noqa: F401
    except ImportError:
        smb = False
    return {**out, "now": now, "server_time": time.strftime("%H:%M %Z"), "snapshots": len(snaps), "snapshot_bytes": sum(x[3] for x in snaps), "smb": smb}


@app.get("/api/autobackup")
def get_autobackup():
    return jsonify(ab_out(ab_saved(), time.time()))


@app.put("/api/autobackup")
@locked
def put_autobackup():  # replaces the schedules and the share's details; a blank password keeps the saved one
    j, cur = jbody(), ab_saved()
    new = {}
    for t in ("local", "network"):
        d = j.get(t) if isinstance(j.get(t), dict) else {}
        n, err = (ab_net_from if t == "network" else ab_sched_from)(d, cur[t])
        if err:
            return bad(err)
        if t == "network" and n["enabled"] and net_need(n):
            return bad(net_need(n))
        if any(n[k] != cur[t][k] for k in ("enabled", "freq", "weekday", "day", "at")):
            n["last_run"] = None  # a changed schedule starts its clock again
        new[t] = n
    write_private(AB_FILE, new)
    return jsonify(ab_out(ab_saved(), time.time()))


@app.post("/api/autobackup/test")
def post_autobackup_test():  # tries the share with the page's fields (unsaved): signs in, makes the folder, writes and removes a small file
    c, err = ab_net_from(jbody(), ab_saved()["network"])
    if not err:
        err = net_need(c)
    if err:
        return bad(err)
    try:
        with net_store(c) as s:
            s.write("beacon-test.tmp", b"Beacon can write here.")
            s.rm("beacon-test.tmp")
            found = len(net_entries(s.ls()))
    except NetError as e:
        return bad(str(e), 502)
    return jsonify(ok=True, found=found)


def backup_bytes(source, name):  # a backup's bytes from this server ("local") or from the share ("net")
    if source == "local":
        p = os.path.join(BACKUPS, name)
        if not SNAP.fullmatch(name) or not os.path.isfile(p):
            raise BackupError("That backup isn't there any more.")
        with open(p, "rb") as f:
            return f.read(BACKUP_MAX + 1)
    if source == "net":
        c = ab_saved()["network"]
        if not NETNAME.fullmatch(name) or net_need(c):
            raise BackupError("That isn't a backup on the share.")
        with net_store(c) as s:
            return s.read(name, BACKUP_MAX)
    raise BackupError("Choose where the backup is.")


@app.get("/api/backups")
def get_backups():  # the snapshots on this server
    out = []
    for name, kind, ts, size in snap_files():
        out.append({"name": name, "kind": kind, "ts": ts, "size": size, "info": snap_info(os.path.join(BACKUPS, name))})
    return jsonify(items=out, size=sum(x["size"] for x in out))


@app.get("/api/backups/net")
def get_backups_net():  # the copies on the share
    c = ab_saved()["network"]
    if net_need(c):
        return bad("Set up the network share first (Settings > Backup).")
    try:
        with net_store(c) as s:
            items = net_entries(s.ls())
    except NetError as e:
        return bad(str(e), 502)
    return jsonify(items=items, size=sum(max(0, x["size"]) for x in items), slug=bk_slug())


@app.get("/api/backups/file")
def get_backups_file():
    try:
        data = backup_bytes(request.args.get("source"), request.args.get("name", ""))
    except NetError as e:
        return bad(str(e), 502)
    except BackupError as e:
        return bad(str(e), 404)
    r = send_file(io.BytesIO(data), mimetype="application/zip", as_attachment=True, download_name=request.args["name"])
    r.headers["Cache-Control"] = "no-store"
    return r


@app.post("/api/backups/run")
def post_backups_run():  # "Back up now": a manual backup, which retention never removes
    t = jbody().get("target")
    if t not in ("local", "network"):
        return bad("Choose where to back up to.")
    if t == "network" and net_need(ab_saved()["network"]):
        return bad("Set up the network share first (Settings > Backup).")
    try:
        r = ab_do(t, "manual", time.time())
    except NetError as e:
        return bad(str(e), 502)
    except (OSError, BackupError) as e:
        return bad(str(e), 500)
    return jsonify(ok=True, **r)


@app.post("/api/backups/delete")
def post_backups_delete():
    j = jbody()
    name = str(j.get("name", ""))
    try:
        if j.get("source") == "local":
            if not SNAP.fullmatch(name) or not os.path.isfile(os.path.join(BACKUPS, name)):
                return bad("That backup isn't there any more.", 404)
            os.remove(os.path.join(BACKUPS, name))
        elif j.get("source") == "net":
            c = ab_saved()["network"]
            if not NETNAME.fullmatch(name) or net_need(c):
                return bad("That isn't a backup on the share.")
            with net_store(c) as s:
                s.rm(name)
        else:
            return bad("Choose where the backup is.")
    except NetError as e:
        return bad(str(e), 502)
    except OSError as e:
        return bad(str(e), 500)
    return jsonify(ok=True)


@app.post("/api/backups/restore")
def post_backups_restore():  # admin: restores from a snapshot or a copy on the share ({source, name}); dry = only say what is in it
    j = jbody()
    try:
        data = backup_bytes(j.get("source"), str(j.get("name", "")))  # fetched before the settings are locked, since a share can be slow
    except NetError as e:
        return bad(str(e), 502)
    except BackupError as e:
        return bad(str(e), 404)
    with jlock:
        return restore_data(data, j.get("dry") is True)



@app.get("/vendor/<path:name>")
def vendor(name):  # Chart.js is bundled into the image when it's built, so the dashboard works with no internet
    if name != "chart.umd.min.js":
        return bad("Not found.", 404)
    r = send_from_directory(os.environ.get("VENDOR_DIR") or os.path.join(app.root_path, "vendor"), name, mimetype="application/javascript")
    r.headers["Cache-Control"] = "public, max-age=86400"
    return r


def folder_size(path):
    return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs if os.path.exists(os.path.join(r, f)))


@app.get("/api/storage")
def storage():  # admin: how much room the history and the icon cache take
    db = sum(os.path.getsize(DB + x) for x in ("", "-wal", "-shm", "-journal") if os.path.exists(DB + x))
    n_s, first_s, n_p, first_p = sql("SELECT (SELECT COUNT(*) FROM samples), (SELECT MIN(ts) FROM samples), (SELECT COUNT(*) FROM pings), (SELECT MIN(ts) FROM pings)")[0]
    reusable = sql("PRAGMA freelist_count")[0][0] * sql("PRAGMA page_size")[0][0]
    files = [os.path.join(ICON_DIR, f) for f in os.listdir(ICON_DIR)] if os.path.isdir(ICON_DIR) else []
    firsts, disk = [t for t in (first_s, first_p) if t], shutil.disk_usage(DATA)
    return jsonify(db={"bytes": db, "reusable": reusable, "samples": n_s, "pings": n_p, "since": min(firsts) if firsts else None},
                   icons={"bytes": sum(os.path.getsize(f) for f in files), "count": len([f for f in files if f.rsplit(".", 1)[-1] in MIME])},
                   data={"bytes": folder_size(DATA)}, disk={"free": disk.free, "total": disk.total}, retention_days=retention())


def known_keys():  # [(hostname, key type, base64 key)] as stored in known_hosts
    if not os.path.exists(KNOWN_HOSTS):
        return []
    with open(KNOWN_HOSTS) as f:
        return [tuple(p[:3]) for p in (line.split() for line in f if not line.startswith("#")) if len(p) >= 3]


def fingerprint(b64):  # the usual SHA256:... form shown by ssh
    try:
        return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(b64)).digest()).decode().rstrip("=")
    except ValueError:
        return ""


@app.get("/api/hostkeys")
def list_hostkeys():  # admin: the SSH keys Beacon has pinned, matched to your devices by address
    names = {}
    for d in devices():
        names.setdefault(d["host"], d["name"])
    with hklock:
        rows = known_keys()
    out = [{"host": h, "name": names.get(h[1:].split("]")[0] if h.startswith("[") else h, ""), "type": t, "fingerprint": fingerprint(k)} for h, t, k in rows]
    return jsonify(keys=sorted(out, key=lambda x: (not x["name"], (x["name"] or x["host"]).lower())))  # your devices first, then keys for addresses no longer in the list


@app.post("/api/hostkeys/forget")
@locked
def forget_hostkeys():  # admin: those devices are trusted again the next time they are polled
    j = jbody()
    everyone, hosts = j.get("all") is True, j.get("hosts")
    if not everyone and not (isinstance(hosts, list) and hosts and all(isinstance(h, str) for h in hosts)):
        return bad("Choose at least one device.")
    with hklock:
        if not os.path.exists(KNOWN_HOSTS):
            return jsonify(ok=True, removed=0)
        with open(KNOWN_HOSTS) as f:
            lines = f.read().splitlines()
        keep, removed = [], 0
        for line in lines:
            p = line.split()
            if len(p) >= 3 and not line.startswith("#") and (everyone or p[0] in hosts):
                removed += 1
            else:
                keep.append(line)
        if any(len(l.split()) >= 3 and not l.startswith("#") for l in keep):
            tmp = KNOWN_HOSTS + ".tmp"
            with open(tmp, "w") as f:
                f.write("\n".join(keep) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, KNOWN_HOSTS)
        else:
            os.remove(KNOWN_HOSTS)
    return jsonify(ok=True, removed=removed)


@app.get("/api/security")
def security():  # admin: the values the Security page shows
    return jsonify(max_attempts=conf()["max_attempts"])


@app.post("/api/storage/purge")
@locked
def purge():
    what = (jbody()).get("what")
    if what == "icons":  # icons are fetched again when needed
        return jsonify(ok=True, removed=clear_icons())
    if what == "history":  # graphs start again from now; devices, servers and settings stay
        n = sql("SELECT (SELECT COUNT(*) FROM samples) + (SELECT COUNT(*) FROM pings)")[0][0]
        sql("DELETE FROM samples")
        sql("DELETE FROM pings")
        prev.clear()
        sql("VACUUM")
        return jsonify(ok=True, removed=n)
    if what == "compact":  # hand freed space back to the disk
        sql("VACUUM")
        return jsonify(ok=True)
    return bad("Unknown action.")


@app.post("/api/activity")
def activity():  # the page reports that someone is really using it
    return jsonify(ok=True)


for _f in ("heimdall.json", "heimdall.json.bak"):  # left over from versions that also used Heimdall's app list
    if os.path.exists(os.path.join(DATA, _f)):
        os.remove(os.path.join(DATA, _f))
migrate()
threading.Thread(target=loop, daemon=True).start()
threading.Thread(target=icon_worker, daemon=True).start()
migrate_views()
for _a in (read_json(os.path.join(DATA, "dash.json"), {}).get("apps", {}) if isinstance(read_json(os.path.join(DATA, "dash.json"), {}), dict) else {}).values():
    if isinstance(_a, dict) and not _a.get("icon"):
        queue_icon(_a.get("name", ""))
threading.Thread(target=sloop, daemon=True).start()
threading.Thread(target=dloop, daemon=True).start()
threading.Thread(target=abloop, daemon=True).start()
threading.Thread(target=notify_worker, daemon=True).start()
