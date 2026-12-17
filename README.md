# Repo danych — lodowiska Kraków

To repozytorium musi być **PUBLICZNE** (bezpłatne minuty GitHub Actions
przy uruchomieniach co 15 minut). Zawiera wyłącznie kod scrapera i dane
pobierane ze stron publicznych — żadnych sekretów.

- `scraper.py` — pobiera harmonogram KSOS (wolne miejsca online), godziny
  z `venues.json` i opcjonalnie Google Popular Times (best-effort).
  Zapisuje `data.json` (aktualny stan dla strony) oraz `history.jsonl`
  (historia obłożenia, przycinana do 90 dni). Tylko stdlib Pythona.
- `venues.json` — konfiguracja lodowisk (adresy, godziny stałe, MultiSport).
- `.github/workflows/scrape.yml` — cron co 15 minut (`3,18,33,48 * * * *`),
  po pobraniu danych commit `data.json`/`history.jsonl` przez `GITHUB_TOKEN`.

Frontend (Vercel) czyta `data.json` przez raw.githubusercontent:
`https://raw.githubusercontent.com/<owner>/<repo>/main/data.json`.

Lokalnie: `python3 scraper.py` (wymaga Pythona ≥ 3.9).
