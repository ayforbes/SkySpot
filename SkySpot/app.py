# app.py
import os
import csv
import math
from time import time as _now
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from flask import Flask, jsonify, render_template, request
from dotenv import load_dotenv
from zoneinfo import ZoneInfo

load_dotenv()
app = Flask(__name__, template_folder="templates", static_folder="static")

# ----- ATL & tunables -----
ATL, ATL_ICAO = "ATL", "KATL"
ATL_LAT, ATL_LON = 33.6374008, -84.4298161
ATL_ELEV_FT = 1026

ON_GROUND_RADIUS_NM = float(os.getenv("SKYSPOT_GROUND_RADIUS_NM", "3.0"))  # classifier
ARRIVE_RADIUS_NM    = float(os.getenv("SKYSPOT_ARRIVE_RADIUS_NM", "25.0"))
ALT_GROUND_BUFFER_FT = 600
VS_GROUND_ABS_MAX = 128
GS_GROUND_MAX = 60

# ✱ UI-only limits you requested
GROUND_UI_RADIUS_NM = 0.8
ARRIVAL_MIN_ALT_FT = 2000

# Hide specific airline codes per section (your request)
ON_GROUND_HIDE_CODES = {"EDV", "DAL", "AAL", "NKS", "SWA"}
ARRIVING_HIDE_CODES  = {"DAL", "NKS", "AAL", "SWA"}

# Tracker
TRACK_WINDOW_SEC = int(os.getenv("SKYSPOT_TRACKER_WINDOW", "120"))
POLL_MIN_SEP_SEC = int(os.getenv("SKYSPOT_TRACKER_MIN_SEP", "10"))
STABLE_DIST_NM   = float(os.getenv("SKYSPOT_TRACKER_DIST_NM", "3.0"))
MAX_GS_TAXI, MAX_VS_FOR_GROUND, MAX_ALT_DELTA = 60, 128, 150

# Fetch config
FETCH_BOUNDS_N_S_W_E = os.getenv("SKYSPOT_FETCH_BOUNDS", "34.7,32.8,-85.3,-83.5")
LIVE_LIMIT = os.getenv("SKYSPOT_LIVE_LIMIT", "500")
ATL_FALLBACK_ENABLED = (os.getenv("SKYSPOT_ATL_FALLBACK", "1") == "1")

ONLY_UNIQUE_ON_GROUND = (os.getenv("SKYSPOT_ONLY_UNIQUE_ONGROUND", "0") == "1")
ARRIVALS_REQUIRE_UNIQUE = (os.getenv("SKYSPOT_ARRIVALS_REQUIRE_UNIQUE", "1") == "1")

CSV_FILE = os.getenv("SKYSPOT_CSV", "unique_planes.csv")
API_KEY = (os.getenv("SKYSPOT_API_KEY") or "").strip()
FR24_ACCEPT_VERSION = os.getenv("FR24_ACCEPT_VERSION", "v1")

TAXI_LANDED_WINDOW_MIN, TAXI_GATE_RECENT_MIN = 30, 10
ALLOWED_PREFIXES = {"UAL", "AAL", "EDV", "FFT"}  # unchanged; used for “unique” heuristic

# ----- Helpers -----
def haversine_nm(lat1, lon1, lat2, lon2):
    R_NM = 3440.065
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlambda/2)**2
    return 2 * R_NM * math.asin(math.sqrt(a))

def normalize_airport_code(iata: Optional[str], icao: Optional[str]) -> str:
    iata, icao = (iata or "").upper(), (icao or "").upper()
    if iata: return iata
    if icao == ATL_ICAO: return ATL
    return icao

def is_atl(code: Optional[str]) -> bool:
    return (code or "").upper() in (ATL, ATL_ICAO)

def parse_iso(s: Optional[str]) -> Optional[datetime]:
    try:
        if not s: return None
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None

def safe_text(resp: requests.Response) -> str:
    try: return (resp.text or "")[:4000]
    except Exception: return ""

def session_with_headers() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "authorization": f"Bearer {API_KEY}",
        "accept": "application/json",
        "Accept-Version": FR24_ACCEPT_VERSION,
        "user-agent": "SkySpot/1.0 (+ATL monitor)",
    })
    return s

