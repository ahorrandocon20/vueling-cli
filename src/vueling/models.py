"""Modelos de datos: un vuelo de Vueling y la tarifa mínima de una ruta."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class VuelingFlight:
    """Un vuelo directo de Vueling en una fecha, con su tarifa más barata.

    `departure` y `arrival` están en hora local del aeropuerto (la misma
    convención que los paneles del terminal). `departure_utc` y
    `arrival_utc` son la hora real en UTC según el motor de reserva, útiles
    para no confundir la península con Canarias. El precio es por pasajero
    adulto, tal como lo cobra el motor en el momento de la búsqueda.
    """

    flight_number: str
    carrier: str  # código de la compañía que lo vende, p. ej. "VY"
    operated_by: str  # "IBERIA EXPRESS FOR IBERIA" para los code-share
    origin: str
    destination: str
    departure: datetime
    arrival: datetime
    departure_utc: datetime
    arrival_utc: datetime
    duration_minutes: int
    price_eur: float
    currency: str
    product_class: str  # "BB" (Basic), "BA", etc.
    class_of_service: str  # clase de reserva de la tarifa más barata
    departure_terminal: str
    arrival_terminal: str

    def to_dict(self) -> dict:
        return {
            "flight_number": self.flight_number,
            "carrier": self.carrier,
            "operated_by": self.operated_by,
            "origin": self.origin,
            "destination": self.destination,
            "departure": self.departure.isoformat(),
            "arrival": self.arrival.isoformat(),
            "departure_utc": self.departure_utc.isoformat(),
            "arrival_utc": self.arrival_utc.isoformat(),
            "duration_minutes": self.duration_minutes,
            "price_eur": round(self.price_eur, 2),
            "currency": self.currency,
            "product_class": self.product_class,
            "class_of_service": self.class_of_service,
            "departure_terminal": self.departure_terminal,
            "arrival_terminal": self.arrival_terminal,
        }


@dataclass(frozen=True)
class CheapestFare:
    """La tarifa más barata de una ruta en los próximos meses."""

    origin: str
    destination: str
    departure_date: str  # YYYY-MM-DD del día más barato encontrado
    price_eur: float
    is_direct: bool

    def to_dict(self) -> dict:
        return {
            "origin": self.origin,
            "destination": self.destination,
            "departure_date": self.departure_date,
            "price_eur": self.price_eur,
            "is_direct": self.is_direct,
        }
