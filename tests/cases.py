"""Debug set S01-S10 (Swagger examples S01-S08 plus S09-S10). Expected codes follow the routing policy in README.
The model never sees `expected`."""

CASES = {
    "S01": {"message": "Nie działa mi komputer.", "expected": "help-desk"},
    "S02": {"message": "Nie działa sieć w całym budynku.", "expected": "it"},
    "S03": {"message": "Chciałbym zgłosić urlop na jutro.", "expected": "kadry"},
    "S04": {"message": "Chciałbym zapytać o etap rekrutacji na stanowisko pracownika administracji.",
            "expected": "human-resources"},
    "S05": {"message": "Czy ktoś znalazł mój parasol?", "expected": "other"},
    "S06": {"message": "Nie mogę zalogować się do systemu urlopowego. Proszę o pomoc z dostępem.",
            "expected": "help-desk"},
    "S07": {"message": "Mogę już zalogować się do systemu. Proszę o korektę liczby dni urlopu.", "expected": "kadry"},
    "S08": {"message": "Chciałbym aplikować na stanowisko w dziale IT.", "expected": "human-resources"},
    "S09": {"message": "Proszę o pomoc w organizacji szkolenia dla nowych pracowników sekretariatu.",
            "expected": "human-resources"},
    "S10": {"message": "Kto może przygotować aneks do mojej umowy po zmianie wymiaru etatu?", "expected": "kadry"},
}