# ----- TTL Cache -----
class TTLCache:
    def __init__(self, ttl_seconds: int = 6 * 60 * 60):
        self.ttl = ttl_seconds
        self.store: Dict[str, Tuple[float, Any]] = {}
    def get(self, key: str) -> Optional[Any]:
        v = self.store.get(key); 
        if not v: return None
        ts, val = v
        if _now() - ts > self.ttl:
            self.store.pop(key, None); return None
        return val
    def set(self, key: str, val: Any):
        self.store[key] = (_now(), val)

AIRLINE_CACHE = TTLCache(24*60*60)
AIRPORT_CACHE = TTLCache(24*60*60)
SUMMARY_CACHE = TTLCache(10*60)
EVENTS_CACHE  = TTLCache(90)

# ----- Uniqueness list -----
KNOWN_TAILS: set[str] = set()
try:
    with open(CSV_FILE, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            tail = (row.get("Tail Number") or "").strip().upper()
            if tail and tail != "N/A":
                KNOWN_TAILS.add(tail.split()[0].split("(")[0].strip().upper())
except FileNotFoundError:
    pass

# ----- Static lookups -----
def get_airline_name(icao: Optional[str]) -> str:
    icao = (icao or "").upper()
    if not icao: return "N/A"
    if (cached := AIRLINE_CACHE.get(icao)): return cached
    try:
        r = session_with_headers().get(
            f"https://fr24api.flightradar24.com/api/static/airlines/{icao}/light", timeout=10
        )
        if r.ok:
            name = r.json().get("name") or icao
            AIRLINE_CACHE.set(icao, name); return name
    except Exception: pass
    return icao

def get_airport_name(code: Optional[str]) -> str:
    code = (code or "").upper()
    if not code: return "N/A"
    if (cached := AIRPORT_CACHE.get(code)): return cached
    if code in (ATL, ATL_ICAO):
        name = "Hartsfield-Jackson Atlanta International Airport (ATL)"
        AIRPORT_CACHE.set(code, name); return name
    AIRPORT_CACHE.set(code, code); return code

# ----- FR24 calls -----
def fr24_fetch_live_full(bounds_n_s_w_e: str, extra_params: Optional[Dict[str, str]] = None):
    s = session_with_headers()
    url = "https://fr24api.flightradar24.com/api/live/flight-positions/full"
    params = {"bounds": bounds_n_s_w_e, "limit": LIVE_LIMIT}
    if extra_params: params.update({k: str(v) for k, v in extra_params.items()})
    try:
        resp = s.get(url, params=params, timeout=12, allow_redirects=False)
        if 300 <= resp.status_code < 400 and resp.headers.get("Location"):
            resp = s.get(resp.headers["Location"], params=params, timeout=12, allow_redirects=False)
        if not resp.ok:
            return [], {"error": f"HTTP {resp.status_code}", "body": safe_text(resp)}
        data = resp.json()
        return data.get("data") or [], None
    except requests.exceptions.RequestException as e:
        return [], {"error": f"Network error: {e}"}
    except ValueError:
        return [], {"error": "Non-JSON response"}

def get_summary(fr24_id: str) -> Optional[Dict]:
    if not fr24_id: return None
    if (c := SUMMARY_CACHE.get(fr24_id)): return c
    try:
        r = session_with_headers().get(
            f"https://fr24api.flightradar24.com/api/historic/summary?fr24_id={fr24_id}", timeout=10
        )
        if r.ok:
            obj = r.json(); SUMMARY_CACHE.set(fr24_id, obj); return obj
    except Exception: pass
    return None

def get_events(fr24_id: str) -> Optional[Dict]:
    if not fr24_id: return None
    if (c := EVENTS_CACHE.get(fr24_id)): return c
    try:
        r = session_with_headers().get(
            f"https://fr24api.flightradar24.com/api/historic/flight-events/full?fr24_id={fr24_id}", timeout=10
        )
        if r.ok:
            obj = r.json(); EVENTS_CACHE.set(fr24_id, obj); return obj
    except Exception: pass
    return None

# ----- Row normalization -----
def base_row_from_full(f: Dict[str, Any]) -> Dict[str, Any]:
    callsign = (f.get("callsign") or f.get("flight") or "").strip().upper()
    tail     = (f.get("reg") or "").strip().upper()
    ac_type  = (f.get("type") or "").strip().upper()
    operating= (f.get("operating_as") or "").strip().upper()
    painted  = (f.get("painted_as") or "").strip().upper()
    airline_nm = get_airline_name(operating)

    orig_iata, orig_icao = (f.get("orig_iata") or "").upper(), (f.get("orig_icao") or "").upper()
    dest_iata, dest_icao = (f.get("dest_iata") or "").upper(), (f.get("dest_icao") or "").upper()

    fr24_id  = (f.get("fr24_id") or f.get("id") or f.get("frId") or f.get("flight_id") or "")
    lat, lon = f.get("lat"), f.get("lon")
    dist_nm  = round(haversine_nm(ATL_LAT, ATL_LON, float(lat), float(lon)), 2) if isinstance(lat,(int,float)) and isinstance(lon,(int,float)) else None

    origin_code = normalize_airport_code(orig_iata, orig_icao)
    dest_code   = normalize_airport_code(dest_iata, dest_icao)

    return {
        "fr24_id": fr24_id or None,
        "callsign": callsign or "N/A",
        "tail": tail or "N/A",
        "airline": airline_nm or "N/A",
        "airline_code": operating or "",
        "painted_as": painted or "",
        "type": ac_type or "N/A",
        "origin": {"code": origin_code, "name": get_airport_name(origin_code)},
        "destination": {"code": dest_code, "name": get_airport_name(dest_code)},
        "origin_icao": orig_icao, "destination_icao": dest_icao,
        "eta": f.get("eta"),
        "alt": f.get("alt") if isinstance(f.get("alt"), (int, float)) else None,
        "gspeed": f.get("gspeed") if isinstance(f.get("gspeed"), (int, float)) else None,
        "vspeed": f.get("vspeed") if isinstance(f.get("vspeed"), (int, float)) else None,
        "lat": lat, "lon": lon, "dist_nm": dist_nm,
        "source": f.get("source"), "timestamp": f.get("timestamp"),
        "on_ground_raw": f.get("on_ground") or f.get("ground") or f.get("onGround")
    }

# ----- Uniqueness / mismatch -----
MIL_TYPE_PREFIXES = ("C130","C-130","C17","C-17","C5","KC","P8","P-8","P3","E3","E4B","K35","C30J")
MIL_AIRLINE_CODES = {"LYC","L2"}
SPECIAL_WIDEBODY  = {"B748","A388"}

def livery_mismatch(r: Dict[str, Any]) -> bool:
    p = (r.get("painted_as") or "").upper()
    o = (r.get("airline_code") or "").upper()
    return bool(p and o and p != o)

def is_unique(r: Dict[str, Any]) -> bool:
    if (r.get("tail") or "") in KNOWN_TAILS: return True
    if (r.get("type") or "") in SPECIAL_WIDEBODY: return True
    if any(x for x in MIL_TYPE_PREFIXES if x in (r.get("type") or "")): return True
    if (r.get("airline_code") or "") in MIL_AIRLINE_CODES: return True
    if livery_mismatch(r): return True
    prefix = (r.get("callsign") or "")[:3]
    if prefix and prefix not in ALLOWED_PREFIXES: return True
    return False

def is_to_or_from_atl(r: Dict[str, Any]) -> bool:
    return is_atl(((r.get("origin") or {}).get("code") or "")) or is_atl(((r.get("destination") or {}).get("code") or ""))

# ----- Ground detection -----
def derive_on_ground(r: Dict[str, Any]) -> Tuple[bool,str]:
    og = r.get("on_ground_raw")
    if isinstance(og,(int,bool)) and (og==1 or og is True): return True,"raw-flag"
    fr24_id = r.get("fr24_id") or ""
    d = r.get("dist_nm")
    if fr24_id and isinstance(d,(int,float)) and d <= 3.0:
        ev = get_events(fr24_id); now = datetime.now(timezone.utc)
        if isinstance(ev,dict):
            arr = ev.get("data")
            if isinstance(arr,list) and arr:
                events = arr[0].get("events") or []
                landed_ts = gate_ts = None
                for e in events:
                    et = (e.get("type") or "").lower()
                    ts = parse_iso(e.get("timestamp"))
                    if et == "landed": landed_ts = ts
                    elif et == "gate_arrival": gate_ts = ts
                if landed_ts and (now - landed_ts).total_seconds() <= TAXI_LANDED_WINDOW_MIN*60:
                    if not gate_ts or (now - gate_ts).total_seconds() <= TAXI_GATE_RECENT_MIN*60:
                        return True,"events"
    alt, gs, vs = r.get("alt"), r.get("gspeed"), r.get("vspeed")
    near   = isinstance(d,(int,float)) and d <= ON_GROUND_RADIUS_NM
    slow   = (gs is None) or (isinstance(gs,(int,float)) and gs < GS_GROUND_MAX)
    vzero  = (vs is None) or (isinstance(vs,(int,float)) and abs(vs) <= VS_GROUND_ABS_MAX)
    lowalt = (alt is None) or (isinstance(alt,(int,float)) and alt <= (ATL_ELEV_FT + ALT_GROUND_BUFFER_FT))
    if near and slow and vzero and lowalt: return True,"heuristic"
    return False,""

GROUND_TRACKER: Dict[str, Dict[str, Any]] = {}
def tracker_update_and_is_ground(r: Dict[str, Any]) -> Tuple[bool,str]:
    fr24_id = r.get("fr24_id") or ""
    if not fr24_id: return False,""
    d, alt, gs, vs = r.get("dist_nm"), r.get("alt"), r.get("gspeed"), r.get("vspeed")
    if not (isinstance(d,(int,float)) and d <= STABLE_DIST_NM):
        GROUND_TRACKER.pop(fr24_id, None); return False,""
    if vs is not None and abs(vs) > MAX_VS_FOR_GROUND: GROUND_TRACKER.pop(fr24_id, None); return False,""
    if gs is not None and gs > MAX_GS_TAXI: return False,""
    now = _now()
    entry = GROUND_TRACKER.get(fr24_id)
    if entry is None:
        GROUND_TRACKER[fr24_id] = {"last": (now, alt, gs, vs, d), "stable_count": 0, "first_ts": now}
        return False,""
    last_ts, last_alt, last_gs, last_vs, last_d = entry["last"]
    if now - last_ts < POLL_MIN_SEP_SEC: return False,""
    alt_ok = (last_alt is None or alt is None or abs((alt or 0)-(last_alt or 0)) <= MAX_ALT_DELTA)
    gs_ok  = (gs is None or last_gs is None or abs(gs-last_gs) <= 5)
    vs_ok  = (vs is None or last_vs is None or abs(vs-last_vs) <= 50)
    d_ok   = (d is None  or last_d is None  or abs(d-last_d) <= 0.2)
    entry["last"] = (now, alt, gs, vs, d)
    if alt_ok and gs_ok and vs_ok and d_ok: entry["stable_count"] += 1
    if (now - entry["first_ts"] <= TRACK_WINDOW_SEC) and entry["stable_count"] >= 2: return True,"tracker"
    return False,""

# ----- Arrivals filter -----
def arriving_within_25nm(r: Dict[str, Any]) -> bool:
    dest_code = ((r.get("destination") or {}).get("code") or "")
    if not is_atl(dest_code): return False
    d = r.get("dist_nm")
    if not (isinstance(d,(int,float)) and d <= ARRIVE_RADIUS_NM): return False
    alt = r.get("alt")
    if isinstance(alt,(int,float)) and alt < ARRIVAL_MIN_ALT_FT: return False
    return is_unique(r) if ARRIVALS_REQUIRE_UNIQUE else True

# ----- Routes -----
@app.route("/")
def index(): return render_template("index.html")

@app.route("/flights")
def flights():
    if not API_KEY:
        return jsonify({"error": "Server missing API key (set SKYSPOT_API_KEY)"}), 500

    full1, err1 = fr24_fetch_live_full(FETCH_BOUNDS_N_S_W_E)
    if err1: return jsonify({"error": err1}), 502
    rows = [base_row_from_full(f) for f in full1]

    def rows_have_atl(rs: List[Dict[str, Any]]) -> bool:
        return any(is_to_or_from_atl(r) for r in rs)

    atl_rows = [r for r in rows if is_to_or_from_atl(r)]

    if ATL_FALLBACK_ENABLED and not rows_have_atl(rows):
        full2, _ = fr24_fetch_live_full(FETCH_BOUNDS_N_S_W_E, extra_params={"airports": "both:KATL", "limit": LIVE_LIMIT})
        if full2:
            rows2 = [base_row_from_full(f) for f in full2]
            seen = {r.get("fr24_id") for r in rows}
            rows.extend([r for r in rows2 if r.get("fr24_id") not in seen])
            atl_rows = [r for r in rows if is_to_or_from_atl(r)]

    # Augment nearby flights (≤120 NM) missing ATL via summary
    probe = [r for r in rows if isinstance(r.get("dist_nm"),(int,float)) and r["dist_nm"] <= 120.0 and r.get("fr24_id") and not is_to_or_from_atl(r)]
    atl_by_summary: List[Dict[str, Any]] = []
    for r in probe:
        s = get_summary(r["fr24_id"]) or {}
        s0 = (s.get("data") or [{}])[0]
        d_iata = ((s0.get("destination") or {}).get("iata") or "").upper()
        d_icao = ((s0.get("destination") or {}).get("icao") or "").upper()
        o_iata = ((s0.get("origin")      or {}).get("iata") or "").upper()
        o_icao = ((s0.get("origin")      or {}).get("icao") or "").upper()
        dest = d_iata or d_icao;  orig = o_iata or o_icao
        if dest == ATL_ICAO: dest = ATL
        if orig == ATL_ICAO: orig = ATL
        if dest == ATL or orig == ATL:
            r2 = dict(r)
            if dest == ATL: r2["destination"] = {"code": ATL, "name": get_airport_name(ATL)}
            if orig == ATL: r2["origin"] = {"code": ATL, "name": get_airport_name(ATL)}
            atl_by_summary.append(r2)
    if atl_by_summary:
        seen = {r.get("fr24_id") for r in rows}
        rows.extend([r for r in atl_by_summary if r.get("fr24_id") not in seen])
        atl_rows = [r for r in rows if is_to_or_from_atl(r)]

    # ----- Buckets -----
    arriving = [r for r in atl_rows if arriving_within_25nm(r) and (r.get("airline_code") or "") not in ARRIVING_HIDE_CODES]

    # On Ground (≤ 0.8 NM for display)
    on_ground_rows: List[Dict[str, Any]] = []
    for r in rows:
        dnm = r.get("dist_nm")
        if not (isinstance(dnm,(int,float)) and dnm <= GROUND_UI_RADIUS_NM):  # display limit
            continue
        if (r.get("airline_code") or "") in ON_GROUND_HIDE_CODES:
            continue
        dest_code = ((r.get("destination") or {}).get("code") or "")
        orig_code = ((r.get("origin") or {}).get("code") or "")
        atl_related = is_atl(dest_code) or is_atl(orig_code) or (not dest_code and not orig_code)
        if not atl_related: continue
        if ONLY_UNIQUE_ON_GROUND and not is_unique(r): continue
        isg, reason = derive_on_ground(r)
        if not isg:
            isg2, reason2 = tracker_update_and_is_ground(r)
            if isg2: isg, reason = True, reason2
        if isg:
            rr = dict(r); rr["on_ground_reason"] = reason  # kept in payload; not shown in UI
            on_ground_rows.append(rr)

    # Livery mismatches: unrestricted by airline code
    on_ground_ids = {r.get("fr24_id") for r in on_ground_rows if r.get("fr24_id")}
    mismatches: List[Dict[str, Any]] = []
    for r in rows:
        if not livery_mismatch(r): continue
        dest_code = ((r.get("destination") or {}).get("code") or "")
        if is_atl(dest_code) or (r.get("fr24_id") in on_ground_ids):
            mismatches.append(dict(r, mismatch=True))

    meta = {
        "received": len(rows),
        "on_ground": len(on_ground_rows),
        "arriving": len(arriving),
        "mismatches": len(mismatches),
    }

    return jsonify({"meta": meta, "buckets": {"on_ground": on_ground_rows, "arriving": arriving, "mismatches": mismatches}})

# ----- Debug endpoint (use this to see the full JSON for a flight) -----
@app.route("/debug")
def debug():
    fr24_id = request.args.get("fr24_id", "")
    if not fr24_id: return jsonify({"error": "Missing fr24_id"}), 400
    s = session_with_headers()
    live_url = "https://fr24api.flightradar24.com/api/live/flight-positions/full"
    r = s.get(live_url, params={"bounds": FETCH_BOUNDS_N_S_W_E, "limit": LIVE_LIMIT}, timeout=10)
    match = None
    if r.ok:
        for f in (r.json().get("data") or []):
            fid = f.get("fr24_id") or f.get("id")
            if fid == fr24_id: match = f; break
    summary = get_summary(fr24_id) or {}
    events  = get_events(fr24_id)  or {}
    row_norm = base_row_from_full(match or {})
    isg, reason = derive_on_ground(row_norm)
    if not isg:
        isg2, reason2 = tracker_update_and_is_ground(row_norm)
        if isg2: isg, reason = True, reason2
    return jsonify({
        "live_full_raw": match,
        "normalized": row_norm,
        "summary_raw": summary,
        "events_raw": events,
        "derived_on_ground": {"value": isg, "reason": reason}
    })

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT","5000")), debug=True)