"""CLI de vueling-cli: búsqueda del día y mínimos por mes, en texto o JSON."""

from __future__ import annotations

import json
import sys
from datetime import datetime

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from vueling.core import (
    MAX_ADULTS,
    MAX_CHEAPEST_MONTHS,
    cheapest_fares,
    search_flights,
    search_flights_batch,
    shop_url,
)
from vueling.exceptions import VuelingError
from vueling.models import VuelingFlight

app = typer.Typer(add_completion=False, no_args_is_help=True)
console = Console()

SHOP_NEXT = (
    "La URL abre en vueling.com la lista de vuelos de esta búsqueda; "
    "elige vuelo y tarifa allí para comprar."
)


def _fail(message: str) -> None:
    print(json.dumps({"error": {"message": message}}, ensure_ascii=False), file=sys.stderr)
    raise typer.Exit(1)


def _check_iata(value: str, what: str) -> str | None:
    if len(value) != 3 or not value.isalpha():
        return f"código {what} inválido {value!r}: se esperan 3 letras, p. ej. BCN"
    return None


def _check_date(value: str) -> str | None:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return f"fecha inválida {value!r}: se espera YYYY-MM-DD, p. ej. 2026-12-20"
    return None


def _check_adults(value: int) -> str | None:
    if not 1 <= value <= MAX_ADULTS:
        return f"número de adultos inválido ({value}): vueling.com admite de 1 a {MAX_ADULTS} por reserva"
    return None


def _check_months(value: int) -> str | None:
    if not 1 <= value <= MAX_CHEAPEST_MONTHS:
        return f"meses inválidos ({value}): el calendario de Vueling cubre de 1 a {MAX_CHEAPEST_MONTHS}"
    return None


