"""
Genera las líneas de bus AMB y de FGC a partir del GTFS completo de T-mobilitat.

Salida:
  docs/amb/index.json            lista de líneas (id, número, nombre, colores)
  docs/amb/lines/<ROUTE_ID>.json recorridos por tipo de día (1 lab, 2 sáb, 3 dom/fest)
                                 + "patterns": paradas por stop_sequence de cada patrón
                                   de viaje, para colocar los buses del tiempo real
                                   (trip_id "AMB_195.27.1.3.1" -> patrón "AMB_195.27.1.3")

Uso:  python scripts/build_amb.py              (descarga el ZIP de T-mobilitat)
      python scripts/build_amb.py gtfs.zip     (o una carpeta ya descomprimida)
"""
import csv
import io
import json
import os
import re
import sys
import tempfile
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(__file__))
from build import rdp, parse_d  # noqa: E402

OUT = os.path.join(os.path.dirname(__file__), "..", "docs", "amb")
URL = os.environ.get("TMOB_GTFS_URL") or "https://t-mobilitat.cat/opendata/static/download/WBL/"
OPS = {"AMB_": "AMB", "FGC_": "FGC"}  # prefijo de los IDs -> operador


def op_of(x):
    return next((v for k, v in OPS.items() if x.startswith(k)), None)


class Src:
    """Lee los .txt de un ZIP o de una carpeta."""

    def __init__(self, path):
        self.dir = path if os.path.isdir(path) else None
        self.z = None if self.dir else zipfile.ZipFile(path)

    def rows(self, name):
        if self.dir:
            p = os.path.join(self.dir, name)
            if not os.path.exists(p):
                return
            with open(p, encoding="utf-8-sig", newline="") as f:
                yield from csv.DictReader(f)
        else:
            names = {os.path.basename(n): n for n in self.z.namelist()}
            if name not in names:
                return
            with self.z.open(names[name]) as f:
                yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


