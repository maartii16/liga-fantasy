#!/usr/bin/env python3
"""
LaLiga Fantasy · sincronización diaria de tus ligas
===================================================

Descarga de la API (no oficial) de LaLiga Fantasy, para TODAS tus ligas:
  - clasificación y managers
  - plantilla de cada manager con valor de mercado y cláusulas
  - mercado del día
  - toda la actividad (compras, ventas, traspasos, blindajes, ganancias por jornada)
  - capitanes de cada jornada (en las ligas con normas)

Calcula el saldo estimado de cada manager y las alertas de las normas de cada
liga (ver LEAGUE_RULES), acumula un histórico y genera data.json + laliga_app.html.

Uso
---
  python fantasy_sync.py login        primera vez
  python fantasy_sync.py              sincroniza todas las ligas
  python servidor.py                  abre la app con botón «Refrescar datos»

Solo librería estándar de Python 3.8+. No oficial: LaLiga puede cambiar la API.
"""
import argparse, base64, hashlib, json, os, re, secrets, sys, time, unicodedata, html as htmlmod
import urllib.parse, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
TOKENS_FILE = os.path.join(HERE, "tokens.json")
CACHE_FILE = os.path.join(HERE, "cache.json")
EXC_FILE = os.path.join(HERE, "excepciones.json")
DATA_FILE = os.path.join(HERE, "data.json")
APP_TEMPLATE = os.path.join(HERE, "laliga_app.html")
hist_file = lambda lid: os.path.join(HERE, f"historico_{lid}.json")

API = "https://fantasy-api.llt-services.com/api"
CMP = "/v1/competition/1"           # 1 = LaLiga EA Sports
B2C = "https://login.laliga.es/laligadspprob2c.onmicrosoft.com/oauth2/v2.0"
POLICY = "B2C_1A_5ULAIP_PARAMETRIZED_SIGNIN"
CLIENT_ID = "af88bcff-1157-40a0-b579-030728aacf0b"
REDIRECT = "authredirect://com.lfp.laligafantasy"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# ── Normas por liga (ID de liga → reglas) ─────────────────────────────────
LEAGUE_RULES = {
    "017950170": {   # Zakrificados
        "min_one_week": True,          # jugador fichado: no venderlo AL MERCADO sin pasar una jornada (salvo lesión); a otro manager sí se puede
        "trade_fine": 2.5,             # € por vender sin jornada entre medias
        "break_friday_hour": 21,       # en los parones el corte es el viernes a las 21:00
        "captain_max_value": 30_000_000,
        "captain_fine": 2.5,           # € por capitán de más de 30 M
        "captain_points_mult": 2,      # se restan todos sus puntos (puntúa doble)
        # Bote: lo que paga cada uno según su posición (posición → €)
        "payments": {
            "weekly": {11: 2.0, 10: 1.5, 9: 1.0, 8: 0.5},                         # clasificación de la jornada
            "milestones": {
                19: {11: 3.0, 10: 2.5, 9: 2.0, 8: 1.5, 7: 1.0, 6: 0.5},        # general tras la jornada 19
                38: {11: 6.0, 10: 5.0, 9: 4.0, 8: 3.0, 7: 2.0, 6: 1.0},        # general al final
            },
        },
    },
}

# ── Palmarés y Copa (por liga) ─────────────────────────────────────────
LEAGUE_EXTRA = {
    "017950170": {   # Zakrificados
        "palmares": [
            {"season": "25-26", "competition": "Liga", "manager": "jofrisky"},
            {"season": "25-26", "competition": "Copa del Rey", "manager": "pepew"},
        ],
        "copa": {
            "name": "Copa del Rey 26-27",
            # cuartos: los dos primeros cruces van por un lado del cuadro y los dos últimos por el otro
            "quarters": [["Marti Estevez", "petiiiiiitt"], ["Pokineta", "jofrisky"],
                         ["polmrtz", "Spauderman10"], ["pauperpi", "pepew"]],
            "weeks": {"cuartos": 14, "semis": 22, "final": 30},   # jornada que decide cada ronda
        },
    },
}
COPA_FILE = os.path.join(HERE, "copa.json")

# ── Ingresos que la API no registra (por liga) ──────────────────────────
INITIAL_CASH = 100_000_000         # al empezar todos tienen 100 M en el banco…
INITIAL_TEAM_VALUE = 130_000_000   # …y un equipo de 130 M
MIN_CLAUSE = 1_000_000             # al fichar, la cláusula es como mínimo 1 M (gratis)
LEAGUE_MONEY = {
    "017950170": {   # Zakrificados (premium): 2 vídeos al día × 200.000
        "video_daily": 400_000,
        "video_since": "2026-10-04",   # desde cuándo se ven los vídeos (aprox. mitad de temporada)
    },
}

# activityTypeId → tipo interno
#  1 = compra a otro manager (user1 compra, user2 vende) · 31 = compra al mercado
#  33 = venta al mercado · 4 = blindaje · 6 = ganancia por jornada · 32 = cláusula
#  12 = bonus 11 ideal (+1 M) · 2 = cesión (user1 cede a user2 y cobra) · 3 = fin de cesión
ACTIVITY_TYPES = {1: "traspaso", 31: "compra", 33: "venta", 4: "blindaje", 6: "jornada", 32: "clausula", 9: "alta",
                  12: "bonus11", 2: "cesion", 3: "fin_cesion", 7: "alineacion", 10: "liga"}
POSITIONS = {1: "POR", 2: "DEF", 3: "MED", 4: "DEL", 5: "ENT"}


def jload(path, default):
    if not os.path.exists(path):
        return default
    for enc in ("utf-8", "cp1252"):
        try:
            with open(path, encoding=enc) as f:
                return json.load(f)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return default


def jsave(path, obj, indent=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def log(*a):
    print(*a, flush=True)


# ───────────────────────── HTTP ─────────────────────────
def http(method, url, data=None, headers=None, form=False):
    headers = dict(headers or {})
    headers.setdefault("User-Agent", UA)
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(txt) if txt.strip() else None)
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(txt)
        except Exception:
            return e.code, txt[:300]
    except urllib.error.URLError as e:
        return 0, str(e)


def unwrap(x):
    for _ in range(3):
        if isinstance(x, dict):
            for k in ("data", "elements", "items", "results"):
                if k in x and len(x) <= 4:
                    x = x[k]
                    break
            else:
                return x
        else:
            return x
    return x


def g(d, *paths, default=None):
    for p in paths:
        cur, ok = d, True
        for k in p.split("."):
            if isinstance(cur, dict) and k in cur and cur[k] is not None:
                cur = cur[k]
            else:
                ok = False
                break
        if ok:
            return cur
    return default


def num(x, default=0):
    try:
        return float(x) if "." in str(x) else int(x)
    except (TypeError, ValueError):
        return default


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def madrid_offset(dt_utc):
    """CET/CEST sin depender de tzdata (Windows)."""
    y = dt_utc.year
    last_sun = lambda m: max(datetime(y, m, d, tzinfo=timezone.utc) for d in range(25, 32)
                             if datetime(y, m, d).weekday() == 6)
    start = last_sun(3).replace(hour=1)
    end = last_sun(10).replace(hour=1)
    return timedelta(hours=2 if start <= dt_utc < end else 1)


