"""Errores tipados de vueling-cli: cada uno cuenta al usuario qué hacer."""

from __future__ import annotations


class VuelingError(RuntimeError):
    """Error genérico de vueling-cli."""


class VuelingConnectionError(VuelingError):
    """No se pudo conectar con ams.vueling.com."""

    def __init__(self, message: str):
        super().__init__(
            f"No se pudo conectar con Vueling: {message}. "
            "Revisa tu conexión a internet y prueba de nuevo."
        )


class VuelingBlockedError(VuelingError):
    """Akamai (bot protection) bloqueó la petición."""

    def __init__(self):
        super().__init__(
            "Vueling bloqueó la petición (Akamai). "
            "Espera unos minutos y reintenta; si persiste, prueba desde otra red. "
            "Ojo: desde IPs de datacenter (VPs, servidores) Vueling suele colgar o "
            "bloquear las peticiones."
        )


class VuelingTimeoutError(VuelingError):
    """La petición tardó demasiado."""

    def __init__(self, timeout_seconds: int):
        super().__init__(
            f"Vueling no respondió en {timeout_seconds} segundos. "
            "El servicio puede estar lento o saturado — prueba de nuevo."
        )


class VuelingAuthError(VuelingError):
    """La sesión anónima con ams.vueling.com no se pudo abrir."""

    def __init__(self, detail: str = ""):
        suffix = f" ({detail})" if detail else ""
        super().__init__(
            f"Vueling rechazó el inicio de sesión anónimo{suffix}. "
            "Vuelve a lanzar la búsqueda: se abre una sesión nueva en cada intento."
        )


class VuelingParseError(VuelingError):
    """La respuesta de Vueling no tiene el formato esperado."""

    def __init__(self, detail: str):
        super().__init__(
            f"La respuesta de Vueling no se pudo interpretar ({detail}). "
            "La web puede haber cambiado: reporta el problema en GitHub."
        )
