"""A small OpenID Connect identity provider for the single sign-on tests. It serves discovery, signing keys, a token endpoint, userinfo and Microsoft Graph's group lookup, signs real tokens, and plays Keycloak,
Authentik, Okta and Microsoft by issuer path. Tests either drive the flow themselves with authorize(), or (in a browser) let /authorize sign in as idp.person."""
import base64, hashlib, hmac, json, secrets, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
def make_key(kid):
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048); n = k.public_key().public_numbers()
    return {"pem": k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), "pub": k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo),
            "jwk": {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid, "n": b64u(n.n.to_bytes((n.n.bit_length() + 7) // 8, "big")), "e": b64u(n.e.to_bytes(3, "big"))}}
GUID = "11111111-2222-3333-4444-555555555555"

class IdP:  # a small OpenID Connect provider
    def __init__(s):
        s.keys, s.secret, s.methods, s.codes, s.userinfo, s.graph, s.graph_fail, s.token_fail, s.log = {"k1": make_key("k1")}, "s3cret", None, {}, {}, [], False, None, []
        s.evil = make_key("k1")  # same name, different key
        s.pic, s.photo, s.canary = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40, None, ""  # a picture to serve; Microsoft Graph's photo (None: has none, "fail": errors); an address that must never be fetched
        s.person = {}  # what /authorize signs in as: {"iss": ..., "claims": {...}, "sub": ..., plus any option of issue()}
        s.srv = ThreadingHTTPServer(("127.0.0.1", 0), s.handler()); s.base = f"http://127.0.0.1:{s.srv.server_port}"
        threading.Thread(target=s.srv.serve_forever, daemon=True).start()
    def handler(s):
        idp = s
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def reply(self, code, obj):
                b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            def raw(self, code, body, ctype):
                self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def do_GET(self):
                p = urllib.parse.urlsplit(self.path).path; idp.log.append(p); tail = "/.well-known/openid-configuration"
                if p == "/pic.png": return self.raw(200, idp.pic, "image/png")
                if p == "/pic-500.png": return self.raw(500, b"nope", "text/plain")
                if p == "/pic-big.png": return self.raw(200, idp.pic + b"\x00" * 500_000, "image/png")
                if p == "/not-an-image": return self.raw(200, b"hello there", "image/png")
                if p == "/pic-redirect.png": self.send_response(302); self.send_header("Location", idp.canary); self.end_headers(); return
                if p == "/graph/me/photo/$value":
                    if not self.headers.get("Authorization", "").startswith("Bearer at-"): return self.reply(401, {"error": {"code": "InvalidAuthenticationToken"}})
                    if idp.photo == "fail": return self.reply(500, {"error": {"code": "generalException"}})
                    return self.raw(200, idp.photo, "image/jpeg") if idp.photo else self.reply(404, {"error": {"code": "ImageNotFound", "message": "The photo wasn't found."}})
                if p.endswith(tail):
                    pre = p[:-len(tail)]
                    if pre == "/missing": return self.reply(404, {})
                    if pre.startswith("/ms/BAD"): return self.reply(400, {"error": "invalid_tenant", "error_description": "AADSTS90002: Tenant 'BAD.onmicrosoft.com' not found.\r\nTrace ID: abc\r\nCorrelation ID: def"})
                    iss = f"{idp.base}/ms/{GUID}/v2.0" if pre.startswith("/ms/") else idp.base + "/somewhere-else" if pre.startswith("/wrong") else idp.base + pre + "/" if pre.startswith("/application/o/") else idp.base + pre
                    doc = {"issuer": iss, "authorization_endpoint": idp.base + "/authorize", "token_endpoint": idp.base + "/token", "jwks_uri": idp.base + "/keys", "userinfo_endpoint": idp.base + "/userinfo"}
                    if idp.methods: doc["token_endpoint_auth_methods_supported"] = idp.methods
                    return self.reply(200, doc)
                if p == "/keys": return self.reply(200, {"keys": [k["jwk"] for k in idp.keys.values()]})
                if p == "/authorize":
                    self.send_response(302); self.send_header("Location", idp.redirect_for(self.path)); self.end_headers(); return
                if p == "/userinfo":
                    info = idp.userinfo.get(self.headers.get("Authorization", "").replace("Bearer ", ""))
                    return self.reply(200 if info else 401, info or {"error": "invalid_token"})
                self.reply(404, {})
            def do_POST(self):
                p = urllib.parse.urlsplit(self.path).path; raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode(); idp.log.append(p)
                if p == "/token": return idp.token(self, {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()})
                if p == "/graph/me/getMemberObjects":
                    if idp.graph_fail: return self.reply(403, {"error": {"code": "Authorization_RequestDenied", "message": "Insufficient privileges to complete the operation."}})
                    return self.reply(200 if self.headers.get("Authorization", "").startswith("Bearer at-") else 401, {"value": idp.graph})
                self.reply(404, {})
        return H
    def token(s, h, f):
        if s.token_fail: return h.reply(400, s.token_fail)
        e = s.codes.pop(f.get("code"), None)
        basic = "Basic " + base64.b64encode(f"{f.get('client_id')}:{s.secret}".encode()).decode()
        okay = not s.secret or (h.headers.get("Authorization") == basic if s.methods == ["client_secret_basic"] else f.get("client_secret") == s.secret)
        if not okay: return h.reply(401, {"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided.\r\nTrace ID: x"})
        if not e or f.get("client_id") != e["client_id"] or f.get("redirect_uri") != e["redirect"] or b64u(hashlib.sha256(f.get("code_verifier", "").encode()).digest()) != e["challenge"]:
            return h.reply(400, {"error": "invalid_grant", "error_description": "The code, redirect address or PKCE verifier is wrong."})
        h.reply(200, {"id_token": s.mint(e), "access_token": "at-" + f["code"], "token_type": "Bearer"})
    def mint(s, e):
        pl, mode = e["payload"], e["mode"]
        if mode == "none": return jwt.encode(pl, None, algorithm="none", headers={"kid": e["kid"]})
        if mode == "hs": return jwt.encode(pl, s.secret, algorithm="HS256")  # what Authentik does when no signing key is chosen
        if mode == "hs_wrong": return jwt.encode(pl, "not-the-secret", algorithm="HS256")
        if mode == "hs_pub":  # the classic confusion attack: HS256, with the published public key as the secret
            head, body = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()), b64u(json.dumps(pl).encode())
            return f"{head}.{body}." + b64u(hmac.new(s.keys["k1"]["pub"], f"{head}.{body}".encode(), hashlib.sha256).digest())
        key = s.evil["pem"] if e["signer"] == "evil" else (s.keys.get(e["signer"] or e["kid"]) or next(iter(s.keys.values())))["pem"]
        t = jwt.encode(pl, key, algorithm="RS256", headers={"kid": e["kid"]})
        if mode == "tamper":
            head, body, sig = t.split("."); d = json.loads(base64.urlsafe_b64decode(body + "=="))
            d["sub"] = "someone-else"; return f"{head}.{b64u(json.dumps(d).encode())}.{sig}"
        return t
    def issue(s, loc, iss, claims=None, sub="u-1", mode="rs", kid="k1", signer=None, aud=None, nonce=None, exp=None):  # the person signs in at the provider -> (where to send them back, code, state)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query).items()}; now = int(time.time()); code = secrets.token_hex(8)
        s.codes[code] = {"payload": {"iss": iss, "aud": aud or q["client_id"], "sub": sub, "iat": now, "exp": exp or now + 300, "nonce": nonce or q["nonce"], **(claims or {})}, "challenge": q["code_challenge"], "redirect": q["redirect_uri"], "client_id": q["client_id"], "mode": mode, "kid": kid, "signer": signer}
        return q["redirect_uri"], code, q["state"]
    def authorize(s, loc, iss, **o):  # the path and query to call on Beacon to come back
        uri, code, state = s.issue(loc, iss, **o)
        return f"{urllib.parse.urlsplit(uri).path}?code={code}&state={urllib.parse.quote(state)}"
    def redirect_for(s, loc):  # for a browser: /authorize signs in as idp.person without asking
        uri, code, state = s.issue(loc, **s.person)
        return f"{uri}?code={code}&state={urllib.parse.quote(state)}"