# ───────────────────────── login / tokens ─────────────────────────
def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def cmd_login():
    verifier = b64url(secrets.token_bytes(48))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_hex(12)
    url = f"{B2C}/authorize?" + urllib.parse.urlencode({
        "p": POLICY, "client_id": CLIENT_ID, "response_type": "code",
        "redirect_uri": REDIRECT, "scope": "openid offline_access",
        "code_challenge": challenge, "code_challenge_method": "S256",
        "state": state, "nonce": state,
    })
    print("\n1. Abre esta URL en Chrome (en el ordenador):\n")
    print("   " + url + "\n")
    print("2. ANTES de iniciar sesión abre la consola (Ctrl+Shift+J) y en el filtro escribe: authredirect")
    print("3. Inicia sesión con tu cuenta de LaLiga Fantasy.")
    print("4. Aparecerá un error rojo:  Failed to launch 'authredirect://...code=...'")
    print("   Clic derecho en el enlace → Copiar dirección del enlace, y pégalo aquí.\n")
    pasted = input("Pega aquí: ").strip()
    m = re.search(r"[?&]code=([^&'\"#\s]+)", pasted)
    if not m:
        sys.exit("No encuentro 'code=' en lo que has pegado. Vuelve a ejecutar 'login'.")
    code = urllib.parse.unquote(m.group(1))
    st, res = http("POST", f"{B2C}/token?p={POLICY}", {
        "grant_type": "authorization_code", "client_id": CLIENT_ID, "code": code,
        "redirect_uri": REDIRECT, "code_verifier": verifier, "scope": "openid offline_access",
    }, form=True)
    if st != 200 or not isinstance(res, dict):
        sys.exit(f"Error al canjear el código ({st}): {res}")
    save_tokens(res)
    print("\n✔ Login correcto. Ya puedes ejecutar:  python fantasy_sync.py")


def save_tokens(res):
    tok = {
        "access_token": res.get("access_token") or res.get("id_token"),
        "refresh_token": res.get("refresh_token"),
        "expires_at": time.time() + int(res.get("expires_in") or res.get("id_token_expires_in") or 3600) - 120,
    }
    jsave(TOKENS_FILE, tok, indent=2)
    return tok


class AuthError(Exception):
    pass


def get_token():
    env = os.environ.get("LALIGA_TOKEN")
    if env:
        return env.replace("Bearer ", "").strip()
    tok = jload(TOKENS_FILE, None)
    if not tok:
        raise AuthError("No hay sesión. Ejecuta primero:  python fantasy_sync.py login")
    if time.time() < tok.get("expires_at", 0):
        return tok["access_token"]
    if not tok.get("refresh_token"):
        raise AuthError("La sesión ha caducado. Ejecuta 'python fantasy_sync.py login' otra vez.")
    st, res = http("POST", f"{B2C}/token?p={POLICY}", {
        "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
        "client_id": CLIENT_ID, "scope": "openid offline_access",
    }, form=True)
    if st != 200 or not isinstance(res, dict):
        raise AuthError(f"No se pudo renovar la sesión ({st}). Ejecuta 'python fantasy_sync.py login' otra vez.")
    if not res.get("refresh_token"):
        res["refresh_token"] = tok["refresh_token"]
    return save_tokens(res)["access_token"]


class Api:
    def __init__(self, token):
        self.h = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def get(self, path, quiet=False):
        sep = "&" if "?" in path else "?"
        for attempt in range(3):
            st, res = http("GET", f"{API}{path}{sep}x-lang=es", headers=self.h)
            if st == 401:
                raise AuthError("401: la sesión no es válida. Ejecuta 'python fantasy_sync.py login' otra vez.")
            if st in (429, 0, 502, 503):
                time.sleep(2 + attempt * 2)
                continue
            break
        time.sleep(0.15)
        if st >= 400 or st == 0:
            if not quiet:
                log(f"  ! {st} en {path}: {str(res)[:120]}")
            return None
        return unwrap(res)


# ───────────────────────── catálogo común ─────────────────────────
def load_catalog(api, cache):
    log("· Catálogo de jugadores y calendario…")
    clubs = {}
    for t in api.get("/v3/teams-master") or []:
        clubs[str(t.get("id"))] = t.get("name") or t.get("shortName") or ""
    players = {}
    for p in api.get(f"{CMP}/players") or []:
        pid = str(p.get("id"))
        players[pid] = {
            "id": pid, "name": p.get("nickname") or p.get("name") or "?",
            "club": clubs.get(str(p.get("teamId")), ""),
            "position": POSITIONS.get(num(p.get("positionId")), ""),
            "market_value": num(p.get("marketValue")), "points": num(p.get("points")),
            "status": p.get("playerStatus") or "", "team_id": str(p.get("teamId") or ""),
            "week_points": {str(w.get("weekNumber")): w.get("points") for w in (p.get("weekPoints") or [])},
        }
    # nombres de jugadores que ya no están en LaLiga
    names = cache.setdefault("names", {})
    for pid, p in players.items():
        names[pid] = {"name": p["name"], "club": p["club"], "position": p["position"]}

    wk = api.get(f"{CMP}/week/current") or {}
    current = num(wk.get("weekNumber"), 1)
    weeks = cache.setdefault("weeks", {})
    for w in range(1, current + 1):
        if str(w) in weeks and "matches" in weeks[str(w)] and w < current:
            continue
        matches = api.get(f"{CMP}/calendar?weekNumber={w}") or []
        dates, by_team = [], {}
        for m in matches:
            d = parse_dt(m.get("matchDate") or m.get("date"))
            if not d:
                continue
            dates.append(d)
            for k in ("localId", "visitorId"):
                tid = m.get(k) if m.get(k) is not None else g(m, k.replace("Id", "") + ".id")
                if tid is not None:
                    by_team[str(tid)] = d.isoformat()
        if dates:
            weeks[str(w)] = {"matches": by_team}
    # inicio/fin reales de cada jornada, sin los partidos aplazados o adelantados
    for w, info in weeks.items():
        span = week_span([parse_dt(d) for d in info.get("matches", {}).values()])
        if span:
            info["start"], info["end"] = span[0].isoformat(), span[1].isoformat()
            info["outliers"] = sorted({d for d in info["matches"].values() if not (span[0] <= parse_dt(d) <= span[1])})
    log(f"  {len(players)} jugadores · jornada actual {current}")
    return {"clubs": clubs, "players": players, "current_week": current, "week_info": wk}


def week_span(dates):
    """Bloque principal de partidos de una jornada: la ventana de 5 días con más partidos.
    Así un partido aplazado (o adelantado) no cambia cuándo empieza o acaba la jornada."""
    dates = sorted(d for d in dates if d)
    if not dates:
        return None
    best = (0, 0, 0)
    for i, d in enumerate(dates):
        j = i
        while j + 1 < len(dates) and dates[j + 1] - d <= timedelta(days=5):
            j += 1
        if j - i + 1 > best[0]:
            best = (j - i + 1, i, j)
    return dates[best[1]], dates[best[2]]


