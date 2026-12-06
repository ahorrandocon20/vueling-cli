"""Cliente HTTP para vueling.com: sesión anónima en ams.vueling.com y búsqueda GraphQL.

Flujo (descubierto con ingeniería inversa sobre el bundle JS de tickets.vueling.com):

1. POST a `asm/v1/Auth` con el profileId público de la web → JWT anónimo
   válido ~20 minutos. Sin cuenta, sin cookies de navegador.
2. POST a `avy/v1/graphql` con la query `GetAvy` (la misma que lanza el motor
   de reserva al listar vuelos de un día): pide una ruta y una fecha, y
   devuelve cada journey con horarios, duración, terminales y fares.
3. `search_flights_batch` repite ese GraphQL para varias rutas en una sola
   sesión: la auth se paga una vez y cada hilo reutiliza el token.

Horas: los `designator` de la respuesta van en hora local de cada aeropuerto
pero serializados con una "Z" falsa; `legInfo.departureTimeUtc/arrivalTimeUtc`
es el UTC real. El calendario público (`apiw.vueling.com`) devuelve horas en
UTC, no en local — no mezclar fuentes.

Reintentos (mismo patrón que alsa-cli y renfe-cli): hasta 3 intentos por
petición, 1 s y 2 s de pausa, solo para errores 5xx y conexiones caídas.
Nunca para bloqueos (403/429) ni timeouts. Cada petición que se recupera tras
reintentar queda en la lista `retries` de la respuesta.
"""

from __future__ import annotations

import threading
import time
from datetime import date, datetime

from curl_cffi import requests as curl_requests
from curl_cffi.requests.exceptions import RequestException, Timeout

from vueling.exceptions import (
    VuelingAuthError,
    VuelingBlockedError,
    VuelingConnectionError,
    VuelingError,
    VuelingParseError,
    VuelingTimeoutError,
)
from vueling.models import CheapestFare, VuelingFlight

AUTH_URL = "https://ams.vueling.com/asm/v1/Auth"
GRAPHQL_URL = "https://ams.vueling.com/avy/v1/graphql"
BEST_PRICES_URL = "https://apiw.vueling.com/api/v1/bestPrices"
BOOKING_URL = "https://tickets.vueling.com/booking/flightSearch"
# profileId del motor de reserva, público en el bundle JS de tickets.vueling.com
PROFILE_ID = "e8ffa738-cb67-4a02-b501-9bfd975a4b65"
CULTURE = "es-ES"
CURRENCY = "EUR"
MAX_ADULTS = 9  # máximo del buscador de vueling.com
MAX_CHEAPEST_MONTHS = 15  # monthsToQuery del calendario de la web
MAX_PARALLEL_ROUTES = 5  # rutas en vuelo a la vez en batch, el tope ya validado por tripes

REQUEST_TIMEOUT = 60  # segundos
RETRY_Pauses = (1.0, 2.0)  # segundos antes del segundo y tercer intento
RETRY_STATUSES = (500, 502, 503, 504)
TOKEN_MARGIN_SECONDS = 60  # se renueva el JWT un minuto antes de caducar

