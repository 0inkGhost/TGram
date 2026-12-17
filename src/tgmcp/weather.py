import asyncio
from datetime import datetime
from math import isfinite

import httpx


async def riga_weather():
    params = {"latitude": 56.9496, "longitude": 24.1052, "timezone": "Europe/Riga",
              "current": "temperature_2m,apparent_temperature,wind_speed_10m"}
    try:
        async with asyncio.timeout(3), httpx.AsyncClient(trust_env=False) as client:
            response = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
            response.raise_for_status()
            current = response.json()["current"]
        degrees, feels, wind = (current[name] for name in ("temperature_2m", "apparent_temperature", "wind_speed_10m"))
        if not all(type(value) in (int, float) and isfinite(value) for value in (degrees, feels, wind)):
            raise ValueError("INVALID_WEATHER")
        at = datetime.fromisoformat(current["time"]).strftime("%H:%M")
    except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError):
        return "Сейчас не получилось проверить погоду в Риге."
    return f"Рига, {at}: {degrees:+.0f} °C, ощущается как {feels:+.0f} °C. Ветер {wind:.0f} км/ч.\nДанные Open-Meteo."
