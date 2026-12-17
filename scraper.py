#!/usr/bin/env python3
"""Scraper lodowisk w Krakowie (tylko stdlib Pythona).

Pobiera:
  - harmonogram sesji KSOS (Lodowa Arena) wraz z liczbą wolnych miejsc online,
  - godziny otwarcia z venues.json (statyczne, weryfikowane ręcznie),
  - opcjonalnie Google Popular Times (best-effort, technika m-wrzr/populartimes).

Wynik: data.json (aktualny stan) + history.jsonl (historia obłożenia, 90 dni).
Uruchamiany co 15 minut przez GitHub Actions (patrz .github/workflows/scrape.yml).
"""
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, time as dtime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
TZ = ZoneInfo("Europe/Warsaw")
UA = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}
KSOS_URL = "https://ksos.strefaklienta.com.pl/harmonogram-sesji"
KSOS_CAPACITY_ONLINE = 60
GOOGLE_ENABLED = os.environ.get("GOOGLE_POPULAR_ENABLED", "1") != "0"
# Krótki parametr pb z projektu m-wrzr/populartimes (sprawdzony 2026-12-17).
GOOGLE_PB = "!4m12!1m3!1d4005.9771522653964!2d-122.42072974863942!3d37.8077459796541!2m3!1f0!2f0!3f0!3m2!1i1125!2i976"


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def norm(text):
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------- KSOS parser
class TableParser(HTMLParser):
    """Wyciąga tabele HTML jako listę wierszy komórek (tekst znormalizowany)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self._table = None
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table" and self._table is None:
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(norm(" ".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None
            self._row = None
            self._cell = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
TIME_RANGE_RE = re.compile(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})")
FREE_RE = re.compile(r"Wolne miejsca:\s*(\d+)", re.IGNORECASE)
QUEUE_RE = re.compile(r"Miejsce w kolejce:\s*(\d+)", re.IGNORECASE)


def parse_ksos_sessions(html_text):
    parser = TableParser()
    parser.feed(html_text)
    sessions = {}
    for table in parser.tables:
        for ri, row in enumerate(table):
            col_dates = {}
            for ci, cell in enumerate(row):
                m = DATE_RE.search(cell)
                if m:
                    col_dates[ci] = m.group(1)
            if len(col_dates) < 5:
                continue
            for row2 in table[ri + 1:]:
                for ci, date in col_dates.items():
                    if ci >= len(row2):
                        continue
                    cell = row2[ci]
                    up = cell.upper()
                    if "ŚLIZG" not in up:
                        continue
                    tm = TIME_RANGE_RE.search(cell)
                    if not tm:
                        continue
                    free_m = FREE_RE.search(cell)
                    queue_m = QUEUE_RE.search(cell)
                    session = {
                        "date": date,
                        "start": tm.group(1),
                        "end": tm.group(2),
                        "free": int(free_m.group(1)) if free_m else None,
                        "queue": bool(queue_m),
                        "status": "zajeta" if "PŁYTA ZAJĘTA" in up else "public",
                    }
                    key = (date, session["start"], session["end"])
                    prev = sessions.get(key)
                    # przy duplikatach preferuj wpis z informacją o wolnych miejscach
                    if prev is None or (prev["free"] is None and session["free"] is not None):
                        sessions[key] = session
            break
    return sorted(sessions.values(), key=lambda s: (s["date"], s["start"]))


def next_monday(today):
    delta = (7 - today.weekday()) % 7 or 7
    return today + timedelta(days=delta)


def fetch_ksos_sessions(now):
    urls = [KSOS_URL, f"{KSOS_URL}?date={next_monday(now.date()).isoformat()}&instructor=&type="]
    all_sessions = {}
    errors = []
    for url in urls:
        try:
            for s in parse_ksos_sessions(fetch(url)):
                all_sessions[(s["date"], s["start"], s["end"])] = s
        except Exception as exc:  # noqa: BLE001 - best-effort per tydzień
            errors.append(f"{type(exc).__name__}: {exc}")
    if not all_sessions and errors:
        raise RuntimeError("; ".join(errors))
    return sorted(all_sessions.values(), key=lambda s: (s["date"], s["start"]))


# ---------------------------------------------------------------- Google (best-effort)
def _idx(node, *indexes):
    try:
        for i in indexes:
            node = node[i]
        return node
    except Exception:
        return None


def _find_histograms(node, depth=0, out=None):
    """Szuka węzłów wyglądających jak tygodniowy histogram obłożenia:
    lista dni [nr_dnia, [[godzina, wartosc], ...], ...]."""
    if out is None:
        out = []
    if depth > 9 or not isinstance(node, list):
        return out
    if len(node) >= 5:
        ok = 0
        for day in node:
            if (
                isinstance(day, list)
                and len(day) >= 2
                and isinstance(day[1], list)
                and day[1]
                and isinstance(day[1][0], list)
                and len(day[1][0]) >= 2
                and isinstance(day[1][0][0], int)
                and isinstance(day[1][0][1], int)
            ):
                ok += 1
        if ok >= 5:
            out.append(node)
            return out
    for child in node:
        _find_histograms(child, depth + 1, out)
    return out


def google_popular_times(query, weekday_mon0):
    """Best-effort: darmowa technika wyszukiwania Google (m-wrzr/populartimes).

    Spike 2026-12-17: odpowiedź nie zawiera już histogramu w starym miejscu,
    więc funkcja najczęściej zwraca wartości None (UI pokazuje wtedy
    'brak danych'). Zostawiona jako działający adapter na wypadek przywrócenia
    danych po stronie Google.
    """
    params = {
        "tbm": "map",
        "tch": "1",
        "hl": "pl",
        "gl": "pl",
        "q": urllib.parse.quote_plus(query),
        "pb": GOOGLE_PB,
    }
    url = "https://www.google.de/search?" + "&".join(f"{k}={v}" for k, v in params.items())
    data = fetch(url, timeout=20)
    chunk = data.split('/*""*/')[0]
    jend = chunk.rfind("}")
    if jend >= 0:
        chunk = chunk[: jend + 1]
    jd = json.loads(json.loads(chunk)["d"][4:])

    info = None
    for proper in (True, False):
        cand = _idx(jd, 0, 1, 0 if proper else 1, 14)
        if isinstance(cand, list) and len(cand) > 50:
            info = cand
            break
    if info is None:
        return None

    # stara lokalizacja danych (index 84) - zachowana na wypadek powrotu formatu
    live = _idx(info, 84, 7, 1)
    if not isinstance(live, int):
        live = None

    typical_today = None
    peak_hour = None
    for hist in _find_histograms(info):
        by_day = {}
        for day in hist:
            if isinstance(day, list) and len(day) >= 2 and isinstance(day[0], int):
                hours = {}
                for pair in day[1]:
                    if isinstance(pair, list) and len(pair) >= 2 and isinstance(pair[0], int):
                        hours[pair[0]] = pair[1]
                by_day[day[0]] = hours
        today_hours = by_day.get(weekday_mon0 + 1) or by_day.get(weekday_mon0)
        if today_hours:
            typical_today = [today_hours.get(h) for h in range(24)]
            known = [(v, h) for h, v in enumerate(typical_today) if v is not None]
            if known:
                peak_hour = max(known)[1]
            break
    return {"live": live, "typical_today": typical_today, "peak_hour": peak_hour}


# ---------------------------------------------------------------- logika obłożenia
def score_label(score):
    if score is None:
        return "Brak danych o obłożeniu"
    if score < 30:
        return "Spokojnie"
    if score < 60:
        return "Umiarkowanie"
    if score < 90:
        return "Oblegane"
    return "Bardzo oblegane"


def session_dt(session, field):
    d = datetime.strptime(session["date"], "%Y-%m-%d").date()
    hhmm = session[field].split(":")
    return datetime.combine(d, dtime(int(hhmm[0]), int(hhmm[1])), tzinfo=TZ)


def ksos_congestion(sessions, now):
    """Zwraca (congestion_dict, relevant_session|None, open_now|None)."""
    today = now.date().isoformat()
    todays = [s for s in sessions if s["date"] == today]
    # obłożenie opisuje bieżącą lub następną sesję PUBLICZNĄ (sloty zajęte pomijamy)
    current = None
    upcoming = None
    for s in sessions:
        if s["status"] != "public":
            continue
        start_dt, end_dt = session_dt(s, "start"), session_dt(s, "end")
        if start_dt <= now < end_dt:
            current = s
        elif end_dt > now and upcoming is None:
            upcoming = s
    relevant = current or upcoming
    open_now = None
    if todays:
        open_now = any(
            s["status"] == "public"
            and session_dt(s, "start") <= now < session_dt(s, "end")
            for s in todays
        )

    base = {"score": None, "label": score_label(None), "source": None, "detail": None}
    if relevant is None:
        return base, None, open_now
    rng = f"Sesja {relevant['start']}–{relevant['end']}"
    if relevant["date"] != today:
        rng += f" ({relevant['date']})"
    if relevant["queue"]:
        base.update(score=100, label=score_label(100), source="ksos-online",
                    detail=f"{rng}: pula online wyprzedana (kolejka)")
    elif relevant["free"] is not None:
        score = round((KSOS_CAPACITY_ONLINE - relevant["free"]) / KSOS_CAPACITY_ONLINE * 100)
        score = max(0, min(100, score))
        base.update(score=score, label=score_label(score), source="ksos-online",
                    detail=f"{rng}: wolnych miejsc online {relevant['free']}/{KSOS_CAPACITY_ONLINE}")
    else:
        base["detail"] = f"{rng}: brak informacji o liczbie wolnych miejsc online"
    return base, relevant, open_now


def weekly_open(weekly_hours, now):
    if not weekly_hours:
        return None, None
    today = weekly_hours.get(str(now.weekday()))
    if not today:
        return False, None
    start_s, end_s = today
    sh, sm = map(int, start_s.split(":"))
    eh, em = map(int, end_s.split(":"))
    start_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    return start_dt <= now < end_dt, f"{start_s}–{end_s}"


# ---------------------------------------------------------------- główny przebieg
def load_previous():
    path = BASE / "data.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {v["id"]: v for v in data.get("venues", [])}
    except Exception:
        return {}


def append_history(rows, now):
    path = BASE / "history.jsonl"
    cutoff = (now - timedelta(days=90)).date().isoformat()
    kept = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if str(rec.get("ts", ""))[:10] >= cutoff:
                    kept.append(line)
            except Exception:
                continue
    kept.extend(json.dumps(r, ensure_ascii=False) for r in rows)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    tmp.replace(path)


def main():
    now = datetime.now(TZ)
    now_iso = now.isoformat(timespec="seconds")
    venues_cfg = json.loads((BASE / "venues.json").read_text(encoding="utf-8"))["venues"]
    previous = load_previous()
    history_rows = []
    out_venues = []

    ksos_sessions = None
    ksos_error = None
    if any(v.get("scraper") == "ksos" for v in venues_cfg):
        try:
            ksos_sessions = fetch_ksos_sessions(now)
        except Exception as exc:  # noqa: BLE001
            ksos_error = str(exc)

    for cfg in venues_cfg:
        venue = {
            "id": cfg["id"],
            "name": cfg["name"],
            "address": cfg["address"],
            "district": cfg["district"],
            "multisport": cfg.get("multisport"),
            "multisport_note": cfg.get("multisport_note"),
            "website": cfg.get("website"),
            "tickets_url": cfg.get("tickets_url"),
            "maps_url": "https://www.google.com/maps/search/?api=1&query="
                        + urllib.parse.quote_plus(f"{cfg['name']} {cfg['address']} Kraków"),
            "weekly_hours": cfg.get("weekly_hours"),
            "hours_note": cfg.get("hours_note"),
            "source_url": cfg.get("source_url"),
            "checked_at": now_iso,
            "open_now": None,
            "today_hours": None,
            "congestion": {"score": None, "label": score_label(None), "source": None, "detail": None},
            "ksos": None,
            "google": None,
        }

        relevant_free = None
        if cfg.get("scraper") == "ksos":
            sessions = ksos_sessions
            note = cfg.get("hours_note")
            if sessions is None:
                prev = previous.get(cfg["id"], {})
                if prev.get("ksos"):
                    venue["ksos"] = prev["ksos"]
                    venue["congestion"] = prev.get("congestion", venue["congestion"])
                    venue["open_now"] = prev.get("open_now")
                    venue["today_hours"] = prev.get("today_hours")
                    note = "Błąd pobierania harmonogramu KSOS — pokazano ostatnie znane dane"
                else:
                    note = f"Błąd pobierania harmonogramu KSOS: {ksos_error}"
            relevant_free = None
            if sessions is not None:
                venue["ksos"] = {"capacity_online": KSOS_CAPACITY_ONLINE, "sessions": sessions}
                congestion, relevant, open_now = ksos_congestion(sessions, now)
                venue["congestion"] = congestion
                venue["open_now"] = open_now
                if relevant is not None:
                    relevant_free = relevant["free"]
                if relevant is not None and relevant["status"] == "public":
                    pub = [s for s in sessions if s["date"] == relevant["date"] and s["status"] == "public"]
                    if pub:
                        venue["today_hours"] = f"{pub[0]['start']}–{pub[-1]['end']} (sesje z przerwami)"
            venue["note"] = note
        else:
            open_now, today_hours = weekly_open(cfg.get("weekly_hours"), now)
            venue["open_now"] = open_now
            venue["today_hours"] = today_hours
            venue["note"] = cfg.get("hours_note")

        if GOOGLE_ENABLED and cfg.get("google_query"):
            try:
                g = google_popular_times(cfg["google_query"], now.weekday())
                if g is not None:
                    g["fetched_at"] = now_iso
                    venue["google"] = g
            except Exception:
                venue["google"] = None

        # Google jako źródło obłożenia tylko gdy KSOS nie dostarczył wyniku
        if venue["congestion"]["score"] is None and venue["google"]:
            g = venue["google"]
            score = g.get("live")
            source = "google-live" if score is not None else None
            if score is None and g.get("typical_today"):
                score = g["typical_today"][now.hour]
                source = "google-typical" if score is not None else None
            if score is not None:
                venue["congestion"] = {
                    "score": int(score),
                    "label": score_label(int(score)),
                    "source": source,
                    "detail": "Google Popular Times (wartość względna wobec szczytu miejsca)",
                }

        out_venues.append(venue)
        history_rows.append({
            "ts": now_iso,
            "venue_id": venue["id"],
            "score": venue["congestion"]["score"],
            "ksos_free": relevant_free,
            "google_live": venue["google"]["live"] if venue["google"] else None,
        })

    payload = {"generated_at": now_iso, "venues": out_venues}
    tmp = BASE / "data.json.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(BASE / "data.json")
    append_history(history_rows, now)
    ksos_count = next((len(v["ksos"]["sessions"]) for v in out_venues if v["ksos"]), 0)
    print(f"OK generated_at={now_iso} venues={len(out_venues)} ksos_sessions={ksos_count}")


if __name__ == "__main__":
    main()
