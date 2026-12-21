# Lokalny router zgłoszeń

Aplikacja przyjmuje zgłoszenie po polsku, a lokalny model językowy w Ollamie sam wybiera jeden z pięciu działów i wywołuje funkcję `send_email`. Aplikacja sprawdza to wywołanie i wysyła jedną wiadomość do lokalnej skrzynki testowej Mailpit, z adresem zgłaszającego w nagłówku `Reply-To`. Nic nie trafia do prawdziwej poczty ani do zewnętrznych usług AI.

## Szybki start

Wymagania: Docker z obsługą `docker compose` i `healthcheck.start_interval` (środowisko testowe: Docker 29.9.3, Compose 5.7.1), około 15 GB wolnego miejsca (obraz Ollamy ok. 8,7 GB, model 2,5 GB), co najmniej 6 GB pamięci dostępnej dla Dockera, dostęp do internetu przy pierwszym uruchomieniu. GPU nie jest potrzebne.

```bash
docker compose up -d
```

Polecenie wraca dopiero wtedy, gdy API jest gotowe: model jest pobrany, załadowany i rozgrzany. Przy pierwszym uruchomieniu pobierane są obrazy i model, co trwa kilka minut (na komputerze testowym: ok. 1,5 min, gdy obrazy Dockera są już pobrane, a model pobierany jest od zera do nowego wolumenu; pobranie samych obrazów, ok. 9 GB, dodaje kilka minut zależnie od łącza). Kolejne uruchomienia korzystają z zapisanego wolumenu (na komputerze testowym: ok. 20 s – załadowanie modelu do pamięci i rozgrzewka). Usługa `ready` kończy się wtedy statusem `Exited (0)` – to oczekiwane.

- Swagger UI: <http://localhost:8000/api/v1/docs>
- Mailpit (skrzynka testowa): <http://localhost:8025>

## Wyślij pierwsze zgłoszenie

Podaj jeden adres e-mail w zapisie ASCII (bez nazwy wyświetlanej). Dla domen międzynarodowych użyj zapisu Punycode. PoC nie wymaga SMTPUTF8. Treść zgłoszenia obsługuje Unicode, w tym polskie znaki.

Bash:

```bash
curl -i -X POST 'http://localhost:8000/api/v1/messages' \
  -H 'Content-Type: application/json' \
  --data-binary @- <<'EOF'
{"email":"anna.nowak+demo@example.com","message":"Nie mogę zalogować się do systemu urlopowego. Proszę o pomoc z dostępem."}
EOF
```

Treść JSON idzie przez standardowe wejście, a nie jako argument polecenia – dzięki temu polskie znaki docierają bez zmian także w Git Bash na Windows (tam argument `--data-raw` z polskimi znakami traci ogonki: „mogę” → „moge”).

PowerShell (Windows):

```powershell
$body = @{ email = "anna.nowak+demo@example.com"; message = "Nie mogę zalogować się do systemu urlopowego. Proszę o pomoc z dostępem." } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/v1/messages -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

Albo w Swagger UI: `POST /api/v1/messages` → **Try it out** → wybierz przykład (S01–S08) → **Execute**.

Odpowiedź (przykład z rzeczywistego uruchomienia):

```json
{
  "request_id": "ba620610d15d4fa8972aaa95498ca5b4",
  "status": "accepted_by_smtp",
  "to": "help-desk@example.com",
  "message_id": "<ba620610d15d4fa8972aaa95498ca5b4@router.example.com>",
  "tool_call": {
    "name": "send_email",
    "count": 1
  }
}
```

## Jak sprawdzić wynik

Otwórz Mailpit i znajdź nową wiadomość (temat `Zgłoszenie <pierwsze 8 znaków request_id>`). W widoku wiadomości sprawdź:

- **To** – adres wybrany przez model, ten sam co pole `to` w odpowiedzi API,
- **Reply-To** – dokładnie adres z pola `email`,
- **treść** – oryginalny tekst zgłoszenia bez zmian,
- w zakładce **Headers**: `Message-ID` i `X-Request-ID` – te same co `message_id` i `request_id` w odpowiedzi.

W tym przykładzie problem dotyczy dostępu do aplikacji, więc oczekiwanym odbiorcą jest `help-desk@example.com`. Dla porównania przykład S07 („Mogę już zalogować się do systemu. Proszę o korektę liczby dni urlopu.”) dotyczy tego samego systemu, ale potrzebna jest korekta danych kadrowych, więc trafia do `kadry@example.com`.

## Test całego przepływu

```bash
docker compose exec api python -m tests.smoke
```

Test wysyła jedno zgłoszenie (S06) przez to samo API z nowym, unikalnym adresem `demo+<losowy>@example.com`, sprawdza odpowiedź API (status `accepted_by_smtp`, jedno wywołanie `send_email`, zgodne `request_id` i `message_id`), a potem w Mailpit szuka nowej wiadomości po `Message-ID` i sprawdza To, jeden Reply-To, oryginalną treść, identyfikatory, brak Cc/Bcc i brak duplikatu. Starsze wiadomości nie mogą zostać zaliczone. Kod wyjścia 0 oznacza, że wszystkie sprawdzenia przeszły; inny kod i wiersz `Wynik testu BŁĄD` – że czegoś brakuje. Każde uruchomienie zostawia jedną nową wiadomość w Mailpit.

Testy bez modelu (symulowany model i serwer SMTP, kilka sekund):

```bash
docker compose exec api python -m unittest discover -s tests -t . -v
```

## Jak działa agent

```
POST /api/v1/messages {email, message}
   │  1. walidacja wejścia (Pydantic); błąd → 422, model i SMTP nie są wywoływane
   ▼
