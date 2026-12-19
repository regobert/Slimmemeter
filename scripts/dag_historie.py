"""Haalt oudere verbruiksgegevens per dag op bij de Slimmemeterportal en bewaart ze compact in dag_historie.js.

Eenmalige (en hervatbare) taak via .github/workflows/dag-historie.yml. Per dag wordt opgeslagen:
  ah, al, rh, rl : verbruik/teruglevering normaal (hoog) en dal (laag) in kWh
  a, r, g        : verbruik, teruglevering (kWh) en gas (m3) per uur (index = beginuur 0..23)
  t              : buitentemperatuur per uur (Open-Meteo, Hengelo), tg = daggemiddelde
  s              : sluimerverbruik in watt (gemiddelde van de 4 laagste kwartieren tussen 01:00 en 05:00)
Alleen volledige maanden (elke dag stroom en gas compleet) worden bewaard; voor de rest blijft het dashboard de
maandtotalen uit historie_data.js gebruiken. Logs zijn openbaar: er worden alleen aantallen dagen gelogd, geen verbruik.
"""
import json
import os
import sys
import time
import calendar
from datetime import date, timedelta
from pathlib import Path

import requests

BASE_URL = "https://app.slimmemeterportal.nl/userapi/v1"
LAT, LON = 52.2658, 6.7931
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "dag_historie.js"
PREFIX = "window.DAG_HISTORIE = "
MAX_MINUTEN = float(os.getenv("MAX_MINUTEN", "320"))   # ruim binnen de 6 uur van GitHub Actions stoppen
STOP_NA_LEGE_DAGEN = int(os.getenv("STOP_NA_LEGE_DAGEN", "62"))


def num(v):
    if v is None or v == "":
        return 0.0
    try:
        return float(str(v).replace(".", "").replace(",", ".")) if isinstance(v, str) else float(v)
    except ValueError:
        return 0.0


