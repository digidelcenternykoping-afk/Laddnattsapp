"""Datahämtning: spotpriser (elprisetjustnu.se), väder (Open-Meteo), svensk
kärnkraftsproduktion (Energy-Charts) och norska vattenmagasin (NVE).

Allt cachas som CSV i data/ så att den dagliga körningen bara hämtar nya dagar.
"""
from __future__ import annotations

import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import requests

AREA = "SE3"
TZ = "Europe/Stockholm"
FIRST_PRICE_DATE = dt.date(2022, 11, 1)  # elprisetjustnu.se har data härifrån
UA = {"User-Agent": "laddnattsapp-forecast (github.com/digidelcenternykoping-afk/laddnattsapp)"}

# Punkter som representerar vindkraft som påverkar SE3 samt temperatur (förbrukning).
WIND_POINTS = {
    "w_vg": (58.3, 13.0),      # Västergötland (SE3)
    "w_uppl": (60.3, 18.0),    # Upplandskusten (SE3)
    "w_sm": (57.0, 16.3),      # Småland/Kalmar (SE4)
    "w_se2": (63.2, 16.5),     # Västernorrland/Jämtland (SE2)
    "w_fi": (63.0, 22.0),      # Finlands västkust
    "w_dk": (55.0, 9.0),       # Jylland/Nordtyskland
}
TEMP_POINTS = {
    "t_sthlm": (59.33, 18.07),
    "t_gbg": (57.70, 11.97),
}
POINTS = {**WIND_POINTS, **TEMP_POINTS}


def _get(url: str, params: dict | None = None, tries: int = 6) -> requests.Response | None:
    """GET med omförsök och växande väntetid (2, 4, 8, 16, 32 s). Returnerar None vid 404."""
    last = "inget svar"
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=60)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code == 429:  # för många anrop: vänta så länge tjänsten ber om
                print(f"Försök {i + 1}/{tries} mot {url}: för många anrop, väntar", flush=True)
                time.sleep(min(int(r.headers.get("Retry-After", "30") or 30), 120))
                continue
        except (requests.RequestException, ValueError) as e:
            last = f"{type(e).__name__}: {e}"
        print(f"Försök {i + 1}/{tries} mot {url} misslyckades ({last})", flush=True)
        if i < tries - 1:
            time.sleep(min(2 ** (i + 1), 60))
    raise RuntimeError(f"Kunde inte hämta {url} ({last})")


# ---------------------------------------------------------------- priser

def parse_price_day(rows: list[dict]) -> pd.Series:
    """En dags JSON (tim- eller kvartsvärden) -> timmedel i SEK/kWh, index 0..23."""
    df = pd.DataFrame(rows)
    t = pd.to_datetime(df["time_start"], utc=True).dt.tz_convert(TZ)
    s = df["SEK_per_kWh"].astype(float).groupby(t.dt.hour.values).mean()
    # Sommartidsbyte: timme 2 saknas på våren. Fyll så att alla dagar har 24 timmar.
    return s.reindex(range(24)).interpolate(limit_direction="both")


def fetch_price_day(day: dt.date) -> pd.Series | None:
    url = f"https://www.elprisetjustnu.se/api/v1/prices/{day:%Y}/{day:%m-%d}_{AREA}.json"
    r = _get(url)
    if r is None:
        return None
    return parse_price_day(r.json())


def update_prices(path: Path, today: dt.date | None = None) -> pd.DataFrame:
    """Uppdaterar pris-cachen. Returnerar DataFrame med index=datum, kolumner 0..23."""
    today = today or dt.datetime.now(tz=dt.timezone.utc).astimezone().date()
    prices = load_prices(path) if path.exists() else pd.DataFrame(columns=range(24), dtype=float)
    have = set(prices.index)
    wanted = [FIRST_PRICE_DATE + dt.timedelta(days=i)
              for i in range((today - FIRST_PRICE_DATE).days + 2)]  # t.o.m. i morgon
    missing = [d for d in wanted if d not in have]
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(fetch_price_day, missing))
    new = {d: s for d, s in zip(missing, results) if s is not None}
    if new:
        prices = pd.concat([prices, pd.DataFrame(new).T]).sort_index()
        prices.columns = range(24)
        save_prices(prices, path)
    return prices


