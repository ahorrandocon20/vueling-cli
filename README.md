# vueling-cli

Vuelos de Vueling desde la terminal: búsqueda de un día con horarios reales
(hora de salida, llegada, duración, terminales) y tarifas, más los mínimos
por ruta de los próximos meses. Sin cuenta y sin navegador: llama a la misma
API que usa el motor de reserva de vueling.com.

Pensado para encajar con [tripes](https://github.com/ahorrandocon20/tripes) —
el JSON de `search` y de `batch` es el contrato — pero funciona solo igual que
`alsa bus`.

## Features

- `vueling search BCN MAD -d 2026-12-20` — todos los vuelos directos del día,
  con su tarifa más barata y el enlace para comprar.
- `vueling batch BCN:MAD,BCN:TFN -d 2026-12-20` — varias rutas en una sola
  sesión anónima: la auth se paga una vez y van 5 rutas a la vez (para tripes).
- `vueling cheapest MAD --destinations BCN,PMI,IBZ` — el mínimo por destino en
  una sola consulta (el "fare finder" de Vueling).
- Salida `text` para humanos, `--format json` para scripts.
- Sin claves ni cuentas: sesión anónima que la propia web abre en cada visita.

## Install

```sh
uv tool install .
```

(Desde el clon del repo; cuando esté publicado: `uv tool install vueling-cli`.)

## Quick start

```sh
vueling search BCN MAD -d 2026-12-20
vueling search BCN MAD -d 2026-12-20 --format json
vueling batch BCN:MAD,BCN:TFN -d 2026-12-20 --format json
vueling cheapest MAD --destinations PMI,IBZ,SVQ --months 12
```

## Output

`search --format json`:

```json
{
  "origin": "BCN",
  "destination": "MAD",
  "date": "2026-12-20",
  "adults": 1,
  "count": 9,
  "flights": [
    {
      "flight_number": "VY1008",
      "carrier": "VY",
      "operated_by": "IBERIA",
      "origin": "BCN",
      "destination": "MAD",
      "departure": "2026-12-20T18:35:00",
      "arrival": "2026-12-20T20:00:00",
      "departure_utc": "2026-12-20T17:35:00",
      "arrival_utc": "2026-12-20T19:00:00",
      "duration_minutes": 85,
      "price_eur": 59.99,
      "currency": "EUR",
      "product_class": "BA",
      "class_of_service": "Z",
      "departure_terminal": "1",
      "arrival_terminal": "4"
    }
  ],
  "shop": {
    "url": "https://tickets.vueling.com/booking/flightSearch?o=BCN&d=MAD&dd=2026-12-20&…",
    "prefilled": ["origin", "destination", "date", "adults"],
    "next": "La URL abre en vueling.com la lista de vuelos de esta búsqueda; elige vuelo y tarifa allí para comprar."
  },
  "retries": []
}
```

### Horas: lee esto antes de consumir el JSON

- `departure` y `arrival` están en **hora local del aeropuerto** (BCN 18:35,
  LPA 08:15), como los paneles del terminal. Vueling serializa estos campos
  con una "Z" falsa: el motor los emite en local aunque la marca diga UTC.
- `departure_utc` y `arrival_utc` son el UTC **real** del legInfo: úsalos si
  necesitas comparar sin adivinar la zona (Canarias no es la península).
- El calendario público de Vueling (`cheapest`) va en otra API y sus horas no
  siguen esta convención; por eso `cheapest` solo expone la fecha del mínimo.

### `batch --format json`

Una entrada por ruta en `routes`, con los vuelos en el mismo formato que
`search` y su propio `shop`; las rutas sin datos quedan en `failed` (una ruta
sin vuelos directos no es un error, aparece con `count` 0):

```json
{
  "date": "2026-12-20",
  "adults": 1,
  "count": 4,
  "routes": [
    {
      "origin": "BCN",
      "destination": "MAD",
      "count": 3,
      "flights": ["…cada vuelo igual que en search…"],
      "shop": {"url": "https://tickets.vueling.com/booking/flightSearch?o=BCN&d=MAD&dd=2026-12-20&…"}
    }
  ],
  "failed": [{"route": "TFN:GMZ", "error": "No valid markets for request."}],
  "retries": []
}
```

## How it works

Ingeniería inversa sobre el bundle JS de `tickets.vueling.com`:

1. `POST https://ams.vueling.com/asm/v1/Auth` con el `profileId` público de
   la web → JWT anónimo válido ~20 minutos (renovado en memoria).
2. `POST https://ams.vueling.com/avy/v1/graphql` con la query `GetAvy` — la
   misma que lanza el motor de reserva al listar los vuelos de un día — pide
   una ruta y una fecha, y devuelve journeys con horarios, terminales y fares.
3. `batch` repite esa query por ruta en una sola sesión: la auth se paga una
   vez y cada hilo abre su propia conexión reutilizando el token. Un bloqueo
   (403/429) detiene las rutas pendientes y quedan en `failed`.
4. `cheapest` llama a `GET https://apiw.vueling.com/api/v1/bestPrices`, el
   calendario de mínimos que alimenta la web: un origen, muchos destinos.

Akamai bloquea clientes que no parecen navegadores, por eso el cliente usa
`curl_cffi` suplantando el TLS de Chrome, igual que alsa-cli hace con Imperva.

### Reintentos y timeouts

Mismo patrón que alsa-cli y renfe-cli: hasta 3 intentos por petición (1 s y
2 s de pausa), solo para errores 5xx y conexiones caídas. Bloqueos (403/429)
y timeouts paran al primer intento. Las peticiones recuperadas quedan en la
lista `retries` del JSON.

## Prices

- `search`: la tarifa más barata reservable de cada vuelo en el momento de
  la consulta (el mínimo entre los `productClass` que ofrece el journey).
  Es lo que pagarías al abrir el enlace de compra, no un "desde".
- `cheapest`: el mínimo de la ruta en los próximos meses según el calendario
  de la web; útil para podar, no para una fecha concreta.

## Limitations

- Endpoints no oficiales: Vueling puede cambiarlos o romperlos sin aviso.
- Desde IPs de datacenter (VPs, servidores) Vueling tiende a colgar o
  bloquear las peticiones: pensado para usarlo desde casa.
- Solo vuelos directos (`maxConnections: 0`): es lo que interesa para
  combinar con trenes y buses, y evita vender conexiones que exigen
  auto-transbordo.
- Los code-share del grupo IAG aparecen como vuelos "VY" con su operador real
  en `operated_by` (p. ej. BCN→MAD operado por Iberia): es lo que vende
  vueling.com.
- Un adulto por defecto; el precio del JSON es por pasajero.

## Development

```sh
uv sync
uv run pytest
uv run ruff check .
```

Los tests no tocan la red: usan respuestas reales guardadas en
`tests/fixtures/`.

## License

MIT
