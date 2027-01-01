---
name: weather
description: "天气查询 — 查看配置城市的当前天气和今明两天预报"
type: hybrid
requires:
  env: [WEATHER_CITY]
sense:
  interval: 60
config:
  WEATHER_CITY:
    label: "天气城市"
    type: str
    default: ""
    description: "City name (e.g. Tokyo, New York, Shanghai)"
---

## Tools

### get_weather (routed, adaptive)
读取配置城市的当前天气、今明两天的天气预报和未来 6 小时的降水概率。

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| force_refresh | boolean | no | 设为 true 可绕过缓存，从 Open-Meteo 拉取最新数据 |

## Capability Context

- 每日预报包含天气状况、最高温、最低温和当天最高降水概率。逐小时降水概率可用于判断近期出行情况。
- 预报存在不确定性，日期和时间以天气所在地为准。
- `force_refresh` 会绕过本地缓存并访问 Open-Meteo；普通读取可能使用缓存。
