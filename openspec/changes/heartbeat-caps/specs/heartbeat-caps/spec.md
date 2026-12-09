## ADDED Requirements

### Requirement: 心跳协商可选部分
心跳的可选部分（`problems`、`usage`）SHALL 按协商带上。客户端 SHALL 在 kv `console.accepts` 存控制台上一次回的 `accepts`。有这条记录时，心跳 SHALL 带 `caps`（客户端这一版能报的可选部分），并且只带同时在 `accepts` 里、本机清单也允许的部分。没有这条记录时，客户端 MUST NOT 带 `caps`，照旧按本机清单带可选部分，`400 UnknownField` 时走现有回退。响应里有 `accepts` 时 SHALL 更新 kv，没有时 SHALL 删掉 kv。带了 `caps` 却收到 `400 UnknownField` 时，SHALL 删掉 kv，去掉 `caps` 再发一次。

#### Scenario: 第一次连新控制台
- **WHEN** 本机没有 `console.accepts`，控制台回 `{"ok": true, "accepts": ["problems", "usage"]}`
- **THEN** 这次心跳没带 `caps`；之后 kv 里记着 `["problems", "usage"]`，下一次心跳带 `caps`

#### Scenario: 控制台只认识 problems
- **WHEN** kv 里 `accepts` 是 `["problems"]`，本机清单是 c3
- **THEN** 心跳带 `caps` 和 `problems`，不带 `usage`；只发一次请求

#### Scenario: 控制台退回了旧版本
- **WHEN** kv 里有 `accepts`，心跳带了 `caps`，控制台回 `400 UnknownField`
- **THEN** 删掉 kv，去掉 `caps` 再发；之后的心跳和今天一样

#### Scenario: 旧控制台
- **WHEN** 控制台的响应里没有 `accepts`
- **THEN** kv 被删掉，心跳不带 `caps`

### Requirement: 契约第 2 版
`contracts/heartbeat.json` SHALL 升到 `version` 2，增加 `optional_parts`（`["problems", "usage"]`）和 `unknown_enum`（`"other"`），`update_codes` SHALL 包含 `other`。客户端的 `update.CODES` SHALL 包含 `other`，客户端 MUST NOT 自己报 `other`。`contracts/README.md` 的历史 SHALL 记一节 v2。

#### Scenario: 客户端常量和契约一致
- **WHEN** 跑 `tests/test_contracts.py`
- **THEN** `update.CODES` 的键（含 `other`）、可选部分列表和契约一致
