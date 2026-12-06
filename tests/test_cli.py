"""Tests offline de los comandos `vueling search` y `vueling cheapest`."""

import json
from datetime import datetime

import pytest
from typer.testing import CliRunner

from vueling import cli
from vueling.models import CheapestFare, VuelingFlight


def _flight(number="VY1008", price=59.99) -> VuelingFlight:
    return VuelingFlight(
        flight_number=number,
        carrier="VY",
        operated_by="IBERIA",
        origin="BCN",
        destination="MAD",
        departure=datetime(2026, 12, 20, 18, 35),
        arrival=datetime(2026, 12, 20, 20, 0),
        departure_utc=datetime(2026, 12, 20, 17, 35),
        arrival_utc=datetime(2026, 12, 20, 19, 0),
        duration_minutes=85,
        price_eur=price,
        currency="EUR",
        product_class="BA",
        class_of_service="Z",
        departure_terminal="1",
        arrival_terminal="4",
    )


RETRIES = [{"request": "search", "tries": 2, "errors": ["server error (500)"]}]
SHOP = "https://tickets.vueling.com/booking/flightSearch?o=BCN&d=MAD&dd=2026-12-20"


@pytest.fixture
def fake_search(monkeypatch):
    calls: list[tuple] = []

    def search(*args):
        calls.append(args)
        return [_flight()], RETRIES, SHOP

    monkeypatch.setattr(cli, "search_flights", search)
    return calls


@pytest.fixture
def fake_cheapest(monkeypatch):
    calls: list[tuple] = []

    def cheapest(*args):
        calls.append(args)
        return [
            CheapestFare("MAD", "IBZ", "2026-12-07", 37.0, True),
            CheapestFare("MAD", "BCN", "2027-02-09", 51.0, True),
        ], []

    monkeypatch.setattr(cli, "cheapest_fares", cheapest)
    return calls


@pytest.fixture
def fake_batch(monkeypatch):
    calls: list[tuple] = []

    def batch(*args):
        calls.append(args)
        return (
            [("BCN", "MAD", [_flight()]), ("MAD", "LPA", [])],
            [{"route": "TFN:GMZ", "error": "No valid markets for request."}],
            RETRIES,
        )

    monkeypatch.setattr(cli, "search_flights_batch", batch)
    return calls


def _run(*args: str):
    return CliRunner().invoke(cli.app, list(args))


def test_search_json_tiene_vuelos_enlace_y_reintentos(fake_search):
    result = _run("search", "bcn", "mad", "-d", "2026-12-20", "--adults", "2", "--format", "json")

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert fake_search == [("BCN", "MAD", "2026-12-20", 2)]
    assert payload["count"] == 1
    flight = payload["flights"][0]
    assert flight["flight_number"] == "VY1008"
    assert flight["departure"] == "2026-12-20T18:35:00"
    assert flight["price_eur"] == 59.99
    assert payload["shop"]["url"] == SHOP
    assert payload["retries"] == RETRIES


def test_search_texto_muestra_el_enlace(fake_search):
    result = _run("search", "BCN", "MAD", "-d", "2026-12-20")

    assert result.exit_code == 0
    assert "VY1008" in result.stdout
    assert "comprar:" in result.stdout


def test_search_valida_los_argumentos(fake_search):
    cases = [
        (("search", "BC", "MAD", "-d", "2026-12-20"), "código de origen inválido"),
        (("search", "BCN", "MAD", "-d", "20/12/2026"), "fecha inválida"),
        (("search", "BCN", "MAD", "-d", "2026-12-20", "-a", "0"), "número de adultos inválido"),
        (("search", "BCN", "MAD", "-d", "2026-12-20", "--format", "yaml"), "formato desconocido"),
    ]
    for args, message in cases:
        result = _run(*args)
        assert result.exit_code == 1
        assert message in json.loads(result.stderr)["error"]["message"]