# La query que el motor de reserva manda al listar los vuelos de un día,
# copiada tal cual del bundle (los espacios dobles van en el original).
GET_AVY_QUERY = """query GetAvy($requestAVY:AvailabilityRequestGraphQLInput!){ amsAvy (amsAvailabilityRequest  : $requestAVY) {
    currencyCode,
      trips {
        trips {
        journeysAvailableByMarket  {
            key,
          value{
                journeyKey,
                segments {
                    carrierCodeShare,
                    segmentType,
                    segmentKey,
                    identifier {
                        carrierCode,
                        identifier
                    },
                    designator{
                        arrival,
                        departure,
                        destination,
                        origin
                    },
                    segmentDuration,
                    legs {
                        legKey,
                        legInfo {
                            operatingCarrier,
                            operatedByText,
                            departureTerminal,
                            arrivalTerminal,
                            arrivalTimeUtc,
                            departureTimeUtc,
                            departureTimeVariant,
                            lid,
                            sold
                        },
                        ssrs {
                            available,
                            ssrNestCode
                        }
                    },
                },designator{
                    arrival,
                    departure,
                    destination,
                    origin
                },
                fares{
                    fareAvailabilityKey,
                    fareSellKey,
                    details {
                        serviceBundleSetCode,
                        bundleReferences,
                        reference,
                        availableCount
                    }
                },
                flightType,
                duration,
                connectionTime
            }
        }
      }
    },
    faresAvailable {
      value {
            fares {
                productClass,
                classOfService,
                fareBasisCode,
                passengerFares {
                    amsFareAmount
                },
                reference,
                ruleNumber
            },
            fareAvailabilityKey
      }
    },
    bundleOffers {
        key,
        value {
            bundlePrices{
                totalPrice, taxTotal, feePrice, passengerType,
                program {
                    code, level
                },
                bundleSsrPrices {
                    bundleSsrPrice, taxTotal, ssrCode
                }
            }, bundleCode
        }
    }
 }
}"""

# la API responde "No valid markets" cuando la ruta no la opera Vueling
# (o no tiene vuelos directos): es un resultado vacío, no un error
NO_MARKETS_MESSAGE = "No valid markets for request."

# caché del JWT anónimo: (token, instante monotónico en que caduca)
_token_state: tuple[str, float] | None = None


def search_flights(
    origin_iata: str,
    destination_iata: str,
    travel_date: str,
    adults: int = 1,
) -> tuple[list[VuelingFlight], list[dict], str]:
    """Busca los vuelos directos de Vueling entre dos aeropuertos en una fecha.

    Returns:
        Tupla de (vuelos ordenados por hora de salida, lista de reintentos,
        shop_url para comprar en vueling.com con la búsqueda prellenada).

    Raises:
        VuelingAuthError: la sesión anónima no se pudo abrir.
        VuelingBlockedError: Akamai bloqueó la petición.
        VuelingConnectionError: no se pudo conectar tras reintentos.
        VuelingParseError: la respuesta no se pudo interpretar.
        VuelingError: la API rechazó la búsqueda (p. ej. fecha pasada).
    """
    retries: list[dict] = []
    session = curl_requests.Session()
    session.impersonate = "chrome"

    token = _auth_token(session)
    response = _request_with_retries(
        session,
        "POST",
        GRAPHQL_URL,
        "search",
        retries,
        json=_graphql_payload(origin_iata, destination_iata, travel_date, adults),
        headers={"accept": "application/json", "authorization": f"Bearer {token}"},
    )
    flights = _flights_from_response(response, origin_iata, destination_iata)
    flights.sort(key=lambda flight: flight.departure)
    return flights, retries, shop_url(origin_iata, destination_iata, travel_date, adults)


