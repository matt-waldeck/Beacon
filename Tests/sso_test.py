"""Server tests for single sign-on (OpenID Connect): the settings, the whole sign-in against a fake identity provider that signs real tokens, Microsoft 365's particulars, and the ways a sign-in must be refused.
Run: python3 Tests/sso_test.py  (needs Flask, PyJWT and cryptography; no devices or network). The fake provider runs on localhost and also plays Keycloak, Authentik, Okta and Microsoft Graph."""
import base64, contextlib, hashlib, hmac, importlib.util, io, json, os, secrets, stat, sys, tempfile, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
HERE = Path(__file__).resolve().parent
DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, UI_USER="boss", UI_PASSWORD="secret123", TZ="UTC")
time.tzset()
for p in (HERE / "stub", HERE):  # the stand-in wins even when the real paramiko is installed
    if (p / "paramiko.py").exists(): sys.path.insert(0, str(p)); break
REAL = sys.stdout
sys.stdout = io.StringIO()  # the app logs failed sign-ins; keep this output to the results
spec = importlib.util.spec_from_file_location("app", HERE.parent / "app.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
bad = [0, 0]
def chk(label, got, want):
    bad[0] += 1
    if got != want: bad[1] += 1; print(f"  FAIL {label}: got {got!r}, wanted {want!r}", file=REAL)
from fake_idp import GUID, IdP, b64u, make_key
idp = IdP()
m.MS_HOST, m.MS_GRAPH = idp.base + "/ms", idp.base + "/graph"
KC_ISS, AK_ISS, OK_ISS, MS_ISS = idp.base + "/realms/home", idp.base + "/application/o/beacon/", idp.base + "/okta", f"{idp.base}/ms/{GUID}/v2.0"

def go(c, pid, iss, **o):  # one sign-in: start at Beacon, sign in at the provider, come back
    r = c.get(f"/api/sso/{pid}/login")
    return c.get(idp.authorize(r.headers["Location"], iss, **o)) if r.headers.get("Location", "").startswith(idp.base) else r
def err(r):  # the reason shown on the sign-in screen, if any
    v = [x for x in r.headers.getlist("Set-Cookie") if x.startswith("beacon_sso_err=")]
    return urllib.parse.unquote(v[0].split("=", 1)[1].split(";")[0]) if v else ""
anon = lambda: m.app.test_client()
me = lambda c: c.get("/api/me").get_json()["user"]
a = anon(); a.post("/api/login", json={"name": "boss", "password": "secret123"})
a.post("/api/users", json={"name": "v", "password": "password1", "role": "viewer"}); v = anon(); v.post("/api/login", json={"name": "v", "password": "password1"})
put = lambda **k: a.put("/api/sso", json=k)
get = lambda: a.get("/api/sso").get_json()
pids = lambda: {p["name"]: p["id"] for p in get()["providers"]}
users = lambda: {u["name"]: u for u in m.users()}
def row(name, **o): return {**{p["name"]: p for p in rows}.get(name, {}), **o}
KC = {"type": "keycloak", "name": "Keycloak", "enabled": True, "issuer": idp.base + "/realms/home", "client_id": "beacon-client", "client_secret": "s3cret", "claim": "realm_access.roles", "admins": "beacon-admin"}
AK = {"type": "authentik", "name": "Authentik", "enabled": True, "issuer": idp.base + "/application/o/beacon/", "client_id": "beacon-client", "client_secret": "s3cret", "claim": "groups", "admins": "Beacon Admins", "allow": "Beacon Admins, Beacon Users", "scopes": "extra_scope"}
OK = {"type": "okta", "name": "Okta", "enabled": True, "issuer": idp.base + "/okta", "client_id": "beacon-client", "client_secret": "s3cret", "domains": "@home.lan, example.org", "role": "user"}
MS = {"type": "microsoft", "name": "Microsoft 365", "enabled": True, "tenant": "contoso.onmicrosoft.com", "client_id": "beacon-client", "client_secret": "s3cret", "admins": "Beacon.Admin"}

print("== the settings ==", file=REAL)
chk("nothing is set up to begin with", (get()["providers"], get()["public_url"], anon().get("/api/sso/providers").get_json()), ([], "", {"providers": []}))
chk("a viewer can neither read, change nor test them", (v.get("/api/sso").status_code, v.put("/api/sso", json={}).status_code, v.post("/api/sso/test", json={"type": "oidc"}).status_code), (403, 403, 403))
chk("someone not signed in can't either", (anon().get("/api/sso").status_code, anon().put("/api/sso", json={}).status_code), (401, 401))
bad_rows = {"Microsoft needs a tenant": [{**MS, "tenant": ""}], "common is refused, since it lets in other organizations": [{**MS, "tenant": "common"}], "so are organizations and consumers": [{**MS, "tenant": "Organizations"}],
            "a tenant has to look like an ID or a domain": [{**MS, "tenant": "https://x/y"}], "the others need an issuer URL": [{**KC, "issuer": ""}], "which has to be http or https": [{**KC, "issuer": "ftp://x"}],
            "a client ID is needed": [{**KC, "client_id": ""}], "the claim is checked": [{**KC, "claim": "a b"}], "so are the scopes": [{**KC, "scopes": "a;b"}], "and the domains": [{**OK, "domains": "a b!"}],
            "every provider needs a name": [{**KC, "name": " "}], "and its own": [KC, {**AK, "name": "keycloak"}], "an unknown kind is refused": [{**KC, "type": "saml"}]}
for label, rows_ in bad_rows.items(): chk(label, put(providers=rows_).status_code, 400)
chk("there is a limit", put(providers=[{**KC, "name": f"K{i}"} for i in range(21)]).status_code, 400)
chk("the error names the provider", "Keycloak:" in put(providers=[{**KC, "client_id": ""}]).get_json()["error"], True)
chk("Beacon's address is checked", (put(public_url="beacon").status_code, put(public_url="https://x/y?z=1").status_code), (400, 400))
chk("nothing was saved by the failures", os.path.exists(os.path.join(DATA, "sso.json")), False)
r = put(providers=[KC, AK, OK, MS]); j = r.get_json(); ids = pids()
chk("saving works, and each provider gets an id", (r.status_code, [(p["name"], len(p["id"])) for p in j["providers"]]), (200, [("Keycloak", 8), ("Authentik", 8), ("Okta", 8), ("Microsoft 365", 8)]))
chk("the client secret never comes back", ("s3cret" in json.dumps(j), [p["secret"] for p in j["providers"]]), (False, [True] * 4))
chk("the file is private", stat.S_IMODE(os.stat(os.path.join(DATA, "sso.json")).st_mode), 0o600)
chk("the redirect address to register is shown, from the address in use until Beacon's own is set", (j["providers"][0]["redirect"], j["base"]), (f"http://localhost/api/sso/{ids['Keycloak']}/callback", "http://localhost"))
chk("and from Beacon's address once it is", (put(public_url="https://beacon.home.lan/").status_code, get()["public_url"], get()["providers"][0]["redirect"]), (200, "https://beacon.home.lan", f"https://beacon.home.lan/api/sso/{ids['Keycloak']}/callback"))
def keep(*names, **over):  # the saved providers as the page sends them back (it never has the secret), with changes
    return [{**{k: x for k, x in p.items() if k not in ("secret", "redirect")}, **over.get(p["name"], {})} for p in get()["providers"] if p["name"] in names]
chk("a blank secret keeps the saved one, for the same id", (put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", Keycloak={"client_secret": "", "name": "Keycloak"})).status_code, [p["client_secret"] for p in m.sso_saved()["providers"]]), (200, ["s3cret"] * 4))
chk("Microsoft's claim defaults to roles, the others' to groups, and the tenant is kept", ([p["claim"] for p in get()["providers"]], get()["providers"][3]["tenant"]), (["realm_access.roles", "groups", "groups", "roles"], "contoso.onmicrosoft.com"))
fresh = "abcdef01"; put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365") + [{**KC, "name": "Another", "id": fresh}])
chk("a new provider may bring its own id, so its redirect address is known before it is saved", (pids()["Another"], pids()["Keycloak"] == ids["Keycloak"]), (fresh, True))
chk("an id that already belongs to another provider isn't taken", (put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365") + [{**KC, "name": "Third", "id": ids["Keycloak"]}]).status_code, len({p["id"] for p in get()["providers"]})), (200, 5))
put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", Okta={"enabled": False}))
chk("only the ones that are on are offered on the sign-in screen, and nothing else is", (anon().get("/api/sso/providers").get_json(), "client" in json.dumps(anon().get("/api/sso/providers").get_json())), ({"providers": [{"id": ids["Keycloak"], "name": "Keycloak", "type": "keycloak"}, {"id": ids["Authentik"], "name": "Authentik", "type": "authentik"}, {"id": ids["Microsoft 365"], "name": "Microsoft 365", "type": "microsoft"}]}, False))
put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", Okta={"enabled": True}))

print("== the test button ==", file=REAL)
T = lambda **k: a.post("/api/sso/test", json=k).get_json()
r = T(**{**KC, "id": ids["Keycloak"], "client_secret": ""})
chk("a working provider is recognised", (r["ok"], r["issuer"], r["host"], r["keys"]), (True, KC_ISS, idp.base.split("//")[1], 1))
chk("so is Authentik, whose issuer ends in a slash", T(**AK)["issuer"], AK_ISS)
chk("Microsoft is found from the tenant name, and named by its ID", (T(**MS)["ok"], T(**MS)["issuer"]), (True, MS_ISS))
r = T(**{**MS, "tenant": "BAD.onmicrosoft.com"}); chk("a wrong tenant says so, in Microsoft's own words, without the trace lines", (r["ok"], "Tenant 'BAD.onmicrosoft.com' not found" in r["error"], "Trace" in r["error"]), (False, True, False))
r = T(**{**KC, "issuer": idp.base + "/wrong"}); chk("a provider that names another issuer is refused", (r["ok"], "isn't the address entered" in r["error"]), (False, True))
r = T(**{**KC, "issuer": idp.base + "/missing"}); chk("a missing configuration points at the issuer URL", (r["ok"], "Check the issuer URL" in r["error"]), (False, True))
r = T(**{**KC, "issuer": "http://127.0.0.1:1/x"}); chk("an unreachable provider is explained", (r["ok"], r["error"].startswith("Couldn't read the provider's configuration: Couldn't connect")), (False, True))
chk("a test with the page's values checked first", (T(type="microsoft", tenant="common")["ok"], T(type="oidc")["ok"], a.post("/api/sso/test", json={"type": "saml"}).status_code), (False, False, 400))

print("== signing in ==", file=REAL)
put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", Keycloak={"enabled": True}))
c = anon(); r = c.get(f"/api/sso/{ids['Keycloak']}/login"); loc = urllib.parse.urlsplit(r.headers["Location"]); q = {k: v[0] for k, v in urllib.parse.parse_qs(loc.query).items()}
chk("starting goes to the provider's sign-in page with a state, a nonce and PKCE", (r.status_code, r.headers["Location"].startswith(idp.base + "/authorize?"), q["response_type"], q["client_id"], q["scope"], q["code_challenge_method"], len(q["state"]) > 20, len(q["nonce"]) > 20, "response_mode" in q), (302, True, "code", "beacon-client", "openid profile email", "S256", True, True, False))
chk("with the redirect address that was shown", q["redirect_uri"], f"https://beacon.home.lan/api/sso/{ids['Keycloak']}/callback")
ck = [x for x in r.headers.getlist("Set-Cookie") if x.startswith("beacon_session=")][0]
with c.session_transaction() as sess: pending = dict(sess.get("sso") or {})
chk("the sign-in in progress is kept in this browser's own signed session cookie, not in memory on the server", (pending.get("s") == q["state"], pending.get("p") == ids["Keycloak"], "HttpOnly" in ck, "SameSite=Lax" in ck, hasattr(m, "SSO_PENDING")), (True, True, True, True, False))
chk("extra scopes are asked for", urllib.parse.parse_qs(urllib.parse.urlsplit(anon().get(f"/api/sso/{ids['Authentik']}/login").headers["Location"]).query)["scope"][0], "openid profile email extra_scope")
r = c.get(idp.authorize(r.headers["Location"], KC_ISS, claims={"email": "alice@home.lan", "name": "Alice Adams", "realm_access": {"roles": ["beacon-admin", "other"]}}, sub="kc-alice"))
chk("coming back signs the person in, with the name and email the provider gave", (r.status_code, r.headers["Location"], err(r), me(c)), (302, "/", "", {"name": "Alice Adams", "role": "admin", "sso": "Keycloak", "display": "Alice Adams", "email": "alice@home.lan", "avatar": 0}))
u = users()["Alice Adams"]
chk("their account is their own: tied to the provider, with the email, and no password", (u["sso"], u["email"], u["hash"].startswith("!"), u["role"]), ({"p": ids["Keycloak"], "s": "kc-alice", "n": "Keycloak"}, "alice@home.lan", True, "admin"))
chk("a nested claim such as realm_access.roles is understood", me(c)["role"], "admin")
chk("a password can't be used for it", (anon().post("/api/login", json={"name": "Alice Adams", "password": ""}).status_code, anon().post("/api/login", json={"name": "Alice Adams", "password": "!" + u["hash"][1:]}).status_code), (401, 401))
chk("the password can't be changed, nor the role set, by anyone", (c.post("/api/me/password", json={"current": "x", "new": "longenough1"}).status_code, a.put("/api/users/Alice Adams", json={"role": "viewer"}).status_code, a.put("/api/users/Alice Adams", json={"password": "longenough1"}).status_code), (403, 400, 400))
chk("the list of users says where they come from", [(x["name"], x["sso"]) for x in a.get("/api/users").get_json()["users"] if x["sso"]], [("Alice Adams", "Keycloak")])
c2 = anon(); go(c2, ids["Keycloak"], KC_ISS, claims={"email": "alice@home.lan", "name": "Alice Adams", "realm_access": {"roles": ["other"]}}, sub="kc-alice")
chk("signing in again finds the same account and brings its role up to date", (len([x for x in m.users() if x.get("sso")]), me(c2)["name"], me(c2)["role"]), (1, "Alice Adams", "viewer"))
chk("a local admin can't be deleted just because an SSO admin exists", (a.delete("/api/users/boss").status_code, users()["boss"]["role"]), (400, "admin"))
m.save_users([{**x, "role": "admin"} if x["name"] == "Alice Adams" else x for x in m.users()])
chk("nor can the last local admin be demoted", a.put("/api/users/boss", json={"role": "viewer"}).status_code, 400)
chk("an account is removed like any other", (a.delete("/api/users/Alice Adams").status_code, "Alice Adams" in users()), (200, False))
c = anon(); r = go(c, ids["Keycloak"], KC_ISS, claims={"email": "alice@home.lan", "name": "Alice Adams"}, sub="kc-alice")
chk("and signing in again makes a new one", (me(c)["name"], me(c)["role"]), ("Alice Adams", "viewer"))
chk("the same person at another provider, or a different name, is a separate account", (go(c2, ids["Authentik"], AK_ISS, claims={"name": "Alice Adams", "groups": ["Beacon Users"]}, sub="kc-alice").status_code, me(c2)["name"], sorted(x for x in users() if x.startswith("Alice"))), (302, "Alice Adams 2", ["Alice Adams", "Alice Adams 2"]))
m.save_users(m.users() + [{"name": "Dana", "hash": m.generate_password_hash("password1"), "role": "admin", "email": "dana@home.lan"}]); c3 = anon()
go(c3, ids["Keycloak"], KC_ISS, claims={"email": "dana@home.lan", "name": "Dana"}, sub="kc-dana")
chk("someone with a local account's name and email gets a separate account, not that one", (me(c3)["name"], me(c3)["role"], users()["Dana"]["role"], "sso" in users()["Dana"]), ("Dana 2", "viewer", "admin", False))
chk("the reserved names are avoided", (go(anon(), ids["Keycloak"], KC_ISS, claims={"name": "guest"}, sub="kc-g").status_code, sorted(x for x in users() if x.lower().startswith("guest"))), (302, ["guest 2"]))

print("== who may sign in, and as what ==", file=REAL)
c = anon(); r = go(c, ids["Authentik"], AK_ISS, claims={"name": "Outsider", "groups": ["Someone Else"]}, sub="ak-out")
chk("an allowed list keeps everyone else out, with a clear reason, and no account is made", (r.status_code, "isn't allowed to use Beacon" in err(r), me(c), "Outsider" in users()), (302, True, None, False))
c = anon(); go(c, ids["Authentik"], AK_ISS, claims={"name": "Bea", "groups": ["Beacon Users"]}, sub="ak-bea"); chk("a member of it gets the default role", me(c)["role"], "viewer")
c = anon(); go(c, ids["Authentik"], AK_ISS, claims={"name": "Boss B", "groups": ["beacon admins"]}, sub="ak-boss"); chk("an admin value makes an admin, whatever the case", me(c)["role"], "admin")
c = anon(); go(c, ids["Authentik"], AK_ISS, claims={"name": "Hs Person", "groups": ["Beacon Users"]}, sub="ak-hs", mode="hs"); chk("Authentik signing with the client secret (HS256, no signing key chosen) works", (me(c) or {}).get("name"), "Hs Person")
c = anon(); go(c, ids["Okta"], OK_ISS, claims={"email": "olive@home.lan", "name": "Olive"}, sub="ok-olive"); chk("with nothing to allow or deny, everyone who can sign in gets the default role, and the role can be user", (me(c)["role"], users()["Olive"]["email"]), ("user", "olive@home.lan"))
c = anon(); r = go(c, ids["Okta"], OK_ISS, claims={"email": "eve@elsewhere.com", "name": "Eve"}, sub="ok-eve")
chk("limiting to email domains keeps others out", (me(c), "limited to certain email domains" in err(r)), (None, True))
c = anon(); r = go(c, ids["Okta"], OK_ISS, claims={"email": "pat@example.org", "name": "Pat", "email_verified": False}, sub="ok-pat")
chk("and wants the address verified", (me(c), "hasn't verified" in err(r)), (None, True))
c = anon(); r = go(c, ids["Okta"], OK_ISS, claims={"name": "NoMail"}, sub="ok-nomail"); chk("no email at all fails the limit", (me(c), "limited to certain email domains" in err(r)), (None, True))
idp.userinfo["at-X"] = {}
c = anon(); r = c.get(f"/api/sso/{ids['Okta']}/login"); code_url = idp.authorize(r.headers["Location"], OK_ISS, sub="ok-ui"); idp.userinfo["at-" + code_url.split("code=")[1].split("&")[0]] = {"sub": "ok-ui", "email": "ui@home.lan", "name": "From Userinfo"}
c.get(code_url); chk("what the ID token lacks is fetched from the provider's userinfo", (me(c) or {}).get("name"), "From Userinfo")
c = anon(); r = c.get(f"/api/sso/{ids['Okta']}/login"); code_url = idp.authorize(r.headers["Location"], OK_ISS, sub="ok-ui2"); idp.userinfo["at-" + code_url.split("code=")[1].split("&")[0]] = {"sub": "somebody-else", "email": "ui@home.lan", "name": "Wrong Person"}
rr = c.get(code_url); chk("but only when it is about the same person", (me(c), "limited to certain email domains" in err(rr)), (None, True))
idp.methods = ["client_secret_basic"]; m.SSO_DOCS.clear(); c = anon(); go(c, ids["Okta"], OK_ISS, claims={"email": "basic@home.lan", "name": "Basic Auth"}, sub="ok-basic"); chk("a provider that wants the secret in a header gets it there", (me(c) or {}).get("name"), "Basic Auth"); idp.methods = None; m.SSO_DOCS.clear()

print("== Microsoft 365 ==", file=REAL)
chk("sign-in is v2.0, tenant by name, with the response mode Microsoft expects", (lambda q_: (q_["response_mode"], q_["scope"]))({k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(anon().get(f"/api/sso/{ids['Microsoft 365']}/login").headers["Location"]).query).items()}), ("query", "openid profile email User.Read"))
c = anon(); go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Maria Müller", "preferred_username": "maria@contoso.onmicrosoft.com", "oid": "oid-1", "tid": GUID, "roles": ["Beacon.Admin"]}, sub="ms-maria")
chk("an app role makes an admin, and the sign-in name stands in for the missing email claim", (me(c), users()["Maria Müller"]["email"]), ({"name": "Maria Müller", "role": "admin", "sso": "Microsoft 365", "display": "Maria Müller", "email": "maria@contoso.onmicrosoft.com", "avatar": 0}, "maria@contoso.onmicrosoft.com"))
c = anon(); go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Max", "preferred_username": "max@contoso.com", "email": "max@contoso.com"}, sub="ms-max"); chk("no role is just the default role", me(c)["role"], "viewer")
c = anon(); r = go(c, ids["Microsoft 365"], f"{idp.base}/ms/99999999-9999-9999-9999-999999999999/v2.0", claims={"name": "Other Tenant"}, sub="ms-o")
chk("a token from another tenant is refused", (me(c), "different issuer" in err(r)), (None, True))
put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", **{"Microsoft 365": {"claim": "groups", "admins": "g-admin"}}))
chk("Microsoft always asks for User.Read, which is how the picture (and, for too many groups, the group list) comes from Microsoft Graph", urllib.parse.parse_qs(urllib.parse.urlsplit(anon().get(f"/api/sso/{ids['Microsoft 365']}/login").headers["Location"]).query)["scope"][0], "openid profile email User.Read")
c = anon(); go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Gina", "groups": ["g-admin", "g-2"]}, sub="ms-gina"); chk("groups in the token work", me(c)["role"], "admin")
idp.graph = ["g-admin"]; n = idp.log.count("/graph/me/getMemberObjects"); c = anon()
go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Gus", "_claim_names": {"groups": "src1"}, "_claim_sources": {"src1": {"endpoint": "https://graph.windows.net/..."}}}, sub="ms-gus")
chk("too many groups for the token (the overage Microsoft is known for) are fetched from Graph", (me(c)["role"], idp.log.count("/graph/me/getMemberObjects") - n), ("admin", 1))
idp.graph_fail = True; c = anon(); r = go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Gil", "_claim_names": {"groups": "src1"}}, sub="ms-gil")
chk("and if Graph refuses, the reason is given and an app role is suggested", (me(c), "too many groups" in err(r), "Insufficient privileges" in err(r), "app role" in err(r)), (None, True, True, True)); idp.graph_fail = False
c = anon(); r = go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Err"}, sub="x")
idp.token_fail = {"error": "invalid_grant", "error_description": "AADSTS70008: The provided authorization code has expired.\r\nTrace ID: 1\r\nCorrelation ID: 2"}
c = anon(); r = go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Late"}, sub="late")
chk("Microsoft's own explanation is shown, its first line only", (err(r), me(c)), ("AADSTS70008: The provided authorization code has expired.", None)); idp.token_fail = None
idp.secret = "rotated"; c = anon(); r = go(c, ids["Microsoft 365"], MS_ISS, claims={"name": "Sec"}, sub="sec")
chk("an expired or wrong client secret says so", ("Invalid client secret" in err(r), me(c)), (True, None)); idp.secret = "s3cret"

print("== what must be refused ==", file=REAL)
def refuse(label, why, pid="Keycloak", iss=KC_ISS, **o):
    c = anon(); r = go(c, ids[pid], iss, claims={"name": "Mallory", **o.pop("claims", {})}, sub="mal", **o)
    chk(label, (me(c), why in err(r), "Mallory" in users()), (None, True, False))
refuse("a token that has expired", "already expired", exp=int(time.time()) - 3600)
refuse("a token for another client ID", "different client ID", aud="someone-elses-client")
refuse("a token from another issuer", "different issuer", iss=idp.base + "/realms/other")
refuse("a token signed with someone else's key", "signature didn't check out", signer="evil")
refuse("a token with its contents changed", "signature didn't check out", mode="tamper")
refuse("a token that isn't signed at all (alg none)", "doesn't accept", mode="none")
refuse("a token signed with the published public key as an HMAC secret", "signature didn't check out", mode="hs_pub")
refuse("an HS256 token signed with a secret that isn't the client secret", "signature didn't check out", mode="hs_wrong")
refuse("a token with another sign-in's nonce", "didn't match the one that was started", nonce="not-mine")
refuse("a token signed with a key the provider doesn't publish", "signing key", kid="k9")
refuse("a token naming two audiences when another client is the authorized party", "didn't check out", claims={"aud": ["beacon-client", "other"], "azp": "other"})
c = anon(); r = c.get(f"/api/sso/{ids['Keycloak']}/login"); cb = idp.authorize(r.headers["Location"], KC_ISS, claims={"name": "Replay"}, sub="rp"); c.get(cb); c2 = anon(); c2.cookie_jar if hasattr(c2, "cookie_jar") else None
chk("a sign-in can only be completed once", (anon().get(cb).status_code, "expired" in err(c.get(cb))), (302, True))
c = anon(); r = c.get(f"/api/sso/{ids['Keycloak']}/login"); cb = idp.authorize(r.headers["Location"], KC_ISS, claims={"name": "Stolen"}, sub="st"); other = anon(); r = other.get(cb)
chk("one that was started in another browser (no cookie) is refused, so a link can't sign you in as someone else", (me(other), "different browser" in err(r), "Stolen" in users()), (None, True, False))
c = anon(); r = c.get(f"/api/sso/{ids['Keycloak']}/login"); cb = idp.authorize(r.headers["Location"], KC_ISS, claims={"name": "Forged"}, sub="fg"); r = c.get(cb.replace("state=", "state=x"))
chk("a state that isn't one of ours is refused", (me(c), "expired" in err(r)), (None, True))
chk("so is a callback with nothing", ("expired" in err(anon().get(f"/api/sso/{ids['Keycloak']}/callback")), "expired" in err(anon().get(f"/api/sso/{ids['Keycloak']}/callback?state=é&code=1"))), (True, True))
c = anon(); r = c.get(f"/api/sso/{ids['Keycloak']}/login"); st = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["Location"]).query)["state"][0]; r = c.get(f"/api/sso/{ids['Keycloak']}/callback?error=access_denied&error_description=The+user+said+no.%0D%0ATrace+ID%3A+1&state={st}")
chk("a refusal at the provider is shown as it gave it", (err(r), me(c)), ("The user said no.", None))
chk("a provider that is off or unknown is refused", ("isn't available" in err(anon().get("/api/sso/00000000/login")), "isn't available" in err(anon().get("/api/sso/zzzz/login"))), (True, False))
chk("a bad key id doesn't cause a flood of requests to the provider", (n := idp.log.count("/keys")) < 20, True)
chk("(an unknown key id: fetched again at most every 30 seconds)", (lambda a_: (anon().get(f"/api/sso/{ids['Keycloak']}/login").status_code, idp.log.count("/keys") - a_))(idp.log.count("/keys")), (302, 0))

print("== keys, the clock and the details ==", file=REAL)
idp.keys = {"k2": make_key("k2")}; c = anon(); r = go(c, ids["Keycloak"], KC_ISS, claims={"name": "Rotated"}, sub="rot", kid="k2")
chk("a provider's new signing key is picked up once the old list is stale, not before", (me(c), "signing key" in err(r)), (None, True))
uri = idp.base + "/keys"; m.SSO_KEYS[uri] = (time.time() - 100, m.SSO_KEYS[uri][1]); c = anon(); go(c, ids["Keycloak"], KC_ISS, claims={"name": "Rotated"}, sub="rot", kid="k2")
chk("(and then it is)", (me(c) or {}).get("name"), "Rotated")
idp.keys = {"k1": idp.keys["k2"]}; idp.keys["k1"]["jwk"] = {**idp.keys["k1"]["jwk"], "kid": "k1"}; m.SSO_KEYS.clear()
c = anon(); go(c, ids["Keycloak"], KC_ISS, claims={"name": "Clock"}, sub="clk", exp=int(time.time()) - 30); chk("a little clock drift is tolerated", (me(c) or {}).get("name"), "Clock")
c = anon(); r = go(c, ids["Keycloak"], KC_ISS, claims={"name": "Clock2"}, sub="clk2", exp=int(time.time()) - 300); chk("a lot isn't, and the message mentions the clock", (me(c), "clock" in err(r)), (None, True))
m.save_users([x for x in m.users() if x["name"] != "boss"] + [{**x, "name": "boss"} for x in m.users() if x["name"] == "boss"]); chk("ordinary sign-in still works alongside", (anon().post("/api/login", json={"name": "boss", "password": "secret123"}).status_code, anon().post("/api/login", json={"name": "boss", "password": "wrong"}).status_code), (200, 401))
chk("the provider list is cleared when settings change, so a changed issuer is read afresh", (put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365")).status_code, m.SSO_DOCS, ), (200, {}))
chk("a sign-in is not offered once a provider is turned off", (put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", Keycloak={"enabled": False})).status_code, "isn't available" in err(anon().get(f"/api/sso/{ids['Keycloak']}/login"))), (200, True))
chk("how the last sign-in went is kept for the page", (get()["last"][ids["Authentik"]]["ok"], isinstance(get()["last"][ids["Keycloak"]]["error"], str)), (True, True))

print("== floods and failures ==", file=REAL)
put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", Keycloak={"enabled": True})); c = anon(); r = c.get(f"/api/sso/{ids['Keycloak']}/login")
for _ in range(600): anon().get(f"/api/sso/{ids['Keycloak']}/login")
c.get(idp.authorize(r.headers["Location"], KC_ISS, claims={"name": "Patient"}, sub="kc-pt"))
chk("a real sign-in still works after a flood of others being started", (me(c) or {}).get("name"), "Patient")
put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365") + [{**KC, "name": "Down", "issuer": "http://127.0.0.1:1/x"}]); did = pids()["Down"]
calls = []; orig = m.sso_call; m.sso_call = lambda *a, **k: (calls.append(a[0]), orig(*a, **k))[1]
e1 = err(anon().get(f"/api/sso/{did}/login")); n1 = len(calls); e2 = err(anon().get(f"/api/sso/{did}/login")); e3 = err(anon().get(f"/api/sso/{did}/login"))
chk("a provider that can't be reached is tried once, then not again for a while, so clicking sign-in over and over can't tie the server up", (bool(e1), e2 == e1 == e3, n1, len(calls)), (True, True, 1, 1))
m.SSO_BAD.clear(); anon().get(f"/api/sso/{did}/login"); chk("(it is tried again after that)", len(calls), 2); m.sso_call = orig
c = anon(); go(c, ids["Keycloak"], KC_ISS, claims={"name": "Eve\u202eNom\x07 <b>x</b>\n\tY"}, sub="kc-ctl")
chk("control and direction-changing characters never reach an account name", (me(c) or {}).get("name"), "EveNom <b>x</b> Y")

print("== name, email and picture from the provider ==", file=REAL)
from http.server import BaseHTTPRequestHandler as _H, HTTPServer as _S
HITS = []
class Canary(_H):  # somewhere Beacon must never go
    def log_message(self, *a): pass
    def do_GET(self): HITS.append(self.path); self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
canary = _S(("127.0.0.1", 0), Canary); threading.Thread(target=canary.serve_forever, daemon=True).start(); idp.canary = f"http://127.0.0.1:{canary.server_port}/landed"
PNG = idp.pic; data_uri = lambda b, t="png": f"data:image/{t};base64," + base64.b64encode(b).decode()
put(providers=keep("Keycloak", "Authentik", "Okta", "Microsoft 365", Keycloak={"enabled": True}))
def signin(claims, sub="pia", pid="Keycloak", iss=KC_ISS, c=None):
    c = c or anon(); go(c, ids[pid], iss, claims=claims, sub=sub); return c
c = signin({"name": "Pia Provider", "email": "pia@home.lan", "picture": data_uri(PNG)}); u = me(c); name = u["name"]
chk("the display name, email and picture all come from the provider", (u["display"], u["email"], u["avatar"] > 0, c.get(f"/api/avatar/{name}").data == PNG, c.get(f"/api/avatar/{name}").headers["Content-Type"]), ("Pia Provider", "pia@home.lan", True, True, "image/png"))
r = c.put("/api/me/profile", json={"display": "Mine now"}); r2 = c.post("/api/me/avatar", data=PNG, content_type="image/png"); r3 = c.delete("/api/me/avatar")
chk("and can't be changed here, whoever asks, with a message that says why", ([r.status_code, r2.status_code, r3.status_code], "Keycloak" in r.get_json()["error"], me(c)["display"]), ([403, 403, 403], True, "Pia Provider"))
chk("(the same for the picture upload and removal)", ("can't be changed here" in r2.get_json()["error"] and "can't be changed here" in r3.get_json()["error"], c.get(f"/api/avatar/{name}").status_code), (True, 200))
chk("the users list shows the provider's name for an admin, as signing in through it", [(x["name"], x["display"], x["sso"]) for x in a.get("/api/users").get_json()["users"] if x["name"] == name], [(name, "Pia Provider", "Keycloak")])
c = signin({"name": "Pia P. Provider", "email": "pia.new@home.lan", "picture": data_uri(PNG)})
chk("it follows the provider at the next sign-in, while the account name stays", (me(c)["name"], me(c)["display"], me(c)["email"], me(c)["avatar"] > 0), (name, "Pia P. Provider", "pia.new@home.lan", True))
av = me(c)["avatar"]
c = signin({"name": "Pia P. Provider"})
chk("and when the provider has no email or picture any more, neither does the account", (me(c)["email"], me(c)["avatar"], c.get(f"/api/avatar/{name}").status_code, os.path.exists(os.path.join(DATA, "avatars")) and os.listdir(os.path.join(DATA, "avatars"))), ("", 0, 404, []))
c = signin({"name": "Pia P. Provider", "picture": idp.base + "/pic.png"})
chk("a picture at an address on the provider's own host is fetched", (me(c)["avatar"] > 0, c.get(f"/api/avatar/{name}").data == PNG), (True, True))
av = me(c)["avatar"]; time.sleep(.01)
c = signin({"name": "Pia P. Provider", "picture": idp.base + "/pic-500.png"})
chk("if fetching it fails, the picture is left as it was", (me(c)["avatar"], c.get(f"/api/avatar/{name}").data == PNG), (av, True))
c = signin({"name": "Pia P. Provider", "picture": idp.base + "/pic-big.png"}); chk("so is one that is too big", me(c)["avatar"], av)
c = signin({"name": "Pia P. Provider", "picture": idp.base + "/pic-redirect.png"})
chk("a redirect to somewhere else is never followed", (me(c)["avatar"], HITS), (av, []))
c = signin({"name": "Pia P. Provider", "picture": idp.canary.replace("/landed", "/direct.png")})
chk("an address on any other host over plain http isn't fetched, and the picture goes", (HITS, me(c)["avatar"]), ([], 0))
av = me(signin({"name": "Pia P. Provider", "picture": data_uri(PNG)}))["avatar"]
for label, url in (("https to localhost", "https://localhost:1/x.png"), ("the cloud metadata address", "http://169.254.169.254/latest/meta-data/"), ("an address with a password in it", "https://user:pw@example.com/x.png"), ("a file", "file:///etc/passwd"), ("a made-up scheme", "gopher://example.com/x")):
    c = signin({"name": "Pia P. Provider", "picture": url}); chk(f"{label} isn't fetched, and doesn't break the sign-in", (me(c)["name"], me(c)["avatar"], HITS), (name, 0, [])); signin({"name": "Pia P. Provider", "picture": data_uri(PNG)})
c = signin({"name": "Pia P. Provider", "picture": idp.base + "/not-an-image"}); chk("something that isn't an image is not kept", me(c)["avatar"], 0); signin({"name": "Pia P. Provider", "picture": data_uri(PNG)})
chk("SVG, which can carry scripts, is not accepted", (me(signin({"name": "Pia P. Provider", "picture": data_uri(b"<svg><script>1</script></svg>", "svg+xml")}))["avatar"], me(signin({"name": "Pia P. Provider", "picture": "data:image/png;base64,@@@"}))["avatar"]), (0, 0))
chk("a claim that isn't text is ignored", me(signin({"name": "Pia P. Provider", "picture": {"x": 1}, "email": ["a@b.cd"]}))["avatar"], 0)
c = signin({"name": "Odd\u202e Na\x07me <i>x</i>", "email": "odd@home.lan"}, sub="odd"); chk("names from the provider are cleaned like any other", me(c)["display"], "Odd Name <i>x</i>")
idp.photo = b"\xff\xd8\xff\xe0" + b"\x00" * 30; c = signin({"name": "Mia Microsoft", "preferred_username": "mia@contoso.com"}, sub="ms-mia", pid="Microsoft 365", iss=MS_ISS); mn = me(c)["name"]
chk("a Microsoft account's picture comes from Microsoft Graph, with the sign-in's access token", (me(c)["display"], me(c)["avatar"] > 0, c.get(f"/api/avatar/{mn}").headers["Content-Type"], c.get(f"/api/avatar/{mn}").data == idp.photo), ("Mia Microsoft", True, "image/jpeg", True))
av = me(c)["avatar"]; idp.photo = "fail"; c = signin({"name": "Mia Microsoft"}, sub="ms-mia", pid="Microsoft 365", iss=MS_ISS)
chk("if Graph errors, it is kept", me(c)["avatar"], av)
idp.photo = None; c = signin({"name": "Mia Microsoft"}, sub="ms-mia", pid="Microsoft 365", iss=MS_ISS)
chk("and if Microsoft has no photo for them, they have none here", (me(c)["avatar"], c.get(f"/api/avatar/{mn}").status_code), (0, 404))
chk("a profile edit by a Microsoft account is refused too", (c.put("/api/me/profile", json={"display": "x"}).status_code, "Microsoft 365" in c.put("/api/me/profile", json={"display": "x"}).get_json()["error"]), (403, True))
before = set(os.listdir(os.path.join(DATA, "avatars"))) if os.path.isdir(os.path.join(DATA, "avatars")) else set()
chk("deleting an SSO account deletes its picture too", (a.delete(f"/api/users/{name}").status_code, set(os.listdir(os.path.join(DATA, "avatars"))) < before or not before), (200, True))
sys.stdout = REAL
print(f"{bad[0] - bad[1]}/{bad[0]} passed"); sys.exit(1 if bad[1] else 0)
