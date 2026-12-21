"""Test całego przepływu: jedno zgłoszenie S06 przez to samo API, którego używa użytkownik,
potem nowa wiadomość w Mailpit (To, Reply-To, treść, identyfikatory, brak duplikatu).

    docker compose exec api python -m tests.smoke

Kod wyjścia 0 tylko wtedy, gdy wszystkie sprawdzenia przeszły. Wiadomość zostaje w Mailpit do obejrzenia.
"""

import sys

from tests.e2e import CODES, fresh_sender, post_message, valid_success, verify_mail

TEXT = "Nie mogę zalogować się do systemu urlopowego. Proszę o pomoc z dostępem."
EXPECTED = "help-desk@example.com"


def main() -> int:
    sender = fresh_sender()
    result = post_message(sender, TEXT)
    rows = [("Scenariusz", "S06"), ("Identyfikator żądania", result.get("request_id")),
            ("HTTP", result.get("http_status"))]
    if not valid_success(result):
        rows.append(("Błąd", f"{result.get('error')} {result.get('reason') or ''}".strip()))
        rows.append(("Wynik testu", "BŁĄD: brak poprawnej odpowiedzi API"))
        print_rows(rows)
        return 1
    checks = verify_mail(result, sender, TEXT)
    yes = {True: "tak", False: "NIE"}
    rows += [
        ("Wywołanie narzędzia", f"{result['tool_call']['name']} × {result['tool_call']['count']} "
                                "(pole odpowiedzi API; pełny ślad w `docker compose logs api`)"),
        ("Odbiorca", f"{result['to']} ({CODES.get(result['to'])}); oczekiwany {EXPECTED}"),
        ("Nowa wiadomość w Mailpit", f"{yes[checks['found']]} {checks.get('mailpit_id', '')}"),
        ("Nagłówek To", yes[checks.get("to", False)]),
        ("Reply-To", f"{yes[checks.get('reply_to', False)]} ({sender})"),
        ("Oryginalna treść", yes[checks.get("body", False)]),
        ("Message-ID i X-Request-ID", yes[checks.get("ids", False)]),
        ("Brak Cc/Bcc", yes[checks.get("no_cc_bcc", False)]),
        ("Dokładnie jedna kopia", yes[checks["single_copy"]]),
        ("Czas odpowiedzi API", f"{result['api_ms']} ms"),
        ("Od POST do wykrycia w skrzynce", f"{checks['mail_ms']} ms" if checks["found"] else "brak"),
    ]
    passed = checks.get("ok", False) and result["to"] == EXPECTED
    rows.append(("Wynik testu", "OK" if passed else "BŁĄD"))
    print_rows(rows)
    return 0 if passed else 1


def print_rows(rows) -> None:
    for name, value in rows:
        print(f"{name:<29}{value}")


if __name__ == "__main__":
    sys.exit(main())