def test_search_error_de_la_api_sale_por_stderr(fake_search, monkeypatch):
    def boom(*args):
        raise cli.VuelingError("Vueling rechazó la búsqueda")

    monkeypatch.setattr(cli, "search_flights", boom)
    result = _run("search", "BCN", "MAD", "-d", "2026-12-20", "--format", "json")

    assert result.exit_code == 1
    assert "rechazó la búsqueda" in json.loads(result.stderr)["error"]["message"]


def test_cheapest_json(fake_cheapest):
    result = _run(
        "cheapest", "mad", "--destinations", "bcn, pmi, ibz", "--months", "3", "--format", "json"
    )

    assert result.exit_code == 0
    assert fake_cheapest == [("MAD", ["BCN", "PMI", "IBZ"], 3)]
    payload = json.loads(result.stdout)
    assert payload["count"] == 2
    assert payload["cheapest"][0] == {
        "origin": "MAD",
        "destination": "IBZ",
        "departure_date": "2026-12-07",
        "price_eur": 37.0,
        "is_direct": True,
    }
    assert "no es el precio de una fecha concreta" in payload["note"]


def test_cheapest_valida_meses_y_destinos(fake_cheapest):
    cases = [
        (("cheapest", "MAD", "--destinations", ""), "al menos un destino"),
        (("cheapest", "MAD", "--destinations", "PMI", "--months", "20"), "meses inválidos"),
    ]
    for args, message in cases:
        result = _run(*args)
        assert result.exit_code == 1
        assert message in json.loads(result.stderr)["error"]["message"]


# --- batch ------------------------------------------------------------------------


def test_batch_json_lista_rutas_enlaces_y_fallidas(fake_batch):
    result = _run(
        "batch", "bcn:mad, mad:lpa, tfn:gmz", "-d", "2026-12-20", "--adults", "2", "--format", "json"
    )

    assert result.exit_code == 0
    assert fake_batch == [([("BCN", "MAD"), ("MAD", "LPA"), ("TFN", "GMZ")], "2026-12-20", 2)]
    payload = json.loads(result.stdout)
    assert payload["count"] == 1
    assert [route["count"] for route in payload["routes"]] == [1, 0]
    flight = payload["routes"][0]["flights"][0]
    assert flight["flight_number"] == "VY1008"
    assert "o=BCN&d=MAD&dd=2026-12-20" in payload["routes"][0]["shop"]["url"]
    assert "&adt=2" in payload["routes"][0]["shop"]["url"]
    assert "o=MAD&d=LPA" in payload["routes"][1]["shop"]["url"]
    assert payload["failed"] == [{"route": "TFN:GMZ", "error": "No valid markets for request."}]
    assert payload["retries"] == RETRIES


def test_batch_texto_muestra_rutas_y_fallidas(fake_batch):
    result = _run("batch", "BCN:MAD,MAD:LPA", "-d", "2026-12-20")

    assert result.exit_code == 0
    assert "BCN → MAD" in result.stdout
    assert "59.99" in result.stdout
    assert "mínimo del lote: BCN → MAD a 59.99 €" in result.stdout


def test_batch_valida_las_rutas(fake_batch):
    cases = [
        (("batch", "BCN", "-d", "2026-12-20"), "código de destino inválido"),
        (("batch", "BCNMAD", "-d", "2026-12-20"), "código de origen inválido"),
        (("batch", "BCN:MAD,MAD:BCN", "-d", "2026-12-20", "--format", "yaml"), "formato desconocido"),
        (("batch", "BCN:BCN", "-d", "2026-12-20"), "origen y destino son el mismo"),
        (("batch", "BCN:MAD", "-d", "20/12/2026"), "fecha inválida"),
    ]
    for args, message in cases:
        result = _run(*args)
        assert result.exit_code == 1
        assert message in json.loads(result.stderr)["error"]["message"]


def test_batch_error_de_la_api_sale_por_stderr(fake_batch, monkeypatch):
    def boom(*args):
        raise cli.VuelingError("Vueling bloqueó la petición")

    monkeypatch.setattr(cli, "search_flights_batch", boom)
    result = _run("batch", "BCN:MAD", "-d", "2026-12-20", "--format", "json")

    assert result.exit_code == 1
    assert "bloqueó la petición" in json.loads(result.stderr)["error"]["message"]
