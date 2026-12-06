"""Tests offline del cliente de core.py: auth, GraphQL y bestPrices, sin red."""

import json
from pathlib import Path

import pytest

from vueling import core
from vueling.core import cheapest_fares, search_flights
from vueling.exceptions import (
    VuelingAuthError,
    VuelingError,
    VuelingParseError,
)

FIXTURES = Path(__file__).parent / "fixtures"

AUTH_OK = json.dumps({"tokenType": "Bearer", "accessToken": "tok", "expiration": 1199})
PAST_DATE_ERROR = json.dumps(
    {
        "errors": [
            {"message": "At least one requested departure date is in the past. Please use today or future dates."}
        ],
        "data": {"amsAvy": None},
    }
)
EMPTY_AMS = json.dumps({"data": {"amsAvy": None}})


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    def json(self) -> dict:
        if not self.text.strip():
            raise ValueError("cuerpo vacío")
        return json.loads(self.text)


class FakeVueling:
    """Sesión falsa de curl_cffi: responde por URL y guarda las peticiones."""

    def __init__(self, graphql_failures: list[int] | None = None):
        self.impersonate = ""
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[tuple[str, dict]] = []
        self.graphql_failures = list(graphql_failures or [])

    def _auth(self) -> FakeResponse:
        return FakeResponse(200, AUTH_OK)

    def _graphql(self, payload: dict) -> FakeResponse:
        if self.graphql_failures:
            return FakeResponse(self.graphql_failures.pop(0), "boom")
        criteria = payload["variables"]["requestAVY"]["request"]["criteria"][0]
        route = (criteria["origin"], criteria["destination"])
        date = criteria["date"]
        if date == "2020-01-10":
            return FakeResponse(200, PAST_DATE_ERROR)
        if route == ("BCN", "MAD"):
            return FakeResponse(200, _fixture("graphql_bcn_mad.json"))
        if route == ("MAD", "LPA"):
            return FakeResponse(200, _fixture("graphql_mad_lpa.json"))
        if route == ("BJZ", "SDR"):
            return FakeResponse(200, _fixture("graphql_no_markets.json"))
        return FakeResponse(200, EMPTY_AMS)

    def post(self, url, **kwargs) -> FakeResponse:
        self.posts.append((url, kwargs))
        if url == core.AUTH_URL:
            return self._auth()
        if url == core.GRAPHQL_URL:
            return self._graphql(kwargs["json"])
        return FakeResponse(404, "{}")

    def get(self, url, **kwargs) -> FakeResponse:
        self.gets.append((url, kwargs))
        if url == core.BEST_PRICES_URL:
            params = kwargs.get("params") or {}
            if params.get("originCode") == "MAD":
                return FakeResponse(200, _fixture("bestprices_mad.json"))
            return FakeResponse(200, json.dumps({"bestPrices": {"value": []}}))
        return FakeResponse(404, "{}")


@pytest.fixture
def fake_vueling(monkeypatch) -> FakeVueling:
    """Instala la sesión falsa (una por test) y limpia el JWT cacheado."""
    session = FakeVueling()
    monkeypatch.setattr(core.curl_requests, "Session", lambda: session)
    monkeypatch.setattr(core, "_token_state", None)
    return session


# --- search_flights --------------------------------------------------------------


def test_search_flights_batch_todas_las_rutas_y_una_sola_auth(fake_vueling):
    routes = [("BCN", "MAD"), ("MAD", "LPA"), ("BJZ", "SDR"), ("BCN", "MAD")]
    ordered, failed, retries = core.search_flights_batch(routes, "2026-12-20")

    assert [(o, d) for o, d, _f in ordered] == [("BCN", "MAD"), ("MAD", "LPA"), ("BJZ", "SDR")]
    assert failed == []
    assert retries == []
    by_route = {(o, d): f for o, d, f in ordered}
    assert [f.flight_number for f in by_route[("BCN", "MAD")]] == ["VY5008", "VY1008", "VY5100"]
    assert by_route[("MAD", "LPA")][0].flight_number == "VY5403"
    assert by_route[("BJZ", "SDR")] == []  # ruta sin mercados: vacía, no fallida
    auth_calls = [url for url, _ in fake_vueling.posts if url == core.AUTH_URL]
    assert len(auth_calls) == 1


def test_search_flights_batch_aparta_las_rutas_fallidas(fake_vueling, monkeypatch):
    original = FakeVueling._graphql

    def with_bad_route(self, payload: dict) -> FakeResponse:
        criteria = payload["variables"]["requestAVY"]["request"]["criteria"][0]
        if (criteria["origin"], criteria["destination"]) == ("ZZZ", "YYY"):
            return FakeResponse(200, PAST_DATE_ERROR)
        return original(self, payload)

    monkeypatch.setattr(FakeVueling, "_graphql", with_bad_route)
    ordered, failed, _retries = core.search_flights_batch(
        [("BCN", "MAD"), ("ZZZ", "YYY")], "2026-12-20"
    )

    by_route = {(o, d): f for o, d, f in ordered}
    assert by_route[("BCN", "MAD")] != []
    assert [entry["route"] for entry in failed] == ["ZZZ:YYY"]
    assert "departure date is in the past" in failed[0]["error"]


def test_search_flights_batch_sin_rutas_es_error(fake_vueling):
    with pytest.raises(VuelingError, match="al menos una ruta"):
        core.search_flights_batch([], "2026-12-20")


