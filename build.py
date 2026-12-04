"""
Genera los recorridos de cada línea de bus de TMB por tipo de día
(1 = laborable, 2 = sábado, 3 = domingo/festivo) a partir del GTFS oficial.

Salida: docs/lines/<LINEA>.json  y  docs/index.json
Uso:    TMB_APP_ID=... TMB_APP_KEY=... python scripts/build.py
        (o  python scripts/build.py ruta/al/gtfs.zip  para probar en local)
"""
import csv
import io
import json
import os
import re
import sys
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

OUT = os.path.join(os.path.dirname(__file__), "..", "docs")
GTFS_URL = "https://api.tmb.cat/v1/static/datasets/gtfs.zip"


def load_zip():
    if len(sys.argv) > 1:
        return zipfile.ZipFile(sys.argv[1])
    url = f"{GTFS_URL}?app_id={os.environ['TMB_APP_ID']}&app_key={os.environ['TMB_APP_KEY']}"
    with urllib.request.urlopen(url, timeout=300) as r:
        return zipfile.ZipFile(io.BytesIO(r.read()))


def rows(z, name):
    if name not in z.namelist():
        return
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def parse_d(s):
    return datetime.strptime(s.strip(), "%Y%m%d").date()


def stop_code(stop):
    """Código de parada que usa TMB en tiempo real (p. ej. '1265')."""
    c = (stop.get("stop_code") or "").strip()
    if c:
        return c
    sid = stop["stop_id"].strip()
    last = re.split(r"[:.\-_]", sid)[-1]
    return re.sub(r"\D", "", last) or sid


def rdp(pts, eps=0.00003):
    """Simplifica un trazado (Ramer-Douglas-Peucker) para que pese poco."""
    if len(pts) < 3:
        return pts
    (ay, ax), (by, bx) = pts[0], pts[-1]
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    best, idx = -1, 0
    for i in range(1, len(pts) - 1):
        py, px = pts[i]
        if l2 == 0:
            d = (px - ax) ** 2 + (py - ay) ** 2
        else:
            t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / l2))
            d = (px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2
        if d > best:
            best, idx = d, i
    if best ** 0.5 <= eps:
        return [pts[0], pts[-1]]
    return rdp(pts[: idx + 1], eps)[:-1] + rdp(pts[idx:], eps)


def main():
    z = load_zip()

    # ---------- calendario: qué servicios circulan cada día ----------
    cal = {r["service_id"]: r for r in rows(z, "calendar.txt")}
    extra = defaultdict(dict)  # fecha -> {service_id: 1 añadir / 2 quitar}
    for r in rows(z, "calendar_dates.txt"):
        extra[parse_d(r["date"])][r["service_id"]] = int(r["exception_type"])
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

    def active(d):
        s = set()
        for sid, r in cal.items():
            if parse_d(r["start_date"]) <= d <= parse_d(r["end_date"]) and r[days[d.weekday()]] == "1":
                s.add(sid)
        for sid, t in extra.get(d, {}).items():
            if t == 1:
                s.add(sid)
            elif t == 2:
                s.discard(sid)
        return s

    # ---------- líneas de bus ----------
    routes = {}
    for r in rows(z, "routes.txt"):
        rt = int(r.get("route_type") or 3)
        if rt == 3 or 700 <= rt < 800:
            routes[r["route_id"]] = (r.get("route_short_name") or r["route_id"]).strip()

    trips = [t for t in rows(z, "trips.txt") if t["route_id"] in routes]
    trips_by_service = defaultdict(int)
    for t in trips:
        trips_by_service[t["service_id"]] += 1

    # ---------- fecha representativa de cada tipo de día ----------
    today = date.today()
    cand = [today + timedelta(days=i) for i in range(21)]

    def n_trips(d):
        return sum(trips_by_service[s] for s in active(d))

    lab = [d for d in cand if d.weekday() in (1, 2, 3)]  # martes a jueves
    pick = {
        "1": max(lab, key=n_trips) if lab else None,  # evita festivos entre semana
        "2": next((d for d in cand if d.weekday() == 5 and n_trips(d)), None),
        "3": next((d for d in cand if d.weekday() == 6 and n_trips(d)), None),
    }
    act = {k: (active(d) if d else set()) for k, d in pick.items()}
    print("Fechas usadas:", {k: str(d) for k, d in pick.items()})

    wanted = {t["trip_id"]: t for t in trips if any(t["service_id"] in a for a in act.values())}

    # ---------- paradas de cada viaje ----------
    seq = defaultdict(list)
    for r in rows(z, "stop_times.txt"):
        if r["trip_id"] in wanted:
            seq[r["trip_id"]].append((int(r["stop_sequence"]), r["stop_id"]))
    pattern = {tid: tuple(s for _, s in sorted(v)) for tid, v in seq.items()}

    stops = {r["stop_id"]: r for r in rows(z, "stops.txt")}

    # ---------- trazados ----------
    need_shapes = {t.get("shape_id") for t in wanted.values() if t.get("shape_id")}
    shp = defaultdict(list)
    for r in rows(z, "shapes.txt"):
        if r["shape_id"] in need_shapes:
            shp[r["shape_id"]].append((int(r["shape_pt_sequence"]), float(r["shape_pt_lat"]), float(r["shape_pt_lon"])))

    # ---------- elegir el recorrido más habitual por línea, día y sentido ----------
    out = defaultdict(lambda: {"days": {}})
    for daytype, services in act.items():
        groups = defaultdict(list)  # (linea, sentido) -> viajes
        for tid, t in wanted.items():
            if t["service_id"] in services and tid in pattern:
                groups[(routes[t["route_id"]], t.get("direction_id") or "0")].append(t)
        for (line, direction), ts in sorted(groups.items()):
            cnt = Counter(pattern[t["trip_id"]] for t in ts)
            pat, n = cnt.most_common(1)[0]
            sample = next(t for t in ts if pattern[t["trip_id"]] == pat)
            sid = sample.get("shape_id")
            if sid and shp.get(sid):
                pts = [(round(la, 5), round(lo, 5)) for _, la, lo in sorted(shp[sid])]
            else:
                pts = [(round(float(stops[s]["stop_lat"]), 5), round(float(stops[s]["stop_lon"]), 5)) for s in pat if s in stops]
            st = []
            for s in pat:
                if s in stops:
                    p = stops[s]
                    st.append([stop_code(p), p.get("stop_name", ""), round(float(p["stop_lat"]), 6), round(float(p["stop_lon"]), 6)])
            out[line]["days"].setdefault(daytype, []).append({
                "direction": direction,
                "headsign": sample.get("trip_headsign", ""),
                "trips": n,
                "stops": st,
                "shape": [list(x) for x in rdp(pts)],
            })

    os.makedirs(os.path.join(OUT, "lines"), exist_ok=True)
    gen = datetime.now().strftime("%Y-%m-%d %H:%M")
    for line, data in out.items():
        data["line"] = line
        data["generated"] = gen
        data["dates"] = {k: str(d) if d else None for k, d in pick.items()}
        safe = re.sub(r"[^\w-]", "_", line)
        with open(os.path.join(OUT, "lines", safe + ".json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(OUT, "index.json"), "w", encoding="utf-8") as f:
        json.dump({"generated": gen, "dates": {k: str(d) if d else None for k, d in pick.items()},
                   "lines": sorted(out.keys())}, f, ensure_ascii=False)
    open(os.path.join(OUT, ".nojekyll"), "w").close()
    print(f"{len(out)} líneas generadas")


if __name__ == "__main__":
    main()