def player_info(pid, catalog, cache, api=None, lid=None):
    pid = str(pid)
    if pid in catalog["players"]:
        return catalog["players"][pid]
    n = cache.setdefault("names", {}).get(pid)
    if not n and api and lid:
        d = api.get(f"{CMP}/player/{pid}/league/{lid}", quiet=True) or {}
        pm = d.get("playerMaster") or {}
        n = {"name": pm.get("nickname") or pm.get("name") or f"Jugador {pid}",
             "club": g(pm, "team.name", default=catalog["clubs"].get(str(pm.get("teamId")), "")),
             "position": POSITIONS.get(num(pm.get("positionId")), "")}
        cache["names"][pid] = n
    n = n or {"name": f"Jugador {pid}", "club": "", "position": ""}
    return {"id": pid, "market_value": None, "points": None, "status": "", **n}


def market_value_history(api, pid, cache):
    """Historial de valor de mercado; prueba varias rutas conocidas."""
    mv = cache.setdefault("mv", {})
    key = str(pid)
    if key in mv and time.time() - mv[key].get("t", 0) < 6 * 3600:
        return mv[key]["h"]
    paths = [cache.get("mv_path")] if cache.get("mv_path") else []
    paths += [p for p in ("/v3/player/{}/market-value", f"{CMP}/player/{{}}/market-value", "/v5/player/{}/market-value") if p not in paths]
    for p in paths:
        res = api.get(p.format(pid), quiet=True)
        if isinstance(res, list) and res:
            h = []
            for e in res:
                d = parse_dt(e.get("date") or e.get("marketValueDate") or e.get("createdAt"))
                v = e.get("marketValue", e.get("value"))
                if d and v is not None:
                    h.append([d.isoformat(), num(v)])
            if h:
                cache["mv_path"] = p
                h.sort()
                mv[key] = {"t": time.time(), "h": h}
                return h
    mv[key] = {"t": time.time(), "h": []}
    return []


def value_at(history, when):
    best = None
    for d, v in history:
        if parse_dt(d) <= when:
            best = v
        else:
            break
    return best if best is not None else (history[0][1] if history else None)


# ───────────────────────── FútbolFantasy (lesiones y valor diario) ─────────────────────────
FF = "https://www.futbolfantasy.com"
FF_STATE = {"down": False}


def fetch_text(url):
    if FF_STATE["down"]:
        return None
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*", "Accept-Language": "es-ES,es"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:
        log(f"  ! FútbolFantasy no responde: {e}. Se usarán los minutos jugados para detectar lesiones.")
        FF_STATE["down"] = True
        return None