def get_src():
    if len(sys.argv) > 1:
        return Src(sys.argv[1])
    tmp = os.path.join(tempfile.gettempdir(), "tmob_gtfs.zip")
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0 (tmb-recorridos)"})
    with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
    print("ZIP descargado:", os.path.getsize(tmp) // (1 << 20), "MB")
    return Src(tmp)


def main():
    src = get_src()

    # ---------- líneas AMB ----------
    routes = {}
    for r in src.rows("routes.txt"):
        if op_of(r["route_id"]):
            routes[r["route_id"]] = {
                "id": r["route_id"],
                "op": op_of(r["route_id"]),
                "name": (r.get("route_short_name") or r["route_id"].split("_", 1)[1]).strip(),
                "long": (r.get("route_long_name") or "").strip(),
                "color": "#" + ((r.get("route_color") or "").strip() or ("ffaa00" if op_of(r["route_id"]) == "AMB" else "0A57A3")),
                "text": "#" + ((r.get("route_text_color") or "ffffff").strip() or "ffffff"),
            }
    print(len(routes), "líneas AMB/FGC")

    trips = {t["trip_id"]: t for t in src.rows("trips.txt") if t["route_id"] in routes}
    services = {t["service_id"] for t in trips.values()}

    # ---------- calendario (solo servicios AMB) ----------
    cal = {r["service_id"]: r for r in src.rows("calendar.txt") if r["service_id"] in services}
    extra = defaultdict(dict)
    for r in src.rows("calendar_dates.txt"):
        if r["service_id"] in services:
            extra[parse_d(r["date"])][r["service_id"]] = int(r["exception_type"])
    wd = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

    def active(d):
        s = set()
        for sid, r in cal.items():
            if parse_d(r["start_date"]) <= d <= parse_d(r["end_date"]) and r[wd[d.weekday()]] == "1":
                s.add(sid)
        for sid, t in extra.get(d, {}).items():
            if t == 1:
                s.add(sid)
            elif t == 2:
                s.discard(sid)
        return s

    by_service = Counter(t["service_id"] for t in trips.values())
    cand = [date.today() + timedelta(days=i) for i in range(21)]

    def n_trips(d):
        return sum(by_service[s] for s in active(d))

    lab = [d for d in cand if d.weekday() in (1, 2, 3)]
    pick = {
        "1": max(lab, key=n_trips) if lab else None,
        "2": next((d for d in cand if d.weekday() == 5 and n_trips(d)), None),
        "3": next((d for d in cand if d.weekday() == 6 and n_trips(d)), None),
    }
    act = {k: (active(d) if d else set()) for k, d in pick.items()}
    print("Fechas usadas:", {k: str(d) for k, d in pick.items()})

    # ---------- paradas de cada viaje ----------
    seq = defaultdict(list)
    for r in src.rows("stop_times.txt"):
        if r["trip_id"] in trips:
            seq[r["trip_id"]].append((int(r["stop_sequence"]), r["stop_id"]))
    for v in seq.values():
        v.sort()

    used = {s for v in seq.values() for _, s in v}
    allst = {r["stop_id"]: r for r in src.rows("stops.txt") if op_of(r["stop_id"])}
    stops = {k: r for k, r in allst.items() if k in used}
    # FGC: los andenes se agrupan en su estación (parent_station)
    for k, r in stops.items():
        par = (r.get("parent_station") or "").strip()
        if k.startswith("FGC_") and par in allst:
            r["_code"] = par.split("_", 1)[1]
            r["stop_name"] = allst[par]["stop_name"] or r["stop_name"]

    def code(sid):
        if sid.startswith("FGC_"):
            return stops.get(sid, {}).get("_code") or sid.split("_", 1)[1]
        c = (stops.get(sid, {}).get("stop_code") or "").strip()
        return c or re.sub(r"\D", "", sid).lstrip("0") or sid

    # ---------- patrones de viaje (para el tiempo real) ----------
    # sentido: en FGC todos los viajes vienen con direction_id 0, así que se deduce
    # comparando el orden de las estaciones con el recorrido más habitual de la línea
    ref = {}
    cnt_r = defaultdict(Counter)
    for tid, v in seq.items():
        if trips[tid]["route_id"].startswith("FGC_"):
            cnt_r[trips[tid]["route_id"]][tuple(code(x) for _, x in v)] += 1
    for rid, c in cnt_r.items():
        ref[rid] = {cd: i for i, cd in enumerate(c.most_common(1)[0][0])}

    def dir_of(tid):
        t = trips[tid]
        if t["route_id"] not in ref:
            return t.get("direction_id") or "0"
        r = ref[t["route_id"]]
        ix = [r[code(x)] for _, x in seq[tid] if code(x) in r]
        return "1" if len(ix) > 1 and ix[-1] < ix[0] else "0"

    soon = set()
    for i in range(-1, 9):  # viajes de ayer (madrugada) y de los próximos días (la tarea se ejecuta lunes y jueves)
        soon |= active(date.today() + timedelta(days=i))
    pat_trips = defaultdict(list)
    trip_map = defaultdict(dict)  # route -> trip_id -> patrón (solo FGC)
    fgc_keys = {}
    for tid in seq:
        t = trips[tid]
        if t["route_id"].startswith("AMB_"):
            pat_trips[tid.rsplit(".", 1)[0]].append(tid)
        else:
            sig = (t["route_id"], tuple(seq[tid]))
            if sig not in fgc_keys:
                fgc_keys[sig] = t["route_id"] + "#" + str(len(fgc_keys))
            key = fgc_keys[sig]
            pat_trips[key].append(tid)
            if t["service_id"] in soon:
                trip_map[t["route_id"]][tid] = key

    patterns = defaultdict(dict)  # route -> key -> {d,h,q:[seq],c:[code]}
    for key, tids in pat_trips.items():
        t0 = trips[tids[0]]
        bysq = defaultdict(Counter)
        for tid in tids:
            for q, s in seq[tid]:
                bysq[q][s] += 1
        qs = sorted(bysq)
        patterns[t0["route_id"]][key] = {
            "d": dir_of(tids[0]),
            "h": t0.get("trip_headsign", ""),
            "q": qs,
            "c": [code(bysq[q].most_common(1)[0][0]) for q in qs],
        }

    # ---------- trazados ----------
    need = {t.get("shape_id") for t in trips.values() if t.get("shape_id")}
    shp = defaultdict(list)
    for r in src.rows("shapes.txt"):
        if r["shape_id"] in need:
            shp[r["shape_id"]].append((int(r["shape_pt_sequence"]), float(r["shape_pt_lat"]), float(r["shape_pt_lon"])))

    # ---------- recorrido más habitual por línea, día y sentido ----------
    out = {rid: {**info, "days": {}, "stops": {}, "patterns": patterns.get(rid, {})} for rid, info in routes.items()}
    for rid, m in trip_map.items():
        out[rid]["trips"] = m
        used_keys = set(m.values())
        out[rid]["patterns"] = {k: v for k, v in out[rid]["patterns"].items() if k in used_keys}
    for daytype, svc in act.items():
        groups = defaultdict(list)
        for tid, t in trips.items():
            if t["service_id"] in svc and tid in seq:
                groups[(t["route_id"], dir_of(tid))].append(tid)
        for (rid, direction), tids in sorted(groups.items()):
            cnt = Counter(tuple(s for _, s in seq[t]) for t in tids)
            pat, n = cnt.most_common(1)[0]
            sample = trips[next(t for t in tids if tuple(s for _, s in seq[t]) == pat)]
            sid = sample.get("shape_id")
            if sid and shp.get(sid):
                pts = [(round(la, 5), round(lo, 5)) for _, la, lo in sorted(shp[sid])]
            else:
                pts = [(round(float(stops[s]["stop_lat"]), 5), round(float(stops[s]["stop_lon"]), 5)) for s in pat if s in stops]
            out[rid]["days"].setdefault(daytype, []).append({
                "direction": direction,
                "headsign": sample.get("trip_headsign", ""),
                "trips": n,
                "stops": [[code(s), stops[s]["stop_name"], round(float(stops[s]["stop_lat"]), 6),
                           round(float(stops[s]["stop_lon"]), 6)] for s in pat if s in stops],
                "shape": [list(x) for x in rdp(pts)],
            })

    # tabla de paradas usadas por los patrones (código -> nombre, lat, lon)
    for rid, data in out.items():
        codes = {c for p in data["patterns"].values() for c in p["c"]}
        for sid, r in stops.items():
            c = code(sid)
            if c in codes and c not in data["stops"] and sid.startswith(rid.split("_")[0] + "_"):
                data["stops"][c] = [r["stop_name"], round(float(r["stop_lat"]), 6), round(float(r["stop_lon"]), 6)]

    os.makedirs(os.path.join(OUT, "lines"), exist_ok=True)
    gen = datetime.now().strftime("%Y-%m-%d %H:%M")
    index = []
    for rid, data in out.items():
        if not data["days"] and not data["patterns"]:
            continue
        data["generated"] = gen
        with open(os.path.join(OUT, "lines", rid + ".json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        index.append({k: data[k] for k in ("id", "op", "name", "long", "color", "text")})

    def sk(x):
        m = re.match(r"([A-Za-z]*)(\d*)", x["name"])
        return (x["op"], m.group(1), int(m.group(2) or 0), x["name"])

    index.sort(key=sk)
    with open(os.path.join(OUT, "index.json"), "w", encoding="utf-8") as f:
        json.dump({"generated": gen, "dates": {k: str(d) if d else None for k, d in pick.items()},
                   "lines": index}, f, ensure_ascii=False, separators=(",", ":"))
    print(len(index), "líneas AMB/FGC generadas")


if __name__ == "__main__":
    main()