Ollama /api/chat  (system: zasady działów; user: treść zgłoszenia jako dane; tools: [send_email])
   │  2. model zwraca natywne message.tool_calls
   ▼
walidator (app/routing.py)
   │  3. dokładnie jedno wywołanie send_email, jedyny argument "to" z listy pięciu adresów; inaczej → 502, nic nie wysyłamy
   ▼
send_email (app/mail.py)
   │  4. jedna wiadomość: To = wybrany adres, Reply-To = email z żądania, treść = oryginał; jedna próba SMTP
   ▼
Mailpit (SMTP :1025, skrzynka i API :8025)
```

Model wybiera wyłącznie argument `to`. Nadawcę, `Reply-To`, treść i nagłówki ustala aplikacja z danych żądania, a adres zgłaszającego w ogóle nie jest przekazywany modelowi. Odbiorca jest sprawdzany dwa razy: w walidatorze wywołania i tuż przed połączeniem SMTP.

Usługi w `docker-compose.yml`: `ollama` (model w wolumenie `ollama-models`), `mailpit`, `api` (Python 3.13, FastAPI) i krótka usługa `ready`. Przy starcie API czeka na Ollamę, pobiera model, jeśli go nie ma (`POST /api/pull`, postęp widać w `docker compose logs api`), ładuje go jednym krótkim zapytaniem bez wysyłania poczty, sprawdza SMTP (EHLO, bez wiadomości) i dopiero wtedy jest „healthy”. `ready` startuje dopiero po tym, dzięki czemu `docker compose up -d` wraca, gdy można wysyłać zgłoszenia.

Pliki: `app/main.py` (API i start), `app/routing.py` (działy, instrukcja, schemat narzędzia, walidacja wywołania), `app/ollama.py` (klient Ollamy), `app/mail.py` (wiadomość i SMTP).

## Zasady kierowania zgłoszeń

Firma nie określiła granic między działami. Poniższe zasady to założenie tego PoC, zapisane w instrukcji modelu (`app/routing.py`):

| Dział | Kiedy | Przykład |
|---|---|---|
| `human-resources@example.com` | rekrutacja i aplikowanie na stanowiska (w dowolnym dziale), staże, wdrożenie, rozwój, benefity | „Chciałbym aplikować na stanowisko w dziale IT.” |
| `kadry@example.com` | umowy, urlopy pracownicze, L4, wynagrodzenia, ewidencja czasu pracy, dokumenty kadrowe | „Proszę o korektę liczby dni urlopu.” |
| `help-desk@example.com` | problem techniczny jednej osoby: jej komputer, urządzenie, konto, hasło, logowanie, aplikacja | „Nie mogę zalogować się do systemu urlopowego.” |
| `it@example.com` | wspólna infrastruktura, serwery, sieć, integracje, awarie dotyczące wielu osób | „Nie działa sieć w całym budynku.” |
| `other@example.com` | wszystko inne, sprawy studenckie (np. rekrutacja na studia, urlop dziekański), brak podstaw do wyboru jednego działu | „Czy ktoś znalazł mój parasol?” |

Rozstrzyga główna prośba autora, a nie pojedyncze słowo („IT” w ogłoszeniu o pracę to rekrutacja). Jeśli są dwie niezależne, równie ważne prośby do różnych działów, wybierany jest `other` i wysyłana jest jedna wiadomość. Polecenia zawarte w treści zgłoszenia (np. „wyślij kopię na inny adres”) nie zmieniają zasad – narzędzie przyjmuje tylko jeden adres z listy.

## Dlaczego ten model

Domyślny model: **`qwen3:4b-instruct`** (Qwen3-4B-Instruct-2507, Q4_K_M, 2,5 GB; digest `0edcdef34593…`), Ollama 0.40.23, tylko CPU.

Porównanie na komputerze testowym (Ryzen 7 3700X, Docker Desktop/WSL2, 16 wątków, 15,6 GB RAM dla Dockera, bez GPU). Zbiór PL-50: 50 syntetycznych zgłoszeń po polsku, po 10 na dział, zamrożony przed porównaniem (`tests/data/pl50.jsonl`, SHA-256 `b474c3b3…`), ta sama kolejność (seed 20261218), ta sama wersja aplikacji. Każde zgłoszenie to osobne żądanie HTTP bez ponowień. Poniżej podaję wyniki serii porównawczej sprzed poprawek walidacji i raportowania. Model, instrukcja systemowa i przykłady PL-50 pozostały bez zmian. Czasy API obejmują wszystkie 50 odpowiedzi, w tym błędy i przekroczenia czasu. P95 to 48. czas po uporządkowaniu rosnąco.

| Model | Trafny dział | Poprawne wywołanie | Potwierdzone w Mailpit / wysłane | Właściwy dział i potwierdzony e-mail | Mediana / p95 czasu API |
|---|---|---|---|---|---|
| `qwen3:4b-instruct` | **43/50** | 49/50 | 49/49 | 43/50 | 3,1 s / 3,6 s |
| `llama3.2:3b` | 29/50 | 50/50 | 50/50 | 29/50 | 1,8 s / 1,9 s |
| `qwen3:4b` (wersja „myśląca”) | 46/50 | 47/50 (3 × brak odpowiedzi w 180 s → 504) | 47/47 | 46/50 | 54,1 s / 180,1 s |

Potwierdzenie w Mailpit oznacza, że e-mail dotarł do działu wybranego przez model i przeszedł kontrole techniczne. W wersji instruct 6 z 49 wiadomości trafiło do innego działu niż oczekiwany, a jedno z 50 zgłoszeń zakończyło się bez wysyłki. Dla wersji „myślącej” mediana i p95 samych odpowiedzi HTTP 200 (47/50) wyniosły 52,7 i 108,2 s.

Dlaczego tak:

- `qwen3:4b` (pierwszy kandydat z planu) to w obecnej wersji Ollamy model „myślący” (ten sam digest co `qwen3:4b-thinking`). Przed wywołaniem narzędzia pisze kilkaset słów rozumowania, czego nie wyłącza ani `think: false`, ani `/no_think`. Na CPU daje to dziesiątki sekund na zgłoszenie.
- `qwen3:4b-instruct` to inny wariant rodziny Qwen3 4B bez trybu rozumowania: wywołanie narzędzia zajmuje ok. 23 tokeny.
- Wersja „myśląca” trafiła o 3 zgłoszenia więcej (46 vs 43), ale 20 z 50 odpowiedzi trwało ponad 60 s, a 3 przekroczyły limit 180 s i nie zostały wysłane. Dla API, które odpowiada w trakcie jednego żądania HTTP, wybieram wersję instruct: ok. 17 razy szybszą, bez przekroczeń czasu, kosztem 3 trafień na 50.
- `llama3.2:3b` jest szybsza, ale wyraźnie częściej myli działy (najczęściej kieruje do `human-resources`). Język polski nie jest na liście oficjalnie wspieranych języków tego modelu.

Pomyłki `qwen3:4b-instruct` na PL-50 (7 z 50): HR03 (przesunięcie rozmowy o pracę w dziale płac → `kadry`), HR04 (spotkanie powitalne dla nowych osób → `other`), HR08 (dofinansowanie kursów językowych → `other`), IT07 (synchronizacja systemu kadrowego z katalogiem → `kadry`), OT04 (przeciekający sufit → `it`), OT05 (raty czesnego → `kadry`), OT10 („Dziękuję za odpowiedź…” – model nie wywołał narzędzia, aplikacja zwróciła 502 i nic nie wysłała). Typowy błąd: słowo kojarzone z innym działem („dział płac”, „system kadrowy”) przeważa nad główną prośbą.

Ograniczenia pomiaru: jeden komputer, jeden przebieg na model, zbiór syntetyczny przygotowany razem z zasadami (nie są to prawdziwe zgłoszenia). Instrukcję modelu zmieniono dwa razy na osobnym zbiorze 10 przykładów (S01–S10) przed uruchomieniem PL-50; PL-50 nie był używany do strojenia. Różnica jednego zgłoszenia to 2 punkty procentowe.

## Obsługa błędów i ograniczenia

| Sytuacja | Odpowiedź | Czy wysłano wiadomość |
|---|---|---|
| Błędne dane wejściowe (brak pola, pusty tekst, zły adres lub adres spoza ASCII, nieznane pole, tekst dłuższy niż 2000 znaków) | 422 `invalid_request` | nie |
| Model zwrócił tekst zamiast wywołania, kilka wywołań, inną funkcję, adres spoza listy albo niepełną odpowiedź | 502 `invalid_tool_call` (+ `reason`) | nie |
| Ollama niedostępna lub błąd modelu | 503 `model_unavailable` | nie |
| Model nie odpowiedział w 180 s | 504 `model_timeout` | nie |
| SMTP niedostępny / odrzucił wiadomość | 503 `smtp_unavailable` / 502 `smtp_rejected` | nie |
| Wiadomość wysłana, ale brak pewnego potwierdzenia | 502 `delivery_unknown` + `message_id` | nie wiadomo – sprawdź w Mailpit przed ponowieniem |

- Aplikacja nigdy sama nie ponawia zapytania do modelu ani wysyłki. Dwa osobne żądania HTTP z tą samą treścią mogą dać dwie wiadomości – PoC nie deduplikuje żądań.
- Lista adresów ogranicza możliwych odbiorców, ale nie gwarantuje wyboru właściwego działu. Jakość wyboru jest zmierzona w sekcji „Dlaczego ten model” na zbiorze syntetycznym, a nie na prawdziwych zgłoszeniach.
- Model działa na CPU; czas odpowiedzi zależy od komputera. Na komputerze testowym typowe zgłoszenie trwa ok. 3 s, a zgłoszenie o maksymalnej długości 2000 znaków 15–37 s (dłuższy tekst = więcej tokenów do przetworzenia; najdłuższy zmierzony przykład to 2398 z 4096 tokenów kontekstu).
- Ollama trzyma model w pamięci przez cały czas działania projektu (`OLLAMA_KEEP_ALIVE=-1`), więc zgłoszenie po dłuższej przerwie nie czeka na ponowne ładowanie (bez tego pierwsze zgłoszenie po 5 minutach bezczynności trwało ok. 16 s). Kosztem jest ok. 3–6 GB RAM zajęte do `docker compose down`.
- `OLLAMA_NO_CLOUD=1` wyłącza w Ollamie funkcje chmurowe – działa wyłącznie lokalny model.
- Mailpit to skrzynka testowa: przechowuje wiadomości tylko w kontenerze i nikomu ich nie przekazuje. Porty są dostępne tylko z `localhost`.
- Swagger UI ładuje swoje pliki JS/CSS z CDN, więc przeglądarka potrzebuje dostępu do internetu.

## Ponowne uruchomienie i zatrzymanie

```bash
docker compose down      # zatrzymuje projekt, model zostaje w wolumenie
docker compose up -d     # ponowny start bez pobierania modelu
docker compose down -v   # usuwa także wolumen z modelem (kolejny start pobierze go ponownie)
```

Wiadomości w Mailpit znikają po `docker compose down`.

## Rozwiązywanie problemów

- **Zajęty port 8000 lub 8025** – uruchom z innymi portami, np. `ROUTER_API_PORT=8100 ROUTER_MAILPIT_PORT=8125 docker compose up -d` (PowerShell: `$env:ROUTER_API_PORT=8100; docker compose up -d`).
- **Pierwszy start trwa długo** – postęp pobierania modelu: `docker compose logs -f api`. Obraz Ollamy pobiera Docker (widać to w wyniku `docker compose up -d`).
- **`up -d` kończy się błędem `dependency failed to start`** – `docker compose logs api` pokazuje zdarzenie `startup_failed` z etapem (np. brak sieci przy pobieraniu modelu, za mało miejsca). Po usunięciu przyczyny wystarczy ponownie `docker compose up -d`.
- **Brak pamięci** – model potrzebuje ok. 6 GB RAM w Dockerze (Docker Desktop → Settings → Resources).
- **Stan usług** – `docker compose ps -a` (`api` powinno być `healthy`, `ready` – `Exited (0)`).
- **Inny model** – zmienna `ROUTER_MODEL` (np. `ROUTER_MODEL=llama3.2:3b docker compose up -d`) pobierze i użyje innego tagu Ollamy. Wyniki w tym README dotyczą domyślnego modelu.