def uur_van_einde(t):
    hm = str(t or "").split(" ")[1] if " " in str(t or "") else ""
    if len(hm) < 5:
        return None, None
    mins = int(hm[:2]) * 60 + int(hm[3:5])
    m = 1440 if mins == 0 else mins
    return min(23, (m - 1) // 60), mins


def lees(pad, prefix):
    if not pad.exists():
        return {}
    tekst = pad.read_text(encoding="utf-8").strip()
    if tekst.startswith(prefix):
        tekst = tekst[len(prefix):]
    return json.loads(tekst.rstrip(";"))


def schrijf(data):
    geordend = {k: data[k] for k in sorted(data)}
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("// Verbruik per dag van vóór de dagelijkse meterdata (Slimmemeterportal), compact; zie scripts/dag_historie.py\n")
        f.write(PREFIX)
        json.dump(geordend, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")


def r2(x):
    return round(x, 3)


def verwerk_dag(elek, gas):
    d = {"ah": 0.0, "al": 0.0, "rh": 0.0, "rl": 0.0, "a": [0.0] * 24, "r": [0.0] * 24, "g": [0.0] * 24}
    nacht = []
    for row in elek:
        h, mins = uur_van_einde(row.get("time"))
        if h is None:
            continue
        ah, al = num(row.get("delivery_high")), num(row.get("delivery_low"))
        rh, rl = num(row.get("returned_delivery_high")), num(row.get("returned_delivery_low"))
        d["ah"] += ah; d["al"] += al; d["rh"] += rh; d["rl"] += rl
        d["a"][h] += ah + al; d["r"][h] += rh + rl
        if 60 < mins <= 300:
            nacht.append(ah + al)
    for row in gas:
        h, _ = uur_van_einde(row.get("time"))
        if h is not None:
            d["g"][h] += num(row.get("delivery"))
    for k in ("ah", "al", "rh", "rl"):
        d[k] = r2(d[k])
    for k in ("a", "r", "g"):
        d[k] = [r2(x) for x in d[k]]
    if len(nacht) >= 8:
        low = sorted(nacht)[:4]
        d["s"] = round(sum(low) / 4 * 4 * 1000)
    return d


def temperaturen(dagen):
    """Uurtemperaturen Hengelo voor de opgehaalde dagen, per jaar opgevraagd."""
    per_jaar = {}
    for k in dagen:
        per_jaar.setdefault(k[:4], []).append(k)
    uit = {}
    for jaar, ks in sorted(per_jaar.items()):
        ks.sort()
        try:
            js = requests.get("https://archive-api.open-meteo.com/v1/archive", timeout=60, params={
                "latitude": LAT, "longitude": LON, "start_date": ks[0], "end_date": ks[-1],
                "hourly": "temperature_2m", "timezone": "Europe/Amsterdam"}).json()
        except Exception as e:
            print(f"  Temperatuur {jaar} niet beschikbaar: {e}")
            continue
        for t, v in zip(js.get("hourly", {}).get("time", []), js.get("hourly", {}).get("temperature_2m", [])):
            uit.setdefault(t[:10], [None] * 24)[int(t[11:13])] = None if v is None else round(v, 1)
    return uit


def main():
    start = time.time()
    key = (os.getenv("SMP_API_KEY") or "").strip()
    if key.upper().startswith("SMP_API_KEY="):
        key = key.split("=", 1)[1].strip()
    key = key.strip('"').strip("'")
    if not key:
        sys.exit("SMP_API_KEY ontbreekt.")
    headers = {"API-Key": key, "Accept": "application/json"}

    meter = lees(ROOT / "alle_data.js", "window.ENERGIE_DATA = ")
    eerste_meterdag = min(meter) if meter else date.today().isoformat()
    tot = date.fromisoformat(os.getenv("TOT")) if os.getenv("TOT") else date.fromisoformat(eerste_meterdag) - timedelta(days=1)
    van = date.fromisoformat(os.getenv("VAN") or "2016-01-01")
    hist = lees(OUT, PREFIX)
    print(f"Ophalen van {van} t/m {tot}; al aanwezig: {len(hist)} dagen")

    r = requests.get(f"{BASE_URL}/connections", headers=headers, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Aansluitingen niet op te halen ({r.status_code}).")
    conns = r.json()
    soorten = {}
    for c in conns:
        soorten.setdefault(c.get("connection_type"), []).append(c.get("meter_identifier"))
    print("Aansluitingen:", ", ".join(f"{k} ({len(v)})" for k, v in soorten.items()))

    def ophalen(soort, d):
        for meter_id in soorten.get(soort, []):
            resp = requests.get(f"{BASE_URL}/connections/{meter_id}/usage/{d.strftime('%d-%m-%Y')}", headers=headers, timeout=30)
            time.sleep(1.1)
            if resp.status_code == 200:
                u = resp.json().get("usages", [])
                if u:
                    return u
        return []

    # per maand, van nieuw naar oud; stoppen na een lange reeks lege dagen (begin van de gegevens)
    nieuw = {}
    lege_reeks = 0
    maand_eind = tot
    klaar = False
    while maand_eind >= van and not klaar:
        maand_start = max(van, maand_eind.replace(day=1))
        mk = maand_eind.strftime("%Y-%m")
        n_dagen_maand = calendar.monthrange(maand_eind.year, maand_eind.month)[1]
        dagen, compleet = {}, True
        d = maand_eind
        while d >= maand_start:
            k = d.isoformat()
            if k in hist:
                dagen[k] = hist[k]
                lege_reeks = 0
            else:
                elek, gas = ophalen("elektriciteit", d), ophalen("gas", d)
                if not elek and not gas:
                    lege_reeks += 1
                else:
                    lege_reeks = 0
                if len(elek) >= 92 and len(gas) >= 20:
                    dagen[k] = verwerk_dag(elek, gas)
                else:
                    compleet = False
            if lege_reeks >= STOP_NA_LEGE_DAGEN:
                print(f"{STOP_NA_LEGE_DAGEN} dagen achter elkaar geen gegevens: hier beginnen de gegevens niet eerder.")
                klaar = True
                break
            if (time.time() - start) / 60 > MAX_MINUTEN:
                print("Tijdslimiet bereikt; volgende keer verder vanaf hier.")
                klaar = True
                break
            d -= timedelta(days=1)
        volledig = compleet and len(dagen) == n_dagen_maand
        if volledig:
            nieuw.update({k: v for k, v in dagen.items() if k not in hist})
        print(f"{mk}: {len(dagen)}/{n_dagen_maand} dagen compleet" + ("" if volledig else " -> maand overgeslagen (maandtotalen blijven)"))
        maand_eind = maand_start - timedelta(days=1)
        if volledig and nieuw:  # na elke volledige maand bewaren, zodat een afgebroken run later verder kan
            hist.update(nieuw); schrijf(hist)

    hist.update(nieuw)
    zonder_temp = [k for k, v in hist.items() if "t" not in v]
    if zonder_temp:
        temps = temperaturen(zonder_temp)
        for k in zonder_temp:
            t = temps.get(k)
            if t and sum(x is not None for x in t) >= 20:
                hist[k]["t"] = t
                vals = [x for x in t if x is not None]
                hist[k]["tg"] = round(sum(vals) / len(vals), 1)
    schrijf(hist)
    print(f"Klaar: {len(nieuw)} nieuwe dagen, totaal {len(hist)} dagen in dag_historie.js")


if __name__ == "__main__":
    main()