def save_prices(prices: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = prices.round(5)
    out.index.name = "date"
    out.to_csv(path)


def load_prices(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, index_col="date")
    df.index = pd.to_datetime(df.index).date
    df.columns = range(24)
    return df


# ---------------------------------------------------------------- väder

def parse_weather(payload: list[dict] | dict) -> pd.DataFrame:
    """Open-Meteo-svar för alla POINTS -> DataFrame index=(date, hour), en kolumn per punkt."""
    if isinstance(payload, dict):
        payload = [payload]
    cols = {}
    for name, loc in zip(POINTS, payload):
        h = loc["hourly"]
        var = "wind_speed_100m" if name.startswith("w_") else "temperature_2m"
        cols[name] = pd.Series(h[var], index=pd.to_datetime(h["time"]), dtype=float)
    df = pd.DataFrame(cols).dropna(how="all")
    out = df.groupby([df.index.date, df.index.hour]).mean()
    out.index.names = ["date", "hour"]
    return out


def _weather_params() -> dict:
    return {
        "latitude": ",".join(str(p[0]) for p in POINTS.values()),
        "longitude": ",".join(str(p[1]) for p in POINTS.values()),
        "hourly": "wind_speed_100m,temperature_2m",
        "wind_speed_unit": "ms",
        "timezone": TZ,
    }


def fetch_weather_archive(start: dt.date, end: dt.date) -> pd.DataFrame:
    r = _get("https://archive-api.open-meteo.com/v1/archive",
             {**_weather_params(), "start_date": start.isoformat(), "end_date": end.isoformat()})
    return parse_weather(r.json())


def fetch_weather_forecast() -> pd.DataFrame:
    r = _get("https://api.open-meteo.com/v1/forecast",
             {**_weather_params(), "past_days": 14, "forecast_days": 16})
    return parse_weather(r.json())


FORECAST_MAX_AGE_DAYS = 3  # så gammal väderprognos får användas om Open-Meteo inte svarar


def latest_forecast(path: Path, today: dt.date) -> pd.DataFrame:
    """Hämtar väderprognosen och sparar en kopia. Om Open-Meteo inte svarar används
    den senast sparade prognosen, så länge den är högst FORECAST_MAX_AGE_DAYS dagar gammal."""
    try:
        fc = fetch_weather_forecast()
    except RuntimeError as e:
        if not path.exists():
            raise
        fc = load_weather(path)
        made = min(fc.index.get_level_values(0)) + dt.timedelta(days=14)  # past_days=14
        if (today - made).days > FORECAST_MAX_AGE_DAYS:
            raise RuntimeError(f"{e}; sparad väderprognos från {made} är för gammal") from e
        print(f"VARNING: {e}. Använder sparad väderprognos från {made}.", flush=True)
        return fc
    path.parent.mkdir(parents=True, exist_ok=True)
    fc.round(1).to_csv(path)
    return fc


def update_weather(path: Path, today: dt.date | None = None, forecast: bool = True) -> pd.DataFrame:
    """Historik från arkivet (cachas) + de senaste dagarna och prognosen från prognos-API:t.

    forecast=False hoppar över prognos-API:t (testet mot historik klarar sig utan)."""
    today = today or dt.date.today()
    hist = load_weather(path) if path.exists() else None
    start = FIRST_PRICE_DATE - dt.timedelta(days=10)
    if hist is not None and len(hist):
        start = max(hist.index.get_level_values(0)) + dt.timedelta(days=1)
    end = today - dt.timedelta(days=7)  # arkivet ligger några dagar efter
    if start <= end:
        new = fetch_weather_archive(start, end).dropna()
        hist = new if hist is None else pd.concat([hist, new])
        hist = hist[~hist.index.duplicated(keep="last")].sort_index()
        path.parent.mkdir(parents=True, exist_ok=True)
        hist.round(1).to_csv(path)
    if not forecast:
        return hist
    fc = latest_forecast(path.with_name("weather_latest_forecast.csv"), today)
    allw = pd.concat([hist, fc]) if hist is not None else fc
    return allw[~allw.index.duplicated(keep="last")].sort_index()


def load_weather(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df.set_index(["date", "hour"])


# ---------------------------------------------------------------- arkiverade väderprognoser

FC_START = dt.date(2024, 2, 1)  # Open-Meteos arkiv över tidigare prognoskörningar börjar i januari 2024
FC_DAYS_AHEAD = range(2, 8)     # prognos gjord 2..7 dagar före måldagen


def parse_forecast_weather(payload: list[dict] | dict) -> pd.DataFrame:
    """Svar från previous-runs-API:t -> index=(days_ahead, date, hour), en kolumn per punkt."""
    if isinstance(payload, dict):
        payload = [payload]
    frames = []
    for k in FC_DAYS_AHEAD:
        cols = {}
        for name, loc in zip(POINTS, payload):
            h = loc["hourly"]
            var = "wind_speed_100m" if name.startswith("w_") else "temperature_2m"
            cols[name] = pd.Series(h[f"{var}_previous_day{k}"], index=pd.to_datetime(h["time"]), dtype=float)
        df = pd.DataFrame(cols).dropna()
        g = df.groupby([df.index.date, df.index.hour]).mean()
        g.index.names = ["date", "hour"]
        frames.append(pd.concat({k: g}, names=["days_ahead"]))
    return pd.concat(frames)


def fetch_forecast_weather(start: dt.date, end: dt.date) -> pd.DataFrame:
    hourly = ",".join(f"{v}_previous_day{k}" for v in ("wind_speed_100m", "temperature_2m")
                      for k in FC_DAYS_AHEAD)
    r = _get("https://previous-runs-api.open-meteo.com/v1/forecast",
             {**_weather_params(), "hourly": hourly,
              "start_date": start.isoformat(), "end_date": end.isoformat()})
    return parse_forecast_weather(r.json())


def update_forecast_weather(path: Path, today: dt.date | None = None) -> pd.DataFrame:
    """Väderprognoser så som de såg ut 2..7 dagar i förväg. Hämtas i block om 90 dagar."""
    today = today or dt.date.today()
    have = None
    start = FC_START
    if path.exists():
        have = pd.read_csv(path)
        have["date"] = pd.to_datetime(have["date"]).dt.date
        have = have.set_index(["days_ahead", "date", "hour"])
        start = max(have.index.get_level_values("date")) + dt.timedelta(days=1)
    end = today - dt.timedelta(days=1)
    parts = [] if have is None else [have]
    while start <= end:
        stop = min(start + dt.timedelta(days=89), end)
        parts.append(fetch_forecast_weather(start, stop))
        start = stop + dt.timedelta(days=1)
    out = pd.concat(parts)
    out = out[~out.index.duplicated(keep="last")].sort_index()
    path.parent.mkdir(parents=True, exist_ok=True)
    out.round(1).to_csv(path)
    return out


# ---------------------------------------------------------------- kärnkraft

NUCLEAR_URL = "https://api.energy-charts.info/public_power"
NUCLEAR_START = dt.date(2022, 10, 1)
NUCLEAR_PAUSE = 31  # Energy-Charts tillåter ca två anrop per minut


def parse_nuclear(payload: dict) -> pd.Series:
    """Energy-Charts public_power (v1 eller v2) -> kärnkraft i MW per dygn (svenskt datum).

    Dygn där mer än en tiondel av värdena saknas tas inte med, så att ett
    halvfärdigt dygn inte ser ut som ett kärnkraftsstopp.
    """
    if "unix_seconds" in payload:  # v1: kolumner
        t = pd.to_datetime(payload["unix_seconds"], unit="s", utc=True)
        vals = next((pt["data"] for pt in payload.get("production_types", [])
                     if "nuclear" in str(pt.get("name", "")).lower()), None)
    else:  # v2: en post per tidpunkt
        ids = [s["id"] for s in payload.get("series", []) if "nuclear" in str(s.get("id", "")).lower()]
        rows = payload.get("data", [])
        t = pd.to_datetime([r["timestamp"] for r in rows], utc=True)
        vals = [r["values"].get(ids[0]) for r in rows] if ids else None
    if vals is None or len(t) == 0:
        return pd.Series(dtype=float, name="nuclear_mw")
    s = pd.Series(vals, index=t.tz_convert(TZ), dtype=float).sort_index()
    step = pd.Series(s.index).diff().median()
    expected = pd.Timedelta(days=1) / step if pd.notna(step) and step > pd.Timedelta(0) else 24
    days = s.index.date
    mean = s.groupby(days).mean()
    count = s.notna().groupby(days).sum()
    out = mean[count >= 0.9 * expected].dropna()
    out.index.name = "date"
    return out.rename("nuclear_mw")


def fetch_nuclear(start: dt.date, end: dt.date) -> pd.Series:
    r = _get(NUCLEAR_URL, {"country": "se", "start": start.isoformat(), "end": end.isoformat()})
    return parse_nuclear(r.json()) if r is not None else pd.Series(dtype=float, name="nuclear_mw")


def load_nuclear(path: Path) -> pd.Series:
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df.set_index("date")["nuclear_mw"]


def update_nuclear(path: Path, today: dt.date | None = None) -> pd.Series:
    """Svensk kärnkraftsproduktion per dygn. Hämtar bara dygn som saknas, i block om ett år."""
    today = today or dt.date.today()
    have = load_nuclear(path) if path.exists() else pd.Series(dtype=float, name="nuclear_mw")
    start = NUCLEAR_START
    if len(have):
        start = max(have.index) - dt.timedelta(days=2)  # de sista dygnen kan ha kompletterats
    parts = [have]
    first = True
    while start <= today:
        stop = min(start + dt.timedelta(days=364), today)
        if not first:
            time.sleep(NUCLEAR_PAUSE)
        first = False
        parts.append(fetch_nuclear(start, stop + dt.timedelta(days=1)))
        start = stop + dt.timedelta(days=1)
    out = pd.concat(parts)
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out = out[[d < today for d in out.index]]  # dagens dygn är inte komplett
    out.index.name = "date"
    path.parent.mkdir(parents=True, exist_ok=True)
    out.round(0).to_csv(path)
    return out


# ---------------------------------------------------------------- vattenmagasin

HYDRO_URL = "https://biapi.nve.no/magasinstatistikk/api/Magasinstatistikk"


def parse_hydro(data: list[dict], median: list[dict]) -> pd.DataFrame:
    """NVE:s magasinstatistikk för hela Norge -> en rad per vecka.

    Kolumner: iso_year, iso_week, fill (fyllnadsgrad 0-1) och median (medianen
    för samma vecka de senaste tjugo åren).
    """
    rows = [r for r in data if r.get("omrType") == "NO"]
    df = pd.DataFrame(rows)[["iso_aar", "iso_uke", "fyllingsgrad"]]
    df.columns = ["iso_year", "iso_week", "fill"]
    med = pd.DataFrame([r for r in median if r.get("omrType") == "NO"])
    med = med.groupby("iso_uke")["medianFyllingsGrad"].mean()
    df["median"] = df["iso_week"].map(med)
    df = df.dropna(subset=["fill"]).drop_duplicates(["iso_year", "iso_week"], keep="last")
    return df.sort_values(["iso_year", "iso_week"]).reset_index(drop=True)


def fetch_hydro() -> pd.DataFrame:
    data = _get(f"{HYDRO_URL}/HentOffentligData").json()
    median = _get(f"{HYDRO_URL}/HentOffentligDataMinMaxMedian").json()
    return parse_hydro(data, median)


def load_hydro(path: Path) -> pd.DataFrame:
    return pd.read_csv(path)


def update_hydro(path: Path) -> pd.DataFrame:
    """Hela serien är liten, så den hämtas om varje gång och sparas i data/."""
    df = fetch_hydro()
    df = df[df["iso_year"] >= 2020]
    path.parent.mkdir(parents=True, exist_ok=True)
    df.round(4).to_csv(path, index=False)
    return df


# ---------------------------------------------------------------- gaspris

GAS_URL = "https://query1.finance.yahoo.com/v8/finance/chart/TTF=F"
GAS_START = dt.date(2022, 10, 1)


def parse_gas(payload: dict) -> pd.Series:
    """Yahoo Finance chart-API för TTF (nederländsk gas, närmaste månadskontrakt)
    -> stängningskurs i EUR/MWh per handelsdag."""
    res = (payload.get("chart", {}).get("result") or [None])[0]
    if not res or not res.get("timestamp"):
        return pd.Series(dtype=float, name="gas_eur_mwh")
    t = pd.to_datetime(res["timestamp"], unit="s", utc=True).tz_convert("Europe/Amsterdam")
    close = res["indicators"]["quote"][0]["close"]
    s = pd.Series(close, index=t.date, dtype=float).dropna()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    s.index.name = "date"
    return s.rename("gas_eur_mwh")


def fetch_gas(start: dt.date, end: dt.date) -> pd.Series:
    p1 = int(dt.datetime.combine(start, dt.time()).replace(tzinfo=dt.timezone.utc).timestamp())
    p2 = int(dt.datetime.combine(end, dt.time()).replace(tzinfo=dt.timezone.utc).timestamp())
    r = _get(GAS_URL, {"period1": p1, "period2": p2, "interval": "1d"})
    return parse_gas(r.json()) if r is not None else pd.Series(dtype=float, name="gas_eur_mwh")


def load_gas(path: Path) -> pd.Series:
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df.set_index("date")["gas_eur_mwh"]


def update_gas(path: Path, today: dt.date | None = None) -> pd.Series:
    """Gaspris (TTF) per handelsdag. Hela serien är liten och hämtas om varje gång."""
    today = today or dt.date.today()
    s = fetch_gas(GAS_START, today + dt.timedelta(days=1))
    if not len(s):
        raise RuntimeError("Inga gaspriser i svaret")
    s = s[[d < today for d in s.index]]  # dagens kurs är inte slutgiltig
    path.parent.mkdir(parents=True, exist_ok=True)
    s.round(3).to_csv(path)
    return s