def search_flights_batch(
    routes: list[tuple[str, str]],
    travel_date: str,
    adults: int = 1,
) -> tuple[list[tuple[str, str, list[VuelingFlight]]], list[dict], list[dict]]:
    """Busca los vuelos directos de varias rutas en una fecha con una sola sesión.

    La auth anónima se paga una vez; cada hilo abre su propia sesión HTTP y
    reutiliza el token. Un bloqueo (403/429) detiene las rutas pendientes:
    quedan como fallidas y se devuelve el resto del resultado, como hace
    renfe-cli con sus lotes de tarifas.

    Returns:
        Tupla de (rutas en el orden pedido con sus vuelos, rutas fallidas
        {"route", "error"}, reintentos).

    Raises:
        VuelingAuthError: la sesión anónima no se pudo abrir.
    """
    if not routes:
        raise VuelingError("se necesita al menos una ruta para batch")
    unique: list[tuple[str, str]] = list(dict.fromkeys(routes))
    retries: list[dict] = []

    auth_session = curl_requests.Session()
    auth_session.impersonate = "chrome"
    token = _auth_token(auth_session)

    pending: list[tuple[str, str]] = list(unique)
    results: dict[tuple[str, str], list[VuelingFlight]] = {}
    failures: dict[tuple[str, str], str] = {}
    lock = threading.Lock()
    stopped = threading.Event()
    bug: Exception | None = None

    def worker() -> None:
        nonlocal bug
        session = curl_requests.Session()
        session.impersonate = "chrome"
        while not stopped.is_set():
            with lock:
                if not pending:
                    return
                origin, dest = pending.pop(0)
            try:
                response = _request_with_retries(
                    session,
                    "POST",
                    GRAPHQL_URL,
                    f"search {origin}-{dest}",
                    retries,
                    json=_graphql_payload(origin, dest, travel_date, adults),
                    headers={"accept": "application/json", "authorization": f"Bearer {token}"},
                )
                flights = _flights_from_response(response, origin, dest)
                flights.sort(key=lambda flight: flight.departure)
            except VuelingBlockedError:
                stopped.set()
                with lock:
                    failures[(origin, dest)] = "Vueling bloqueó la petición (403/429); espera antes de reintentar"
            except VuelingError as e:
                with lock:
                    failures[(origin, dest)] = str(e)
            except Exception as e:  # noqa: BLE001 — un bug se relanza en el hilo principal
                with lock:
                    if bug is None:
                        bug = e
                stopped.set()
                return
            else:
                with lock:
                    results[(origin, dest)] = flights

    workers = [
        threading.Thread(target=worker, name=f"vueling-batch-{n}", daemon=True)
        for n in range(max(1, min(MAX_PARALLEL_ROUTES, len(pending))))
    ]
    for worker_thread in workers:
        worker_thread.start()
    for worker_thread in workers:
        worker_thread.join()
    if bug is not None:
        raise bug

    ordered = [(origin, dest, results.get((origin, dest), [])) for origin, dest in unique]
    failed = [
        {
            "route": f"{origin}:{dest}",
            "error": failures.get(
                (origin, dest), "no consultada: Vueling bloqueó una petición anterior"
            ),
        }
        for origin, dest in unique
        if (origin, dest) not in results
    ]
    return ordered, failed, retries


def cheapest_fares(
    origin_iata: str,
    destination_iatas: list[str],
    months: int = 12,
) -> tuple[list[CheapestFare], list[dict]]:
    """La tarifa más barata por ruta en los próximos meses, en una sola llamada.

    Es el equivalente al fare finder de Ryanair: pide un origen y varios
    destinos y devuelve el mínimo por destino. Los destinos sin vuelos no
    aparecen en la respuesta.
    """
    if not destination_iatas:
        raise VuelingError("se necesita al menos un destino para cheapest")
    retries: list[dict] = []
    session = curl_requests.Session()
    session.impersonate = "chrome"
    params = {
        "originCode": origin_iata,
        "destinationCodes": ",".join(destination_iatas),
        "currencyCode": CURRENCY,
        "months": months,
        "startDate": date.today().isoformat(),
    }
    response = _request_with_retries(
        session, "GET", BEST_PRICES_URL, "bestPrices", retries, params=params
    )
    fares = _cheapest_from_response(response, origin_iata)
    fares.sort(key=lambda fare: fare.price_eur)
    return fares, retries


def shop_url(origin_iata: str, destination_iata: str, travel_date: str, adults: int) -> str:
    """Enlace a la búsqueda en vueling.com con origen, destino y fecha prellenados."""
    return (
        f"{BOOKING_URL}?o={origin_iata}&d={destination_iata}"
        f"&dd={travel_date}&rd=&adt={adults}&chd=0&inf=0&cur={CURRENCY}"
    )


def _auth_token(session: curl_requests.Session) -> str:
    """JWT anónimo, cacheado en memoria hasta un minuto antes de caducar."""
    global _token_state
    if _token_state is not None and _token_state[1] - TOKEN_MARGIN_SECONDS > time.monotonic():
        return _token_state[0]

    retries: list[dict] = []
    response = _request_with_retries(
        session, "POST", AUTH_URL, "auth", retries, json={"profileId": PROFILE_ID}
    )
    try:
        payload = response.json()
        token = payload["accessToken"]
        expires_in = float(payload["expiration"])
    except (ValueError, KeyError, TypeError) as e:
        raise VuelingAuthError(f"HTTP {response.status_code}, respuesta inesperada") from e
    _token_state = (token, time.monotonic() + expires_in)
    return token


