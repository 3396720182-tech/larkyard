## 背景（12-09 对开源 main 007e7b5、控制台 origin/main be2e82d 核实）

- **客户端**：`console.build_heartbeat()`（`ticketd/console.py:1102`）组装 `schema`、`sent_at`、`larkyard_version`、`os`、`doctor`、`tickets`、`update`，本机清单够新时加 `problems`（c2 起）、`usage`（c3 起）。`send_heartbeat()`（`:1141`）发出去；遇到 `400 UnknownField` 且带了 `problems` / `usage`，就先去掉 `usage` 重发，再不行去掉 `problems`（`:1176-1196`），游标不动。响应里只读 `ok`、`next_in`、`skills`。
- **控制台**：`service.heartbeat()`（`console/service.py:433`）先 `validate.check(HEARTBEAT, …)`，任何一处不合规整包 400。`HEARTBEAT`（`validate.py:244`）是严格白名单：多字段 `UnknownField`；`update.last_code` 用 `enum(UPDATE_CODES)`，`problems.items[].step` 用 `enum(PROBLEM_STEPS)`，`usage.cats[].cat` 用 `enum(USAGE_CATS)`，不认识的值 `BadValue`。响应 `{"ok": true, "next_in": …, "skills"?: …}`。
- **控制台怎么用这些枚举**：`ops.py` 按 `UPDATE_BAD`（`last_code` 的子集，`:30`；`other` 不在里面，降级后不会生成出错记录）派生出错记录，`step` 只用来显示（`STEP_LABELS.get(step, step)`）；`oversight.py` 按 `cat` 累加。三处都能容忍一个它不认识、但存成 `other` 的值。
- **上线顺序的约束**：spec §12 两次写明「控制台先上线、再发客户端」（c2 那次 `:599`、c3 那次 `:607`）。

## 决定

### D1 `caps` / `accepts` 只协商「可选部分」

- 心跳里真正会因为两边版本不同而多出来的，是整块的可选部分：今天是 `problems`、`usage`，以后 P2-7 的 `config` 摘要之类。字段级的协商（每个字段都声明）收益小、复杂度高，不做。
- 请求：`"caps": ["problems", "usage"]`——客户端这一版**能**报的可选部分（不管这一次有没有带）。可选字段，旧控制台不认识它会 `UnknownField`，所以客户端**只在知道控制台认识 `caps` 时才带**（D3）。
- 响应：`"accepts": ["problems", "usage"]`——控制台认识的可选部分。和 `caps` 求交集的结果就是以后带什么。控制台只回它认识、客户端也声明了的；客户端没带 `caps` 时控制台回它认识的全部，好让新客户端第一次就知道。

### D2 不认识的枚举降成 `other`

- 控制台对三处枚举（`update.last_code`、`problems.items[].step`、`usage.cats[].cat`）改用「宽枚举」：值的格式对（`[a-z0-9_]{1,32}`），但不在名单里，就改成 `other` 存，并在这台设备上记一条事件 `client_newer`（同一个值一天记一次），提示「这台电脑的 Larkyard 比控制台新，有不认识的 `<字段>=<值>`」。格式不对的照旧 `BadValue`。
- `update.last_code` 本来没有 `other`：契约（`contracts/heartbeat.json`）的 `update_codes` 加一个 `other`，客户端 `update.CODES` 也加（客户端自己永远不会报它，只为两边枚举一致；P1-1 的对照测试会要求一致）。
- 为什么是降级而不是放行原值：控制台的页面和统计按名单显示、累加；放行原值会让页面出现没有中文标签的代号，统计里多出一类。降成 `other` 保证控制台自己的数据只有它认识的值。
- 为什么不对未知字段也降级：字段是结构变化（要么是新的可选部分，D1 处理；要么是改格式，应该升 `schema`）；放行未知字段等于放弃白名单，和控制台的隐私承诺冲突（控制台 README：出错记录「只收『谁、哪台、哪一步、什么代号』」；`validate.py` 注释：「只有数字和代号，不可能夹带文字」）。

### D3 客户端的状态机

```
kv console.accepts:
  不存在       → 不带 caps，按本机清单带 problems / usage（今天的行为）；400 UnknownField 走现有回退
  ["problems", …] → 带 caps；problems / usage 只在 accepts 里有时才带
响应里有 accepts → 写 kv（列表，过滤成客户端认识的可选部分）
响应里没有     → 删 kv（控制台退回了旧版本）
```

- 带了 `caps` 却收到 `400 UnknownField`：控制台退回了不认识 `caps` 的旧版本。删 kv，去掉 `caps` 重发一次（走现有回退）。
- kv 只是缓存：删了、错了，最坏是多走一次回退，不会丢数据（游标在 200 之后才前移，现有逻辑）。

### D4 契约

`contracts/heartbeat.json` 升 `version` 2：

- `optional_parts: ["problems", "usage"]`，`caps` / `accepts` 的含义。
- `update_codes` 加 `other`。
- `unknown_enum`: `"other"`（三处宽枚举的降级值和格式）。

升版本是因为语义变了（控制台不再整包拒不认识的枚举值），按 `contracts/README.md` 的规则在历史里记一节。

### D5 上线顺序

不再有要求。逐个组合（客户端 / 控制台）：

| | 旧控制台 | 新控制台 |
|---|---|---|
| 旧客户端 | 今天的样子 | 不带 `caps`，控制台照常收；不认识的枚举降级；回 `accepts`，旧客户端不读 |
| 新客户端 | 没有 kv，不带 `caps`，走现有回退 | 第一次不带 `caps`，收到 `accepts` 写 kv；之后带 `caps`，只带认识的部分 |

## 风险

| 风险 | 处理 |
|---|---|
| 降级让真 bug（客户端发了乱码值）被吞掉 | 格式照旧校验；`client_newer` 事件在设备页可见，管理员能看到 |
| kv 里的 `accepts` 过期（控制台退回） | D3：带 `caps` 收到 `UnknownField` 就删 kv 重发 |
| 契约升版本，两边测试要一起改 | 开源和控制台的 PR 互相引用；控制台的契约副本跟着更新 |

## 和在途工作的关系

- P2-7（签名配置下发）会把 `config` 摘要做成一个新的可选部分，直接用这里的 `caps` / `accepts`。
- 控制台 `heartbeat-accepts`：`validate.py` 的宽枚举、`service.heartbeat()` 回 `accepts`、`client_newer` 事件、契约副本更新。

## 没做的

- 删掉 `400 UnknownField` 回退（等控制台都升级）。
- 字段级协商。
