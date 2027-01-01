---
name: web_search
description: "网络搜索 — 支持 Tavily、百度千帆与 Bing"
type: tool
config:
  TAVILY_API_KEY:
    label: "Tavily API Key"
    type: str
    secret: true
    default: ""
    description: "Optional Tavily Search API key"
  BAIDU_API_KEY:
    label: "百度搜索 API Key"
    type: str
    secret: true
    default: ""
    description: "Optional Baidu Qianfan AI Search API key"
---

# Web Search Skill

## Tools

### web_search (routed, adaptive)
搜索互联网，查询时事、新闻、价格、知识、教程等。配置 Tavily API Key 后使用 Tavily；否则沿用百度千帆优先、Bing 备用。Bing 不支持时间范围筛选，切换时结果会注明。

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| query | string | yes | 搜索关键词。使用最可能获得好结果的语言。 |
| max_results | integer | no | 最大返回结果数（1-10，默认 5） |
| recency | string (enum: week, month, semiyear, year) | no | 可选的结果时间范围，Tavily 和百度支持 |

### fetch_webpage (routed, adaptive)
读取指定公网网页的正文文本（支持 HTML、纯文本、Markdown 或 JSON），适合打开搜索结果或用户发来的链接查看完整内容。不执行页面脚本，也无法访问需要登录的页面或内网地址。

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| url | string | yes | 要读取的 http(s) 网页地址 |
| max_chars | integer | no | 返回正文的最大字符数（1000–24000，默认 12000） |
