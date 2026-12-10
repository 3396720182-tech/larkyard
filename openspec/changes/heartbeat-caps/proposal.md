## Why

ticketd 每 5 分钟给控制台发一次心跳（`ticketd/console.py:1141` `send_heartbeat`）。控制台按白名单严格校验（`console/validate.py` 的 `HEARTBEAT`）：多一个字段报 `400 UnknownField`，枚举值不认识报 `400 BadValue`，整包拒收。

这带来两个已经碰到过的问题：

- **加字段要逐级试错**。0.3.x 加了 `problems`（c2）和 `usage`（c3）之后，客户端为了连得上没升级的控制台，写了一段回退：先整包发，`400 UnknownField` 就去掉 `usage` 再发，还不行再去掉 `problems`（`console.py:1176-1196`）。每多一个可选部分，回退的组合就翻一倍，而且每次回退都多一个请求。
- **必须先部署控制台、再发客户端**。spec §12 写明了上线顺序：「控制台先上线认识 c3 和 `usage` 的版本，再发客户端；反过来新同事入网会被拒」。客户端只要多报一个控制台不认识的枚举值（新的更新代号、新的出错环节），整次心跳就被拒，设备在控制台上显示「失联」。
- 枚举是最常加的东西：`update.CODES` 22 个、出错环节 8 个、用量类别 7 个，P1-1 把它们写进了 `contracts/heartbeat.json`，但两边版本不同时照样会拒。

## What Changes

本 change 在开源仓库改客户端；控制台那边另开 `heartbeat-accepts`，互相引用。

- **请求带 `caps`**：心跳多一个可选字段 `caps`，列出这台电脑这次心跳里**可能出现**的可选部分（`problems`、`usage`）。只是声明，不改其余字段。
- **响应回 `accepts`**：控制台在响应里回 `accepts`，列出它认识的可选部分。客户端记下来（kv `console.accepts`），下一次心跳只带控制台认识的部分。没收到 `accepts`（旧控制台）时照旧走现在的 `400 UnknownField` 回退。
- **不认识的枚举降成 `other`，不整包拒**：控制台对 `update.last_code`、`problems.items[].step`、`usage.cats[].cat` 遇到不认识的值时改成 `other` 存下，记一条「客户端比控制台新」的提示，心跳照常收。
  - `update.last_code`：契约里加 `other`（控制台和客户端都认）。
  - 出错环节、用量类别：本来就有 `other`。
- **结果**：新客户端连旧控制台（靠现有回退）、旧客户端连新控制台（不带 `caps`，控制台照常收）、新客户端连新控制台（按 `accepts` 只带认识的）都能心跳；以后加一个枚举值不用再管上线顺序。

## Non-goals

- 不改心跳里已有字段的含义和格式，不升心跳 `schema`（`caps` 是可选字段）。
- 不删现有的 `400 UnknownField` 回退：要连没升级的控制台。等控制台都升级过了再删。
- 不做配置下发（P2-7 会用 `accepts` 这条通道，这期不做）。
- 不放宽未知字段：字段级的未知仍然拒（`UnknownField`），只有枚举值降级。字段是结构变化，枚举是取值变化，后者才是常见情况。
