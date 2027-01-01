---
name: weather
interval: 60
type: source
enabled: true
requires_config: [WEATHER_CITY]
skill_name: weather
---

Provides current weather and forecasts for the configured city via Open-Meteo.

## Fields
| Field | Type | Description |
|-------|------|-------------|
| city | string | Configured city |
| timezone | string | Location time zone for all timestamps |
| current_time | string | Local current conditions timestamp |
| daily | list | Local date, low_c, high_c, precipitation_probability_max (%) and description for today and tomorrow |
| hourly | list | Precipitation probability (%) for each hour ending at hour_ending over the next six hours |
| temperature_c | number | Temperature in Celsius |
| feels_like_c | number | Feels-like temperature in Celsius |
| condition | string | sunny / cloudy / rainy / snowy / ... |
| description | string | Description from API, e.g. "Light rain" |
| humidity | number | Humidity percentage (0-100) |
| wind_kph | number | Wind speed in km/h |
| summary | string | Human-readable one-liner, e.g. "22°C, Partly cloudy" |

## Config
| Env Var | Required | Description |
|---------|----------|-------------|
| WEATHER_CITY | yes | City name (e.g. Tokyo, New York, Shanghai) |