@app.command()
def search(
    origin: str = typer.Argument(metavar="ORIGEN", help="Aeropuerto de salida, p. ej. BCN"),
    destination: str = typer.Argument(metavar="DESTINO", help="Aeropuerto de llegada, p. ej. MAD"),
    date: str = typer.Option(..., "--date", "-d", help="Fecha del vuelo, YYYY-MM-DD"),
    adults: int = typer.Option(1, "--adults", "-a", help=f"Número de adultos, de 1 a {MAX_ADULTS}"),
    output_format: str = typer.Option("text", "--format", help="Salida: text o json"),
) -> None:
    """Busca los vuelos de Vueling entre dos aeropuertos en una fecha, con tarifas."""
    origin, destination = origin.upper(), destination.upper()
    if error := _check_iata(origin, "de origen"):
        _fail(error)
    if error := _check_iata(destination, "de destino"):
        _fail(error)
    if error := _check_date(date):
        _fail(error)
    if error := _check_adults(adults):
        _fail(error)
    if output_format not in ("text", "json"):
        _fail(f"formato desconocido {output_format!r}: usa text o json")

    try:
        flights, retries, shop = search_flights(origin, destination, date, adults)
    except VuelingError as e:
        _fail(str(e))

    if output_format == "json":
        payload = {
            "origin": origin,
            "destination": destination,
            "date": date,
            "adults": adults,
            "count": len(flights),
            "flights": [flight.to_dict() for flight in flights],
            "shop": {
                "url": shop,
                "prefilled": ["origin", "destination", "date", "adults"],
                "next": SHOP_NEXT,
            },
            "retries": retries,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    _print_search(origin, destination, date, flights, shop, retries)


@app.command()
def cheapest(
    origin: str = typer.Argument(metavar="ORIGEN", help="Aeropuerto de salida, p. ej. MAD"),
    destinations: str = typer.Option(
        ..., "--destinations", help="Aeropuertos de llegada separados por comas, p. ej. BCN,PMI,IBZ"
    ),
    months: int = typer.Option(12, "--months", "-m", help=f"Meses por delante, de 1 a {MAX_CHEAPEST_MONTHS}"),
    output_format: str = typer.Option("text", "--format", help="Salida: text o json"),
) -> None:
    """La tarifa más barata por destino en los próximos meses, en una sola consulta."""
    origin = origin.upper()
    dests = [d.strip().upper() for d in destinations.split(",") if d.strip()]
    if error := _check_iata(origin, "de origen"):
        _fail(error)
    if not dests:
        _fail("se necesita al menos un destino: --destinations BCN,PMI")
    for dest in dests:
        if error := _check_iata(dest, "de destino"):
            _fail(error)
    if error := _check_months(months):
        _fail(error)
    if output_format not in ("text", "json"):
        _fail(f"formato desconocido {output_format!r}: usa text o json")

    try:
        fares, retries = cheapest_fares(origin, dests, months)
    except VuelingError as e:
        _fail(str(e))

    if output_format == "json":
        payload = {
            "origin": origin,
            "destinations": dests,
            "months": months,
            "count": len(fares),
            "cheapest": [fare.to_dict() for fare in fares],
            "note": (
                "Mínimo por ruta en los próximos meses según el calendario de "
                "vueling.com; no es el precio de una fecha concreta."
            ),
            "retries": retries,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    _print_cheapest(origin, months, fares, retries)


@app.command()
def batch(
    routes: str = typer.Argument(
        metavar="RUTAS", help="Rutas ORIG:DEST separadas por comas, p. ej. BCN:MAD,BCN:TFN"
    ),
    date: str = typer.Option(..., "--date", "-d", help="Fecha de los vuelos, YYYY-MM-DD"),
    adults: int = typer.Option(1, "--adults", "-a", help=f"Número de adultos, de 1 a {MAX_ADULTS}"),
    output_format: str = typer.Option("text", "--format", help="Salida: text o json"),
) -> None:
    """Vuelos de varias rutas en una fecha, con una sola sesión anónima.

    La misma búsqueda que `search`, repetida por ruta: la auth se paga una vez
    y las rutas se reparten entre cinco hilos. Pensado para tripes.
    """
    pairs: list[tuple[str, str]] = []
    for chunk in routes.split(","):
        route = chunk.strip().upper()
        if not route:
            continue
        origin, _, dest = route.partition(":")
        if error := _check_iata(origin, "de origen"):
            _fail(error)
        if error := _check_iata(dest, "de destino"):
            _fail(error)
        if origin == dest:
            _fail(f"ruta inválida {route}: origen y destino son el mismo")
        pairs.append((origin, dest))
    if not pairs:
        _fail("se necesita al menos una ruta: BCN:MAD,BCN:TFN")
    if error := _check_date(date):
        _fail(error)
    if error := _check_adults(adults):
        _fail(error)
    if output_format not in ("text", "json"):
        _fail(f"formato desconocido {output_format!r}: usa text o json")

    try:
        results, failed, retries = search_flights_batch(pairs, date, adults)
    except VuelingError as e:
        _fail(str(e))

    if output_format == "json":
        payload = {
            "date": date,
            "adults": adults,
            "count": sum(len(flights) for _origin, _dest, flights in results),
            "routes": [
                {
                    "origin": origin,
                    "destination": dest,
                    "count": len(flights),
                    "flights": [flight.to_dict() for flight in flights],
                    "shop": {
                        "url": shop_url(origin, dest, date, adults),
                        "prefilled": ["origin", "destination", "date", "adults"],
                        "next": SHOP_NEXT,
                    },
                }
                for origin, dest, flights in results
            ],
            "failed": failed,
            "retries": retries,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    _print_batch(date, results, failed, retries)


def _print_batch(
    date: str,
    results: list[tuple[str, str, list[VuelingFlight]]],
    failed: list[dict],
    retries: list[dict],
) -> None:
    header = Text("vueling-cli ", "bold cyan")
    header.append(f"· {len(results)} rutas · {date}")
    console.print(header)

    table = Table(box=None, pad_edge=False)
    table.add_column("Ruta", style="bold")
    table.add_column("Vuelos", justify="right")
    table.add_column("Primero", style="dim")
    table.add_column("Precio mínimo", justify="right")
    cheapest: tuple[float, str] | None = None
    for origin, dest, flights in results:
        if not flights:
            table.add_row(f"{origin} → {dest}", "0", "—", "—")
            continue
        best = min(flights, key=lambda flight: flight.price_eur)
        if cheapest is None or best.price_eur < cheapest[0]:
            cheapest = (best.price_eur, f"{origin} → {dest}")
        table.add_row(
            f"{origin} → {dest}",
            str(len(flights)),
            _hm(flights[0].departure),
            f"{best.price_eur:.2f} €",
        )
    console.print(table)
    if cheapest:
        console.print(Text(f"mínimo del lote: {cheapest[1]} a {cheapest[0]:.2f} €", "green"))
    for entry in failed:
        console.print(Text(f"{entry['route']}: {entry['error']}", "yellow"))
    if retries:
        console.print(Text(f"reintentos: {len(retries)}", "dim"))


def _print_search(
    origin: str,
    destination: str,
    date: str,
    flights: list[VuelingFlight],
    shop: str,
    retries: list[dict],
) -> None:
    header = Text("vueling-cli ", "bold cyan")
    header.append(f"· {origin} → {destination} · {date}")
    console.print(header)

    if not flights:
        console.print("[dim]Vueling no opera esta ruta o no tiene vuelos directos esa fecha.[/dim]")
        return

    for i, flight in enumerate(flights, start=1):
        title = Text(f"{i} · {flight.price_eur:.2f} €", "bold")
        title.append(f" · {flight.flight_number}", "dim")
        border = "green" if i == 1 else "none"
        lines = [
            Text(f"  {flight.origin} → {flight.destination}"),
            Text(
                f"  {_hm(flight.departure)} → {_hm(flight.arrival)} · {flight.duration_minutes} min",
                "dim",
            ),
        ]
        if flight.departure_terminal or flight.arrival_terminal:
            lines.append(
                Text(
                    f"  terminales {_term(flight.departure_terminal)} → {_term(flight.arrival_terminal)}",
                    "dim",
                )
            )
        if flight.operated_by:
            lines.append(Text(f"  operado por {flight.operated_by}", "dim"))
        lines.append(
            Text(
                f"  tarifa más barata: {flight.product_class} ({flight.class_of_service})",
                "dim",
            )
        )
        console.print(
            Panel(
                Text("\n").join(lines),
                title=title,
                title_align="left",
                border_style=border,
            )
        )

    console.print(Text(f"se muestran {len(flights)} vuelos", "dim"))
    console.print(Text(f"comprar: {shop}", "dim"))
    if retries:
        console.print(Text(f"reintentos: {len(retries)}", "dim"))


def _print_cheapest(origin: str, months: int, fares: list, retries: list[dict]) -> None:
    header = Text("vueling-cli ", "bold cyan")
    header.append(f"· mínimos desde {origin} · próximos {months} meses")
    console.print(header)

    if not fares:
        console.print("[dim]Sin rutas con vuelos para esos destinos.[/dim]")
        return

    table = Table(box=None, pad_edge=False)
    table.add_column("Destino", style="bold")
    table.add_column("Día más barato", style="dim")
    table.add_column("Directo", style="dim")
    table.add_column("Precio", justify="right")
    for i, fare in enumerate(fares, start=1):
        table.add_row(
            fare.destination,
            fare.departure_date or "—",
            "sí" if fare.is_direct else "no",
            Text(f"{fare.price_eur:.2f} €", "green" if i == 1 else "default"),
        )
    console.print(table)
    if retries:
        console.print(Text(f"reintentos: {len(retries)}", "dim"))


def _hm(value: datetime) -> str:
    return value.strftime("%H:%M")


def _term(value: str) -> str:
    return f"T{value}" if value else "?"


def main() -> None:
    app()


if __name__ == "__main__":
    main()