def norm_name(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(t for t in re.sub(r"[^a-z ]", " ", s).split() if len(t) > 1)


def ff_index(cache):
    """Lista de jugadores de FútbolFantasy (id, nombre, valor actual). Se refresca cada 12 h."""
    ff = cache.setdefault("ff", {})
    idx = ff.get("index")
    if idx and time.time() - idx.get("t", 0) < 12 * 3600:
        return idx["rows"]
    page = fetch_text(f"{FF}/analytics/laliga-fantasy/mercado")
    rows = []
    for tag in re.findall(r"<tr[^>]*elemento_jugador[^>]*>", page or ""):
        a = dict(re.findall(r'(data-[a-z0-9-]+)="([^"]*)"', tag))
        if a.get("data-id"):
            rows.append({"id": a["data-id"], "name": norm_name(htmlmod.unescape(a.get("data-nombre", ""))),
                         "value": num(a.get("data-valor"))})
    if rows:
        ff["index"] = {"t": time.time(), "rows": rows}
        log(f"  FútbolFantasy: {len(rows)} jugadores")
    return rows or (idx or {}).get("rows", [])


def ff_match(pid, catalog, cache):
    """Empareja un jugador de LaLiga con FútbolFantasy por valor de mercado exacto y nombre."""
    ff = cache.setdefault("ff", {})
    m = ff.setdefault("match", {})
    if str(pid) in m:
        return m[str(pid)]
    rows = ff_index(cache)
    p = catalog["players"].get(str(pid)) or cache.get("names", {}).get(str(pid)) or {}
    nick, val = norm_name(p.get("name")), p.get("market_value") or 0
    toks = set(nick.split())
    best, score = None, 0
    for r in rows:
        rt = set(r["name"].split())
        sc = 0
        if val and r["value"] == val:
            sc += 10
        elif val and r["value"] and abs(r["value"] - val) / val < 0.03:
            sc += 3
        if toks and toks <= rt:
            sc += 5
        elif toks & rt:
            sc += 2
        if sc > score:
            best, score = r["id"], sc
    res = best if score >= 7 else None
    if res or rows:
        m[str(pid)] = res
    return res


def ff_detail(ffid, cache):
    """Lesiones [(inicio, fin, motivo)] y valor diario {fecha: valor} de un jugador."""
    ff = cache.setdefault("ff", {})
    det = ff.setdefault("detail", {})
    d = det.get(ffid)
    if d and time.time() - d.get("t", 0) < 20 * 3600:
        return d
    page = fetch_text(f"{FF}/analytics/laliga-fantasy/mercado/detalle/{ffid}")
    if not page:
        return d
    today = datetime.now().date()
    events = re.findall(r"if\(\(days > 0 && (?:true|false) && (\d+) < days\)[\s\S]{0,200}?xMin: '[\d/]+'[\s\S]*?alert\(\"(Inicio|Fin) Lesi[^:]*:\s*([^\"]*)\"\)", page)
    inj, open_ = [], {}
    for ago, kind, why in events:
        day = (today - timedelta(days=int(ago))).isoformat()
        why = htmlmod.unescape(why).strip()
        if kind == "Inicio":
            open_[why] = day
        else:
            inj.append([open_.pop(why, day), day, why])
    for why, start in open_.items():
        inj.append([start, None, why])
    ssy = today.year if today.month >= 7 else today.year - 1
    val = {}
    for dd, mm, v in re.findall(r'player_chartjs\.push\(\{date:"(\d\d)/(\d\d)",value:(\d+)\}\)', page):
        y = ssy if int(mm) >= 7 else ssy + 1
        if int(v) > 0:
            val[f"{y}-{mm}-{dd}"] = int(v)
    d = {"t": time.time(), "inj": sorted(inj), "val": val}
    det[ffid] = d
    return d


def ff_player(pid, catalog, cache):
    ffid = ff_match(pid, catalog, cache)
    return ff_detail(ffid, cache) if ffid else None


def injured_on(ffd, when, margin_days=2):
    """¿Estaba lesionado ese día? (o se lesionó en los 2 días anteriores a que constara)"""
    day = when.astimezone(timezone(madrid_offset(when.astimezone(timezone.utc)))).date()
    for start, end, why in ffd.get("inj", []):
        s = datetime.fromisoformat(start).date() - timedelta(days=margin_days)
        e = datetime.fromisoformat(end).date() if end else datetime.now().date()
        if s <= day <= e:
            return start, end, why
    return None


def ff_value_on(ffd, when):
    day = when.astimezone(timezone(madrid_offset(when.astimezone(timezone.utc)))).date()
    for k in range(0, 4):
        v = ffd.get("val", {}).get((day - timedelta(days=k)).isoformat())
        if v:
            return v
    return None


# ───────────────────────── una liga ─────────────────────────
def sync_league(api, league, catalog, cache, pages=80):
    lid = str(league["id"])
    rules = LEAGUE_RULES.get(lid)
    log(f"\n══ {league.get('name', lid)} ══")
    hist = jload(hist_file(lid), {"activity": {}, "snapshots": {}, "captains": {}})
    hist.setdefault("captains", {})

    standing = api.get(f"{CMP}/leagues/{lid}/standing") or []
    if isinstance(standing, dict):
        standing = standing.get("standing") or standing.get("ranking") or []
    managers = []
    for i, e in enumerate(standing, 1):
        team = e.get("team") or e
        mgr = team.get("manager") or {}
        managers.append({
            "team_id": str(team.get("id")),
            "id": str(g(mgr, "id", default=team.get("managerId", ""))),
            "name": mgr.get("managerName") or "?",
            "position": e.get("position") or i,
            "points": num(g(e, "points", default=team.get("teamPoints"))),
            "team_value": num(team.get("teamValue")),
            "money": team.get("teamMoney"),
        })
    by_uid = {m["id"]: m for m in managers}
    log(f"· {len(managers)} managers")

    squads = {}
    for m in managers:
        td = api.get(f"{CMP}/leagues/{lid}/teams/{m['team_id']}") or {}
        rows = []
        for pt in td.get("players", []) if isinstance(td, dict) else []:
            pm = pt.get("playerMaster") or {}
            pid = str(pm.get("id"))
            info = catalog["players"].get(pid, {})
            rows.append({
                "id": pid, "player_team_id": str(pt.get("playerTeamId")),
                "name": pm.get("nickname") or pm.get("name") or info.get("name", "?"),
                "club": g(pm, "team.name", default=info.get("club", "")),
                "position": POSITIONS.get(num(pm.get("positionId")), info.get("position", "")),
                "market_value": num(pm.get("marketValue")), "points": num(pm.get("points")),
                "status": pm.get("playerStatus") or info.get("status", ""),
                "clause": num(pt.get("buyoutClause")),
                "clause_locked_until": pt.get("buyoutClauseLockedEndTime"),
                "shielded": bool(pt.get("isShielded")),
                "on_sale": num(g(pt, "playerMarket.salePrice")) or None,
            })
        squads[m["team_id"]] = rows
        if isinstance(td, dict):
            m["team_value"] = num(td.get("teamValue")) or m["team_value"]
            if td.get("teamMoney") is not None:
                m["money"] = num(td.get("teamMoney"))
    log(f"· Plantillas: {sum(len(v) for v in squads.values())} jugadores")
    for m in managers:   # el saldo real solo lo da para tu propio equipo
        if m.get("money") is None:
            r = api.get(f"{CMP}/teams/{m['team_id']}/money", quiet=True)
            v = r.get("teamMoney", r.get("money")) if isinstance(r, dict) else (r if isinstance(r, (int, float)) else None)
            if v is not None:
                m["money"] = num(v)

    market = []
    for it in api.get(f"{CMP}/league/{lid}/market") or []:
        pm = g(it, "playerMaster", "playerTeam.playerMaster", default={}) or {}
        pid = str(pm.get("id"))
        info = player_info(pid, catalog, cache)
        seller = g(it, "sellerTeam.manager.managerName", "playerTeam.manager.managerName", default=None)
        market.append({
            "id": pid, "name": pm.get("nickname") or info["name"],
            "club": catalog["clubs"].get(str(pm.get("teamId")), info.get("club", "")),
            "position": POSITIONS.get(num(pm.get("positionId")), info.get("position", "")),
            "market_value": num(pm.get("marketValue")), "points": num(pm.get("points")),
            "sale_price": num(it.get("salePrice")) or num(pm.get("marketValue")),
            "seller": seller or "Mercado LaLiga", "expires": it.get("expirationDate"),
            "bids": num(it.get("numberOfBids") or it.get("numberOfOffers")),
        })
    log(f"· Mercado: {len(market)} jugadores")

    new = 0
    for i in range(pages):
        page = api.get(f"{CMP}/leagues/{lid}/activity/{i}")
        if not page or not isinstance(page, list):
            break
        seen_all = True
        for a in page:
            aid = str(a.get("id"))
            if aid not in hist["activity"]:
                seen_all = False
                new += 1
            hist["activity"][aid] = a       # se guarda en bruto
        if seen_all and i > 2:
            break
    log(f"· Actividad: {new} movimientos nuevos ({len(hist['activity'])} en total)")

    def uname(uid):
        return by_uid.get(str(uid), {}).get("name") if uid is not None else None

    activity = []
    for a in hist["activity"].values():
        t = a.get("activityTypeId")
        kind = ACTIVITY_TYPES.get(t, "otro")
        if kind in ("alta", "liga"):
            continue
        pid = str(a.get("playerMasterId") or "")
        info = player_info(pid, catalog, cache, api, lid) if pid else {"name": "", "club": "", "position": ""}
        u1, u2 = uname(a.get("user1Id")), uname(a.get("user2Id"))
        if kind in ("traspaso", "clausula"):
            buyer, seller = u1, u2 or "?"
        elif kind == "compra":
            buyer, seller = u1, "Mercado LaLiga"
        elif kind == "venta":
            buyer, seller = (u2 or "Mercado LaLiga"), u1
        elif kind in ("cesion", "fin_cesion"):
            buyer, seller = u2, u1          # user1 cede (cobra), user2 recibe (paga)
        else:
            buyer, seller = u1, None
        activity.append({
            "id": str(a.get("id")), "date": a.get("createdAt"), "type": kind, "type_id": t,
            "player_id": pid, "player": info["name"], "club": info.get("club", ""), "position": info.get("position", ""),
            "buyer": buyer, "seller": seller, "amount": num(a.get("amount")),
        })
    activity.sort(key=lambda a: a["date"] or "", reverse=True)

    today = datetime.now().strftime("%Y-%m-%d")
    hist["snapshots"][today] = {m["team_id"]: {"team_value": m["team_value"], "points": m["points"]} for m in managers}

    clause_costs = track_clauses(managers, activity, squads, hist)
    money_estimate(managers, activity, LEAGUE_MONEY.get(lid, {}), clause_costs)

    data = {
        "meta": {"league_id": lid, "league_name": league.get("name", f"Liga {lid}"),
                 "generated_at": datetime.now(timezone.utc).isoformat(), "source": "api",
                 "current_week": catalog["current_week"], "rules": rules,
                 "week_live": bool(catalog.get("week_info", {}).get("isLive"))},
        "managers": managers, "squads": squads, "market": market, "activity": activity,
        "snapshots": [{"date": d, "teams": t} for d, t in sorted(hist["snapshots"].items())],
    }
    if rules:
        sync_captains(api, lid, managers, catalog, hist)
    data["standings_by_week"] = standings_by_week(api, lid, managers, catalog, hist)
    if rules:
        data["alerts"], data["penalties"], data["captains"] = compute_alerts(rules, managers, activity, hist, catalog, cache, api, lid)
        apply_exclusions(data)
        # sanciones de puntos (capitanes) restadas desde la jornada en que se produjeron
        exc = jload(EXC_FILE, {})
        subs = {}
        for a in data["alerts"]:
            if a.get("points_sub") and a.get("week") and a["status"] != "excluida" and not exc.get(a["id"]):
                t = next((m["team_id"] for m in managers if m["name"] == a["manager"]), None)
                if t:
                    subs.setdefault(t, {}).setdefault(a["week"], 0)
                    subs[t][a["week"]] += a["points_sub"]
        data["standings_by_week"] = rank_weeks(data["standings_by_week"], subs)
        if rules.get("payments"):
            data["payments"] = compute_payments(rules["payments"], data["standings_by_week"], subs, catalog)
    extra = LEAGUE_EXTRA.get(lid, {})
    if extra.get("palmares"):
        data["palmares"] = extra["palmares"]
    if extra.get("copa"):
        data["copa"] = copa_config(lid, extra["copa"])
    jsave(hist_file(lid), hist)
    return data


def copa_config(lid, base):
    cfg = json.loads(json.dumps(base))
    saved = jload(COPA_FILE, {}).get(str(lid), {})
    for k, v in saved.get("weeks", {}).items():
        cfg["weeks"][k] = v
    return cfg


def set_copa_week(lid, rnd, week):
    allc = jload(COPA_FILE, {})
    allc.setdefault(str(lid), {}).setdefault("weeks", {})[rnd] = int(week) if week not in (None, "", "null") else None
    jsave(COPA_FILE, allc, indent=1)
    bundle = jload(DATA_FILE, None)
    if bundle:
        for l in bundle.get("leagues", []):
            if l["meta"]["league_id"] == str(lid) and LEAGUE_EXTRA.get(str(lid), {}).get("copa"):
                l["copa"] = copa_config(str(lid), LEAGUE_EXTRA[str(lid)]["copa"])
        jsave(DATA_FILE, bundle)
        build_app(bundle)
    return bundle


def initial_squads(managers, activity, squads, hist, by_uid, catalog, cache):
    """Equipo que dio LaLiga a cada manager al empezar y lo que valía ese día (según FútbolFantasy)."""
    names = {m["name"] for m in managers}
    joined = {}
    for a in hist["activity"].values():
        if a.get("activityTypeId") == 9 and str(a.get("user1Id")) in by_uid:
            joined[by_uid[str(a["user1Id"])]["name"]] = a.get("createdAt")
    first = min((a["date"] for a in activity if a["date"]), default=None)
    acquired = {n: set() for n in names}
    initial = {n: set() for n in names}
    for a in sorted(activity, key=lambda a: a["date"] or ""):
        if a["type"] in ("venta", "traspaso", "clausula") and a["seller"] in names:
            if a["player_id"] not in acquired[a["seller"]]:
                initial[a["seller"]].add(a["player_id"])
            acquired[a["seller"]].discard(a["player_id"])
            acquired[a["seller"]].add("sold:" + a["player_id"])
        if a["type"] in ("compra", "traspaso", "clausula") and a["buyer"] in names:
            acquired[a["buyer"]].add(a["player_id"])
    for m in managers:
        for p in squads.get(m["team_id"], []):
            if p["id"] not in acquired[m["name"]] and "sold:" + p["id"] not in acquired[m["name"]]:
                initial[m["name"]].add(p["id"])
    store = hist.setdefault("initial_values", {})
    out = {}
    log("· Equipos iniciales (valor el día de entrada, FútbolFantasy)…")
    for m in managers:
        n = m["name"]
        when = parse_dt(joined.get(n) or first)
        total, found, rows = 0, 0, []
        for pid in sorted(initial[n]):
            key = f"{n}|{pid}"
            v = store.get(key)
            if v is None and when:
                ffd = ff_player(pid, catalog, cache)
                v = ff_value_on(ffd, when) if ffd else None
                if v:
                    store[key] = v
            info = player_info(pid, catalog, cache)
            rows.append({"player_id": pid, "player": info["name"], "value": v})
            if v:
                total += v
                found += 1
        out[n] = {"value": total if found == len(initial[n]) and found else None, "partial": total,
                  "players": rows, "joined": joined.get(n) or first, "found": found, "n": len(initial[n])}
    ok = sum(1 for v in out.values() if v["value"])
    log(f"  {ok} de {len(managers)} equipos iniciales valorados")
    return out


def track_clauses(managers, activity, squads, hist):
    """Subidas de cláusula: cuestan la mitad de lo que sube la cláusula. La API no las registra,
    así que se deducen: cláusula al fichar = precio pagado (mínimo 1 M, gratis); cada día se guarda la cláusula más alta
    vista mientras el jugador sigue en el equipo. Si la cláusula coincide con el valor de mercado,
    se considera una subida automática (sin coste)."""
    names = {m["name"]: m["team_id"] for m in managers}
    last_acq = {}
    for a in sorted(activity, key=lambda a: a["date"] or ""):
        if a["type"] in ("compra", "traspaso", "clausula") and a["buyer"] in names:
            last_acq[(a["buyer"], a["player_id"])] = a
    store = hist.setdefault("clause_max", {})
    for m in managers:
        for p in squads.get(m["team_id"], []):
            acq = last_acq.get((m["name"], p["id"]))
            if not acq or not acq["amount"]:
                continue
            key = f"{m['team_id']}|{p['id']}|{acq['id']}"
            rec = store.setdefault(key, {"manager": m["name"], "player": p["name"], "player_id": p["id"],
                                         "paid": acq["amount"], "bought_at": acq["date"], "max": acq["amount"]})
            rec["base"] = max(rec["paid"], MIN_CLAUSE)   # cláusula inicial gratuita
            cl, mv = p.get("clause") or 0, p.get("market_value") or 0
            automatic = mv and abs(cl - mv) / mv < 0.02
            if cl > rec["max"] and not automatic:
                rec["max"] = cl
                rec["seen"] = datetime.now().strftime("%Y-%m-%d")
    out = {m["name"]: {"cost": 0, "items": []} for m in managers}
    for rec in store.values():
        base = max(rec["paid"], MIN_CLAUSE)
        if rec["manager"] in out and rec["max"] > base:
            c = (rec["max"] - base) / 2
            out[rec["manager"]]["cost"] += c
            out[rec["manager"]]["items"].append({"player": rec["player"], "player_id": rec["player_id"],
                                                 "paid": rec["paid"], "clause": rec["max"], "cost": c})
    for v in out.values():
        v["items"].sort(key=lambda x: -x["cost"])
    return out


def money_estimate(managers, activity, cfg=None, clause_costs=None):
    """Saldo estimado = inicial + premios por jornada + bonus 11 ideal + vídeos + cesiones + ventas − compras.
    El saldo inicial se calibra con tu propio equipo (el único con saldo real visible)."""
    cfg = cfg or {}
    keys = ("jornadas", "bonus11", "videos", "cesiones", "ventas", "compras", "clausulas")
    clause_costs = clause_costs or {}
    flows = {m["name"]: dict.fromkeys(keys, 0) for m in managers}
    for a in activity:
        b, s_ = a["buyer"], a["seller"]
        if a["type"] == "jornada" and b in flows:
            flows[b]["jornadas"] += a["amount"]
        elif a["type"] == "bonus11" and b in flows:
            flows[b]["bonus11"] += a["amount"]
        elif a["type"] == "cesion":
            if s_ in flows:
                flows[s_]["cesiones"] += a["amount"]
            if b in flows:
                flows[b]["cesiones"] -= a["amount"]
        elif a["type"] in ("compra", "traspaso", "clausula"):
            if b in flows:
                flows[b]["compras"] += a["amount"]
            if s_ in flows:
                flows[s_]["ventas"] += a["amount"]
        elif a["type"] == "venta" and s_ in flows:
            flows[s_]["ventas"] += a["amount"]
    video_days = 0
    if cfg.get("video_daily") and cfg.get("video_since"):
        since = datetime.fromisoformat(cfg["video_since"]).date()
        video_days = max(0, (datetime.now().date() - since).days + 1)
        for f in flows.values():
            f["videos"] = video_days * cfg["video_daily"]
    for n, f in flows.items():
        f["clausulas"] = round((clause_costs.get(n) or {}).get("cost", 0))
    net = lambda f: f["jornadas"] + f["bonus11"] + f["videos"] + f["cesiones"] + f["ventas"] - f["compras"] - f["clausulas"]
    # todos empiezan igual: 100 M en caja y un equipo de 130 M
    base = cfg.get("initial_cash", INITIAL_CASH)
    for m in managers:
        f = flows[m["name"]]
        m["flows"] = f
        m["money_real"] = m.get("money")
        m["money_est"] = base + net(f)
        m["money_base"] = base
        m["initial_team_value"] = cfg.get("initial_team_value", INITIAL_TEAM_VALUE)
        m["clause_items"] = (clause_costs.get(m["name"]) or {}).get("items", [])[:30]
        if m.get("money") is not None and m["money_est"] is not None:
            m["unrecorded"] = m["money_est"] - m["money"]   # blindajes, subidas de cláusula… que la API no da
        m["video_info"] = {"days": video_days, "daily": cfg.get("video_daily"), "since": cfg.get("video_since")} if video_days else None


def sync_captains(api, lid, managers, catalog, hist):
    cur = catalog["current_week"]
    log("· Capitanes por jornada…")
    n = 0
    for m in managers:
        for w in range(1, cur + 1):
            key = f"{m['team_id']}|{w}"
            done = hist["captains"].get(key)
            if done and done.get("final") and "lineup" in done:
                continue
            lu = api.get(f"{CMP}/teams/{m['team_id']}/lineup/week/{w}", quiet=True)
            if not isinstance(lu, dict) or not lu.get("formation"):
                continue
            f = lu["formation"]
            cap = str(f.get("captain") or "")
            slot, lineup, by_pt = None, [], {}
            for pos in ("goalkeeper", "defender", "midfield", "striker"):
                for s in f.get(pos) or []:
                    lineup.append(str(g(s, "playerMaster.id", default="")))
                    if str(s.get("playerTeamId")) == cap:
                        slot = s
            bench = f.get("bench") or {}
            for v in (bench.values() if isinstance(bench, dict) else bench or []):
                for s in (v if isinstance(v, list) else [v]):
                    if isinstance(s, dict):
                        by_pt[str(s.get("playerTeamId"))] = str(g(s, "playerMaster.id", default=""))
            for sub in (lu.get("benchSubstitutions") or {}).values():
                if isinstance(sub, dict) and str(sub.get("in")) in by_pt:
                    lineup.append(by_pt[str(sub.get("in"))])
            rec = {"team_id": m["team_id"], "week": w, "final": w < cur, "lineup_points": num(lu.get("points")),
                   "factor": num(lu.get("captainFactor"), 2), "snapshot": lu.get("teamSnapshotTookOn"),
                   "lineup": [x for x in lineup if x]}
            if slot:
                pm = slot["playerMaster"]
                pts = next((x.get("totalPoints") for x in pm.get("lastStats") or [] if x.get("weekNumber") == w), None)
                if pts is None:
                    pts = catalog["players"].get(str(pm.get("id")), {}).get("week_points", {}).get(str(w))
                rec.update({"player_id": str(pm.get("id")), "player": pm.get("nickname") or pm.get("name"),
                            "points": num(pts), "value_now": num(pm.get("marketValue"))})
            hist["captains"][key] = rec
            n += 1
    log(f"  {n} alineaciones leídas")


def standings_by_week(api, lid, managers, catalog, hist):
    """Puntos de cada equipo en cada jornada (API de clasificación por jornada; si falla, alineaciones)."""
    cur = catalog["current_week"]
    store = hist.setdefault("week_standing", {})
    log("· Clasificación por jornada…")
    for w in range(1, cur + 1):
        if str(w) in store and w < cur - 1:
            continue
        res = api.get(f"{CMP}/leagues/{lid}/standing/{w}", quiet=True)
        if isinstance(res, dict):
            res = res.get("standing") or res.get("ranking") or res.get("elements") or []
        rows = {}
        for e in res or []:
            team = e.get("team") or {}
            tid = str(team.get("id") or e.get("teamId") or "")
            if tid:
                rows[tid] = {k: num(v) for k, v in {**team, **e}.items()
                             if k in ("points", "weekPoints", "teamPoints", "position", "livePoints") and v is not None}
        if rows:
            store[str(w)] = rows
    totals = {m["team_id"]: m["points"] for m in managers}
    weeks = sorted(int(w) for w in store)
    weekly = {}
    if weeks:
        # ¿el campo es de la jornada o acumulado? Se elige el que cuadra con los puntos totales actuales.
        best, err = None, None
        for f in ("weekPoints", "points", "teamPoints"):
            sums = {t: sum(store[str(w)].get(t, {}).get(f, 0) for w in weeks) for t in totals}
            e = sum(abs(sums[t] - totals[t]) for t in totals)
            if any(store[str(w)].get(t, {}).get(f) for w in weeks for t in totals) and (err is None or e < err):
                best, err = f, e
        cum_f = next((f for f in ("points", "teamPoints") if all(
            abs(store[str(weeks[-1])].get(t, {}).get(f, -1e9) - totals[t]) <= max(60, totals[t] * 0.1) for t in totals)), None)
        if best and err is not None and err <= sum(totals.values()) * 0.1:
            for w in weeks:
                weekly[w] = {t: store[str(w)].get(t, {}).get(best, 0) for t in totals}
        elif cum_f:
            prev = {t: 0 for t in totals}
            for w in weeks:
                cum = {t: store[str(w)].get(t, {}).get(cum_f, prev[t]) for t in totals}
                weekly[w] = {t: cum[t] - prev[t] for t in totals}
                prev = cum
    if not weekly:   # plan B: puntos de las alineaciones (solo ligas con normas)
        for c in hist.get("captains", {}).values():
            weekly.setdefault(c["week"], {})[c["team_id"]] = c.get("lineup_points", 0)
    if not weekly:
        log("  (no disponible)")
        return []
    out = [{"week": w, "points": weekly[w]} for w in sorted(weekly)]
    log(f"  {len(out)} jornadas")
    return rank_weeks(out, {})


def rank_weeks(rows, subs):
    """Acumula puntos jornada a jornada (restando sanciones) y calcula la posición de cada equipo."""
    cum = {}
    out = []
    for r in sorted(rows, key=lambda r: r["week"]):
        w = r["week"]
        for t, p in r["points"].items():
            cum[t] = cum.get(t, 0) + p - (subs.get(t, {}).get(w, 0))
        order = sorted(cum, key=lambda t: -cum[t])
        adj = {t: p - subs.get(t, {}).get(w, 0) for t, p in r["points"].items()}
        out.append({"week": w, "points": r["points"], "adj": adj, "total": dict(cum),
                    "pos": {t: i + 1 for i, t in enumerate(order)}})
    return out


def pay_with_ties(week, kind, points, table):
    """Reparte los pagos por posición. Si varios empatan a puntos, suman lo que tocaba
    a esas posiciones y lo dividen a partes iguales (8º y 9º empatados: (0,5 + 1) / 2 = 0,75 cada uno)."""
    order = sorted(points, key=lambda t: -points[t])
    out, i = [], 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and points[order[j + 1]] == points[order[i]]:
            j += 1
        positions = list(range(i + 1, j + 2))
        share = sum(table.get(p, 0) for p in positions) / len(positions)
        if share:
            for t in order[i:j + 1]:
                out.append({"week": week, "kind": kind, "team_id": t, "position": positions[0], "positions": positions,
                            "tied": len(positions) > 1, "points": points[t], "amount": round(share, 2)})
        i = j + 1
    return out


def compute_payments(cfg, rows, subs, catalog):
    """Pagos al bote: cada jornada según la clasificación de la jornada (con sanciones),
    y en las jornadas especiales según la general. Solo jornadas terminadas."""
    cur = catalog["current_week"]
    live = bool(catalog.get("week_info", {}).get("isLive"))
    weekly = {int(k): v for k, v in cfg.get("weekly", {}).items()}
    miles = {int(w): {int(k): v for k, v in t.items()} for w, t in cfg.get("milestones", {}).items()}
    out = []
    for r in rows:
        w = r["week"]
        if w > cur or (w == cur and live):
            continue
        pts = {t: p - subs.get(t, {}).get(w, 0) for t, p in r["points"].items()}
        out += pay_with_ties(w, "jornada", pts, weekly)
        if w in miles:
            out += pay_with_ties(w, "general", r["total"], miles[w])
    return {"items": out, "config": {"weekly": weekly, "milestones": miles}, "last_week": max((p["week"] for p in out), default=0)}


def week_boundaries(cache, break_hour):
    """Inicio de cada jornada (primer partido) + viernes a las HH:00 de los parones."""
    weeks = sorted(((int(w), parse_dt(v["start"]), parse_dt(v["end"])) for w, v in cache.get("weeks", {}).items()), key=lambda x: x[0])
    out = [(s, f"Jornada {w}") for w, s, e in weeks]
    for (w1, s1, e1), (w2, s2, e2) in zip(weeks, weeks[1:]):
        if (s2 - e1).days >= 9:   # parón
            d = e1.astimezone(timezone.utc) + timedelta(days=1)
            while d < s2:
                local = d + madrid_offset(d)
                if local.weekday() == 4:
                    fri = datetime(local.year, local.month, local.day, break_hour, tzinfo=timezone.utc) - madrid_offset(d)
                    if e1 < fri < s2:
                        out.append((fri, f"Parón (viernes {fri.astimezone(timezone(madrid_offset(fri))).strftime('%d/%m')} {break_hour}:00)"))
                d += timedelta(days=1)
    return sorted(out, key=lambda x: x[0])


def compute_alerts(rules, managers, activity, hist, catalog, cache, api, lid):
    alerts = []
    names = {m["name"] for m in managers}
    tid_of = {m["name"]: m["team_id"] for m in managers}
    ctx = {"rules": rules, "catalog": catalog, "cache": cache, "api": api, "lid": lid, "hist": hist,
           "tid_of": tid_of, "stats": {}, "bounds": week_boundaries(cache, rules.get("break_friday_hour", 21))}

    # 1) jugador vendido AL MERCADO sin haber disputado una jornada con él
    if rules.get("min_one_week"):
        holding = {}   # (manager, player) -> evento de compra
        for a in sorted(activity, key=lambda a: a["date"] or ""):
            if a["type"] in ("compra", "traspaso", "clausula") and a["buyer"] in names:
                if a["type"] != "compra" and a["seller"] in names:
                    holding.pop((a["seller"], a["player_id"]), None)   # vender a otro manager: permitido
                holding[(a["buyer"], a["player_id"])] = a
            elif a["type"] == "venta" and a["seller"] in names:
                buy = holding.pop((a["seller"], a["player_id"]), None)
                if buy:
                    al = check_sale(a["seller"], buy, a, ctx)
                    if al:
                        alerts.append(al)

    # 2) capitán de más de X millones
    cmax = rules.get("captain_max_value")
    caps = []
    if cmax:
        for key, c in sorted(hist.get("captains", {}).items(), key=lambda kv: (kv[1]["week"], kv[0])):
            if not c.get("player_id"):
                continue
            ws = parse_dt(cache.get("weeks", {}).get(str(c["week"]), {}).get("start"))
            val, src = None, "actual"
            if ws:
                # 1º valor oficial de LaLiga ese día; 2º FútbolFantasy
                h = market_value_history(api, c["player_id"], cache)
                v = value_at(h, ws) if h else None
                if v:
                    val, src = v, "LaLiga"
                else:
                    ffd = ff_player(c["player_id"], catalog, cache) if (c.get("value_now") or 0) > cmax * 0.5 else None
                    v = ff_value_on(ffd, ws) if ffd else None
                    if v:
                        val, src = v, "FútbolFantasy"
            if val is None:
                val = c.get("value_now")
            mgr = next((m["name"] for m in managers if m["team_id"] == c["team_id"]), "?")
            caps.append({k: v for k, v in c.items() if k != "lineup"} | {"manager": mgr, "value": val, "value_source": src})
            if val and val > cmax:
                sub = (c.get("points") or 0) * rules.get("captain_points_mult", 2)
                alerts.append({"id": f"capitan|{mgr}|{c['week']}", "rule": "capitan", "manager": mgr, "week": c["week"],
                               "player": c["player"], "player_id": c["player_id"], "value": val, "value_source": src,
                               "points": c.get("points"), "points_sub": sub, "fine": rules.get("captain_fine", 0),
                               "status": "revisar" if src == "actual" else "confirmada",
                               "note": (f"Valor el {ws.strftime('%d/%m')}, día que empezó la jornada {c['week']}, según {src}."
                                        if src != "actual" else "Valor actual del jugador: no se ha podido leer su valor en esa jornada."),
                               "date": cache["weeks"][str(c["week"])]["start"]})
    alerts.sort(key=lambda x: x["date"] or "", reverse=True)
    for a in alerts:
        a["auto_status"] = a["status"]
    pen = {m["team_id"]: {"fine": 0.0, "points": 0, "n": 0} for m in managers}
    return alerts, pen, caps


def player_stats(ctx, pid):
    """minutos y tarjetas por jornada (de la ficha del jugador)."""
    if pid in ctx["stats"]:
        return ctx["stats"][pid]
    d = ctx["api"].get(f"{CMP}/player/{pid}/league/{ctx['lid']}", quiet=True) or {}
    out = {}
    for x in g(d, "playerMaster.playerStats", default=[]) or []:
        st = x.get("stats") or {}
        first = lambda k: (st.get(k) or [0])[0]
        out[str(x.get("weekNumber"))] = {"mins": first("mins_played"), "red": first("red_card") or first("second_yellow_card"),
                                          "points": x.get("totalPoints")}
    ctx["stats"][pid] = out
    return out


def check_sale(seller, buy, sale, ctx):
    """Devuelve una alerta si la venta al mercado es antes de haber disputado una jornada con el jugador."""
    t1, t2 = parse_dt(buy["date"]), parse_dt(sale["date"])
    cache, catalog, hist = ctx["cache"], ctx["catalog"], ctx["hist"]
    pid = sale["player_id"]
    team = catalog["players"].get(pid, {}).get("team_id")
    tid = ctx["tid_of"].get(seller)
    weeks = sorted(cache.get("weeks", {}).items(), key=lambda kv: int(kv[0]))

    # a) empezó una jornada entre la compra y la venta (o, en un parón, pasó un viernes a las 21:00)
    for b, label in ctx["bounds"]:
        if t1 < b <= t2:
            return None
    # b) lo fichó con la jornada ya empezada, lo alineó y ya jugó su partido (aunque lo expulsaran)
    for w, info in weeks:
        played_at = parse_dt(info.get("matches", {}).get(team)) if team else None
        if played_at and t1 < played_at <= t2:
            lu = hist.get("captains", {}).get(f"{tid}|{w}", {}).get("lineup") or []
            if pid in lu:
                return None

    nb = next((b for b in ctx["bounds"] if b[0] > t1), None)
    base = {"id": f"jornada|{seller}|{pid}|{sale['date']}", "rule": "jornada", "manager": seller,
            "player": sale["player"], "player_id": pid,
            "bought_at": buy["date"], "bought_price": buy["amount"], "bought_from": buy["seller"],
            "sold_at": sale["date"], "sold_price": sale["amount"], "sold_to": sale["buyer"],
            "hours": round((t2 - t1).total_seconds() / 3600, 1),
            "next_boundary": nb[1] if nb else None, "fine": ctx["rules"].get("trade_fine", 0),
            "points_sub": 0, "date": sale["date"]}

    # c) ¿estaba lesionado? Primero FútbolFantasy (fechas exactas de cada lesión)
    ffd = ff_player(pid, catalog, cache)
    if ffd is not None:
        inj = injured_on(ffd, t2)
        if inj:
            fmt = lambda d: datetime.fromisoformat(d).strftime("%d/%m") if d else "hoy"
            return base | {"status": "excluida", "auto_excluded": True,
                           "note": f"Lesionado según FútbolFantasy: {inj[2]} (del {fmt(inj[0])} al {fmt(inj[1])}). Se puede vender."}
        return base | {"status": "confirmada", "note": "Según FútbolFantasy no estaba lesionado."}

    # sin datos de FútbolFantasy: se mira si jugó la jornada siguiente a la venta
    status, note = "confirmada", ""
    stats = player_stats(ctx, pid)
    nxt = [(w, parse_dt(i.get("matches", {}).get(team) or i["start"])) for w, i in weeks]
    nxt = [(w, d) for w, d in nxt if d and d > t2]
    prev = [(w, i) for w, i in weeks if team and parse_dt(i.get("matches", {}).get(team) or i["start"]) <= t2]
    last = stats.get(prev[-1][0]) if prev else None
    if nxt and stats.get(nxt[0][0]) is not None:
        w = nxt[0][0]
        mins = stats[w]["mins"]
        if not mins:
            status, note = "revisar", f"Probable lesión: no jugó ni un minuto en la jornada {w}, después de la venta."
    elif not nxt or stats.get(nxt[0][0]) is None:
        status, note = "revisar", "Aún no se ha jugado la siguiente jornada: no se puede saber si estaba lesionado."
    if last and last.get("mins") and last["mins"] < 60 and status == "confirmada":
        status, note = "revisar", f"En su último partido antes de la venta solo jugó {last['mins']} min: puede que se lesionara."
    if catalog["players"].get(pid, {}).get("status") == "injured":
        status = "revisar"
        note = (note + " " if note else "") + "Ahora mismo está lesionado."

    return base | {"status": status, "note": (note + " No se ha encontrado en FútbolFantasy.").strip()}


def apply_exclusions(data):
    """Aplica las alertas que has marcado como «no cuenta» y recalcula multas y puntos."""
    exc = jload(EXC_FILE, {})
    if "alerts" not in data:
        return data
    pen = {m["team_id"]: {"fine": 0.0, "points": 0, "n": 0} for m in data["managers"]}
    tid_of = {m["name"]: m["team_id"] for m in data["managers"]}
    for a in data["alerts"]:
        e = exc.get(a["id"])
        a["status"] = "excluida" if e else a.get("auto_status", a["status"])
        a["excluded_reason"] = e.get("reason") if e else None
        t = tid_of.get(a["manager"])
        if t and a["status"] != "excluida":
            pen[t]["fine"] += a["fine"]
            pen[t]["points"] += a.get("points_sub", 0)
            pen[t]["n"] += 1
    data["penalties"] = pen
    return data


def set_exclusion(alert_id, exclude, reason=""):
    exc = jload(EXC_FILE, {})
    if exclude:
        exc[alert_id] = {"reason": reason or "Marcada a mano", "at": datetime.now().isoformat(timespec="minutes")}
    else:
        exc.pop(alert_id, None)
    jsave(EXC_FILE, exc, indent=1)
    bundle = jload(DATA_FILE, None)
    if bundle and bundle.get("leagues"):
        for l in bundle["leagues"]:
            apply_exclusions(l)
        jsave(DATA_FILE, bundle)
        build_app(bundle)
    return bundle


# ───────────────────────── sincronización ─────────────────────────
def sync_all(league_filter=None, pages=80):
    api = Api(get_token())
    cache = jload(CACHE_FILE, {})
    leagues = api.get(f"{CMP}/leagues") or []
    if isinstance(leagues, dict):
        leagues = leagues.get("leagues") or [leagues]
    if not leagues:
        raise RuntimeError("No se encontraron ligas para tu cuenta.")
    if league_filter:
        leagues = [l for l in leagues if str(l.get("id")) == str(league_filter)]
    log("Ligas: " + ", ".join(l.get("name", "?") for l in leagues))
    catalog = load_catalog(api, cache)
    out = []
    for l in leagues:
        out.append(sync_league(api, l, catalog, cache, pages))
    jsave(CACHE_FILE, cache)
    bundle = {"generated_at": datetime.now(timezone.utc).isoformat(), "leagues": out}
    # conserva ligas no sincronizadas en esta pasada
    old = jload(DATA_FILE, {})
    if league_filter and isinstance(old, dict) and old.get("leagues"):
        keep = [l for l in old["leagues"] if l["meta"]["league_id"] != str(league_filter)]
        bundle["leagues"] = keep + out
    jsave(DATA_FILE, bundle, indent=None)
    build_app(bundle)
    log(f"\n✔ Listo ({len(bundle['leagues'])} ligas). Abre la app con:  python servidor.py")
    return bundle


def build_app(data):
    if not os.path.exists(APP_TEMPLATE):
        return
    with open(APP_TEMPLATE, encoding="utf-8") as f:
        html = f.read()
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    new = re.sub(r"/\*DATA_START\*/.*?/\*DATA_END\*/",
                 lambda _: f"/*DATA_START*/{payload}/*DATA_END*/", html, flags=re.S)
    with open(APP_TEMPLATE, "w", encoding="utf-8") as f:
        f.write(new)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Sincroniza tus ligas de LaLiga Fantasy")
    ap.add_argument("cmd", nargs="?", default="sync", choices=["sync", "login"])
    ap.add_argument("--league", help="sincronizar solo esta liga (ID)")
    ap.add_argument("--pages", type=int, default=80, help="páginas de actividad a leer como máximo")
    args = ap.parse_args()
    try:
        if args.cmd == "login":
            cmd_login()
        else:
            sync_all(args.league, args.pages)
    except AuthError as e:
        sys.exit(str(e))