def test_search_flights_batch_un_bloqueo_para_y_marca_las_pendientes(fake_vueling, monkeypatch):
    original = FakeVueling._graphql

    def with_block(self, payload: dict) -> FakeResponse:
        criteria = payload["variables"]["requestAVY"]["request"]["criteria"][0]
        if (criteria["origin"], criteria["destination"]) == ("MAD", "LPA"):
            return FakeResponse(403, "denied")
        return original(self, payload)

    monkeypatch.setattr(FakeVueling, "_graphql", with_block)
    ordered, failed, _retries = core.search_flights_batch(
        [("BCN", "MAD"), ("MAD", "LPA"), ("BJZ", "SDR")], "2026-12-20"
    )

    by_route = {(o, d): f for o, d, f in ordered}
    assert by_route[("BCN", "MAD")] != []
    # la ruta bloqueada queda fallida y la que no llegó a salir, si no llegó,
    # también; el lote nunca pierde una ruta: ordered las lista todas
    routes_failed = {entry["route"] for entry in failed}
    assert "MAD:LPA" in routes_failed
    assert routes_failed <= {"MAD:LPA", "BJZ:SDR"}


def test_search_flights_parsea_y_ordena_por_hora(fake_vueling):
    flights, retries, shop = search_flights("BCN", "MAD", "2026-12-20")

    assert [f.flight_number for f in flights] == ["VY5008", "VY1008", "VY5100"]
    assert retries == []
    first = flights[0]
    assert first.origin == "BCN" and first.destination == "MAD"
    assert (first.departure.hour, first.departure.minute) == (7, 0)
    assert (first.arrival.hour, first.arrival.minute) == (8, 25)
    assert first.duration_minutes == 85
    assert first.price_eur == 134.86
    assert first.product_class == "BB" and first.class_of_service == "VI"
    assert first.departure_terminal == "1" and first.arrival_terminal == "4"
    assert first.operated_by == "IBERIA"
    assert first.departure.tzinfo is None  # hora local del aeropuerto, sin zona
    assert "o=BCN&d=MAD&dd=2026-12-20" in shop and "&adt=1" in shop


def test_search_flights_el_mas_barato_y_el_utc_de_canarias(fake_vueling):
    flights, _, _ = search_flights("MAD", "LPA", "2026-12-20")

    flight = flights[0]
    assert flight.flight_number == "VY5403"
    assert (flight.departure.hour, flight.departure.minute) == (6, 20)
    assert (flight.arrival.hour, flight.arrival.minute) == (8, 15)
    # el UTC real del legInfo: la llegada coincide con la hora local canaria
    assert (flight.departure_utc.hour, flight.departure_utc.minute) == (5, 20)
    assert (flight.arrival_utc.hour, flight.arrival_utc.minute) == (8, 15)
    assert flight.price_eur == 124.57  # el mínimo entre las fares BB y IB
    assert flight.operated_by == "IBERIA EXPRESS FOR IBERIA"


def test_ruta_no_volada_devuelve_lista_vacia_y_enlace(fake_vueling):
    flights, retries, shop = search_flights("BJZ", "SDR", "2026-12-20")

    assert flights == []
    assert retries == []
    assert "o=BJZ&d=SDR" in shop


def test_fecha_pasada_es_error_con_el_mensaje_de_la_api(fake_vueling):
    with pytest.raises(VuelingError, match="departure date is in the past"):
        search_flights("BCN", "MAD", "2020-01-10")


def test_amsavy_nulo_sin_errores_es_error_de_lectura(fake_vueling):
    with pytest.raises(VuelingParseError, match="amsAvy vacío"):
        search_flights("ZZZ", "YYY", "2026-12-20")


def test_auth_sin_token_es_error_de_sesion(fake_vueling, monkeypatch):
    def bad_auth(url, **kwargs):
        return FakeResponse(401, json.dumps({"message": "denied"}))

    fake_vueling.post = bad_auth
    with pytest.raises(VuelingAuthError):
        search_flights("BCN", "MAD", "2026-12-20")


def test_el_token_se_pide_una_vez_y_se_cachea(fake_vueling):
    search_flights("BCN", "MAD", "2026-12-20")
    search_flights("MAD", "LPA", "2026-12-20")

    auth_calls = [url for url, _ in fake_vueling.posts if url == core.AUTH_URL]
    assert len(auth_calls) == 1


def test_un_500_recuperado_queda_en_reintentos(fake_vueling):
    fake_vueling.graphql_failures = [500]

    flights, retries, _ = search_flights("BCN", "MAD", "2026-12-20")

    assert len(flights) == 3
    assert retries == [
        {"request": "search", "tries": 2, "errors": ["server error (500)"]}
    ]


# --- cheapest_fares --------------------------------------------------------------


def test_cheapest_parsea_ordena_y_calcular_decimales(fake_vueling):
    fares, retries = cheapest_fares("MAD", ["BCN", "PMI", "IBZ"], months=2)

    assert retries == []
    assert [f.destination for f in fares] == ["IBZ", "BCN", "PMI"]
    assert fares[0].price_eur == 37.0
    assert fares[0].departure_date == "2026-12-07"
    assert fares[0].is_direct is True
    assert all(f.origin == "MAD" for f in fares)


def test_cheapest_envia_destinos_y_fecha_de_hoy(fake_vueling):
    cheapest_fares("MAD", ["BCN", "PMI", "IBZ"], months=2)

    _url, kwargs = fake_vueling.gets[0]
    params = kwargs["params"]
    assert params["originCode"] == "MAD"
    assert params["destinationCodes"] == "BCN,PMI,IBZ"
    assert params["months"] == 2
    assert params["startDate"]  # hoy en ISO


def test_cheapest_sin_destinos_es_error(fake_vueling):
    with pytest.raises(VuelingError, match="al menos un destino"):
        cheapest_fares("MAD", [])


def test_cheapest_respuesta_vacia(fake_vueling):
    fares, _ = cheapest_fares("ABC", ["MAD"], months=2)

    assert fares == []