def _graphql_payload(origin: str, destination: str, travel_date: str, adults: int) -> dict:
    return {
        "query": GET_AVY_QUERY,
        "variables": {
            "requestAVY": {
                "request": {
                    "criteria": [{"origin": origin, "destination": destination, "date": travel_date}],
                    "cultureCode": CULTURE,
                    "currencyCode": CURRENCY,
                    "flightType": "ALL",
                    "itineraryType": "ONE_WAY",
                    "maxConnections": 0,  # solo directos, como hace tripES con Ryanair
                    "passengers": [{"count": adults, "type": "Adult"}],
                    "serviceCode": "Search1Day",
                    "servicesToRequest": [],
                    "bundleControlFilter": 2,
                },
                "trackingPoint": "BBV",
            }
        },
    }


def _flights_from_response(
    response: curl_requests.Response, origin: str, destination: str
) -> list[VuelingFlight]:
    """Decodifica la respuesta de GetAvy; un journey corrupto no tumba el resto."""
    try:
        doc = response.json()
    except ValueError as e:
        raise VuelingParseError(f"no-JSON, HTTP {response.status_code}") from e

    ams = (doc.get("data") or {}).get("amsAvy")
    if ams is None:
        errors = doc.get("errors") or []
        message = errors[0].get("message", "") if errors else ""
        if message == NO_MARKETS_MESSAGE:
            return []
        if message:
            raise VuelingError(message)
        raise VuelingParseError("amsAvy vacío y sin errores")

    fares_by_key: dict[str, list] = {}
    for entry in ams.get("faresAvailable") or []:
        value = entry.get("value") or {}
        fares_by_key[value.get("fareAvailabilityKey") or ""] = value.get("fares") or []

    journeys: list[dict] = []
    for trip in ams.get("trips") or []:
        for inner in trip.get("trips") or []:
            for market in inner.get("journeysAvailableByMarket") or []:
                journeys.extend(market.get("value") or [])

    flights: list[VuelingFlight] = []
    malformed = 0
    for journey in journeys:
        flight = _flight_from_journey(journey, fares_by_key)
        if flight is None:
            malformed += 1
        else:
            flights.append(flight)
    if journeys and malformed == len(journeys):
        raise VuelingParseError(f"ninguno de los {len(journeys)} journeys se pudo interpretar")
    return flights


def _flight_from_journey(journey: dict, fares_by_key: dict[str, list]) -> VuelingFlight | None:
    segments = journey.get("segments") or []
    if len(segments) != 1:
        return None  # con maxConnections=0 no deberían llegar conexiones
    segment = segments[0]
    legs = segment.get("legs") or []
    leg_info = (legs[0].get("legInfo") or {}) if legs else {}
    identifier = segment.get("identifier") or {}
    designator = journey.get("designator") or segment.get("designator") or {}
    if not designator.get("departure") or not designator.get("arrival"):
        return None

    cheapest = _cheapest_fare(journey, fares_by_key)
    if cheapest is None:
        return None  # sin fares disponibles: no reservable

    price_eur, product_class, class_of_service = cheapest
    return VuelingFlight(
        flight_number=f"{identifier.get('carrierCode', '')}{identifier.get('identifier', '')}",
        carrier=identifier.get("carrierCode", ""),
        operated_by=leg_info.get("operatedByText") or "",
        origin=designator.get("origin", ""),
        destination=designator.get("destination", ""),
        departure=_local_datetime(designator["departure"]),
        arrival=_local_datetime(designator["arrival"]),
        departure_utc=_local_datetime(leg_info.get("departureTimeUtc")),
        arrival_utc=_local_datetime(leg_info.get("arrivalTimeUtc")),
        duration_minutes=_int_or(journey.get("duration"), 0),
        price_eur=price_eur,
        currency=CURRENCY,
        product_class=product_class,
        class_of_service=class_of_service,
        departure_terminal=leg_info.get("departureTerminal") or "",
        arrival_terminal=leg_info.get("arrivalTerminal") or "",
    )


