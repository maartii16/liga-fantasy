#!/usr/bin/env python3
"""
Execució al núvol (GitHub Actions).

1. Desxifra l'estat guardat (state.enc): sessió de LaLiga, històrics, memòria cau,
   excepcions de les alertes i jornades de la Copa.
2. Aplica l'acció demanada des de l'app (refrescar, marcar/desmarcar una alerta, jornada de Copa).
3. Sincronitza les lligues amb fantasy_sync.py.
4. Xifra les dades amb el PIN del grup (site/data.enc) i el permís del botó de refrescar (site/pat.enc).
5. Torna a xifrar l'estat amb STATE_KEY.

Secrets necessaris: LALIGA_TOKENS, APP_PIN, STATE_KEY, DISPATCH_TOKEN.
"""
import base64, gzip, hashlib, io, json, os, shutil, sys, tarfile
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(ROOT, "_work")
SITE = os.path.join(ROOT, "site")
STATE = os.path.join(ROOT, "state.enc")
PBKDF2_ITER = 200_000


# ── xifrat ──
def state_key():
    return hashlib.sha256(os.environ["STATE_KEY"].encode()).digest()


def enc_state(raw):
    iv = os.urandom(12)
    return base64.b64encode(iv + AESGCM(state_key()).encrypt(iv, raw, None))


def dec_state(blob):
    b = base64.b64decode(blob)
    return AESGCM(state_key()).decrypt(b[:12], b[12:], None)


def pin_encrypt(raw, pin):
    """Format compatible amb WebCrypto: PBKDF2-SHA256 → AES-GCM-256. Dades en gzip."""
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITER).derive(pin.encode())
    ct = AESGCM(key).encrypt(iv, gzip.compress(raw, 9), None)
    return json.dumps({"v": 1, "iter": PBKDF2_ITER, "salt": base64.b64encode(salt).decode(),
                       "iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()})


# ── estat ──
def load_state():
    os.makedirs(WORK, exist_ok=True)
    if os.path.exists(STATE):
        raw = dec_state(open(STATE, "rb").read())
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as t:
            t.extractall(WORK, filter="data")
        print("Estat restaurat:", ", ".join(sorted(os.listdir(WORK))))
    # sessió de LaLiga: si el secret ha canviat (has tornat a fer login), mana el secret
    secret = os.environ.get("LALIGA_TOKENS", "").strip()
    if secret:
        h = hashlib.sha256(secret.encode()).hexdigest()
        seen = os.path.join(WORK, "secret_hash.txt")
        prev = open(seen).read().strip() if os.path.exists(seen) else None
        if not os.path.exists(os.path.join(WORK, "tokens.json")) or prev != h:
            json.loads(secret)   # valida que és JSON
            open(os.path.join(WORK, "tokens.json"), "w").write(secret)
            open(seen, "w").write(h)
            print("Sessió de LaLiga carregada del secret LALIGA_TOKENS")


def save_state():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for f in sorted(os.listdir(WORK)):
            if f.endswith(".json") or f.endswith(".txt"):
                t.add(os.path.join(WORK, f), arcname=f)
    open(STATE, "wb").write(enc_state(buf.getvalue()))


def jload(p, d):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return d


def jsave(p, o):
    json.dump(o, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


# ── accions des de l'app ──
def apply_action():
    act = (os.environ.get("IN_ACTION") or "refresh").strip()
    if act in ("exclude", "include"):
        p = os.path.join(WORK, "excepciones.json")
        exc = jload(p, {})
        aid = os.environ.get("IN_ID", "")
        if act == "exclude" and aid:
            exc[aid] = {"reason": (os.environ.get("IN_REASON") or "Marcada a mà")[:200], "at": "app"}
        else:
            exc.pop(aid, None)
        jsave(p, exc)
        print(f"Excepció {act}: {aid}")
    elif act == "copa":
        p = os.path.join(WORK, "copa.json")
        c = jload(p, {})
        wk = os.environ.get("IN_WEEK") or None
        c.setdefault(os.environ.get("IN_LEAGUE", ""), {}).setdefault("weeks", {})[os.environ.get("IN_ROUND", "")] = int(wk) if wk else None
        jsave(p, c)
        print("Copa:", os.environ.get("IN_ROUND"), wk)


def main():
    pin = os.environ["APP_PIN"].strip()
    load_state()
    apply_action()

    sys.path.insert(0, ROOT)
    import fantasy_sync as F
    F.HERE = WORK
    F.TOKENS_FILE = os.path.join(WORK, "tokens.json")
    F.CACHE_FILE = os.path.join(WORK, "cache.json")
    F.DATA_FILE = os.path.join(WORK, "data.json")
    F.EXC_FILE = os.path.join(WORK, "excepciones.json")
    F.COPA_FILE = os.path.join(WORK, "copa.json")
    F.APP_TEMPLATE = os.path.join(WORK, "_no_template.html")
    F.hist_file = lambda lid: os.path.join(WORK, f"historico_{lid}.json")

    ok = True
    try:
        F.sync_all()
    except F.AuthError as e:
        ok = False
        print("ERROR de sessió:", e)
    except Exception as e:
        ok = False
        print("ERROR:", type(e).__name__, e)
    finally:
        save_state()   # es guarda sempre (sessió renovada, històrics, excepcions)

    # web
    os.makedirs(SITE, exist_ok=True)
    data = F.jload(F.DATA_FILE, None)
    if data:
        data["sync_ok"] = ok
        open(os.path.join(SITE, "data.enc"), "w").write(pin_encrypt(json.dumps(data, ensure_ascii=False).encode(), pin))
    if os.environ.get("DISPATCH_TOKEN"):
        open(os.path.join(SITE, "pat.enc"), "w").write(pin_encrypt(os.environ["DISPATCH_TOKEN"].strip().encode(), pin))
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    html = open(os.path.join(ROOT, "laliga_app.html"), encoding="utf-8").read()
    html = html.replace("<head>", f'<head>\n<script>window.APP_MODE="pages";window.GH_REPO={json.dumps(repo)};</script>', 1)
    open(os.path.join(SITE, "index.html"), "w", encoding="utf-8").write(html)
    for f in os.listdir(os.path.join(ROOT, "web")):
        shutil.copy(os.path.join(ROOT, "web", f), SITE)
    open(os.path.join(SITE, ".nojekyll"), "w").write("")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