def _cheapest_fare(journey: dict, fares_by_key: dict[str, list]) -> tuple[float, str, str] | None:
    """El mínimo amsFareAmount de un journey, con su productClass y clase.

    Un journey encaja con sus fares por `fareAvailabilityKey`; cada fare trae
    una lista de precios por tipo de pasajero y nos quedamos con el primero
    (todos los journeys de una misma key comparten importe por pasajero).
    """
    best: tuple[float, str, str] | None = None
    for reference in journey.get("fares") or []:
        for fare in fares_by_key.get(reference.get("fareAvailabilityKey") or "", []):
            passenger_fares = fare.get("passengerFares") or []
            if not passenger_fares:
                continue
            amount = passenger_fares[0].get("amsFareAmount")
            if amount is None:
                continue
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                continue
            if best is None or amount < best[0]:
                best = (amount, fare.get("productClass") or "", fare.get("classOfService") or "")
    return best


def _cheapest_from_response(response: curl_requests.Response, origin: str) -> list[CheapestFare]:
    try:
        doc = response.json()
    except ValueError as e:
        raise VuelingParseError(f"no-JSON, HTTP {response.status_code}") from e
    entries = (doc.get("bestPrices") or {}).get("value") or []
    if not isinstance(entries, list):
        raise VuelingParseError("bestPrices.value no es una lista")

    fares: list[CheapestFare] = []
    malformed = 0
    for entry in entries:
        try:
            integer = int(entry["integerPartPrice"])
            decimal = int(entry.get("decimalPartPrice") or 0)
            fares.append(
                CheapestFare(
                    origin=origin,
                    destination=entry["destinationCode"],
                    departure_date=(entry["departureDate"] or "")[:10],
                    price_eur=round(integer + decimal / 100, 2),
                    is_direct=bool(entry.get("isDirect", False)),
                )
            )
        except (KeyError, TypeError, ValueError):
            malformed += 1
    if entries and malformed == len(entries):
        raise VuelingParseError(f"ninguna de las {len(entries)} tarifas se pudo interpretar")
    return fares


def _local_datetime(value: str | None) -> datetime:
    """Parsea "2026-12-20T18:35:00.000Z" como hora naive.

    La "Z" es falsa en los designator (van en hora local del aeropuerto) y
    verdadera en legInfo; en ambos casos el valor que queremos es la parte
    literal, así que se descarta la marca de zona.
    """
    if not value:
        return datetime.min
    return datetime.fromisoformat(value.replace("Z", ""))


def _int_or(value: object, default: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _request_with_retries(
    session: curl_requests.Session,
    method: str,
    url: str,
    label: str,
    retries_log: list[dict],
    **kwargs,
) -> curl_requests.Response:
    """Hace una petición con hasta 3 intentos, igual que alsa-cli.

    Reintenta solo errores 5xx y conexiones caídas; bloqueos (403/429) y
    timeouts paran al primer intento. Si un reintento acaba bien, queda
    anotado en `retries_log`.
    """
    errors: list[str] = []
    max_tries = len(RETRY_Pauses) + 1

    for attempt in range(1, max_tries + 1):
        try:
            if method == "GET":
                resp = session.get(url, timeout=REQUEST_TIMEOUT, **kwargs)
            else:
                resp = session.post(url, timeout=REQUEST_TIMEOUT, **kwargs)
        except Timeout as e:
            raise VuelingTimeoutError(REQUEST_TIMEOUT) from e
        except RequestException as e:
            errors.append(f"connection dropped ({type(e).__name__})")
        else:
            if resp.status_code in (403, 429):
                raise VuelingBlockedError()
            if resp.status_code not in RETRY_STATUSES:
                if errors:
                    retries_log.append({"request": label, "tries": attempt, "errors": errors})
                return resp
            errors.append(f"server error ({resp.status_code})")

        if attempt < max_tries:
            time.sleep(RETRY_Pauses[attempt - 1])

    raise VuelingConnectionError(f"{label} falló tras {max_tries} intentos ({errors[-1]})")
