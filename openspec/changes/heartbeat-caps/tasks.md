> 状态：已实现（平台路线图 P1-3，开源这一半）。2026-12-09 用户审过，「待拍板」5 条全按推荐。控制台那边的 `heartbeat-accepts` 等本稿审过后在控制台仓库另起。

## 1. 规格

- [x] 1.1 proposal / design / specs（heartbeat-caps），和用户确认「待拍板」

## 2. 测试（先写，跑一遍确认失败）

- [x] 2.1 `tests/test_console.py`：没有 kv 时不带 `caps`、行为和今天一样；响应带 `accepts` 写 kv、不带删 kv；有 kv 时带 `caps`、只带 `accepts` 里的可选部分、只发一次请求；带 `caps` 收到 `400 UnknownField` 删 kv、去掉 `caps` 重发
- [x] 2.2 `accepts` 里有客户端不认识的值（以后的 `config`）：忽略，不报错
- [x] 2.3 `tests/test_contracts.py`：契约 v2 的 `optional_parts`、`update_codes` 含 `other`、`unknown_enum`
- [x] 2.4 客户端不会报 `last_code=other`

## 3. 实现

- [x] 3.1 `contracts/heartbeat.json` v2、`contracts/README.md` 历史
- [x] 3.2 `ticketd/update.py`：`CODES` 加 `other`（中文「其他」）
- [x] 3.3 `ticketd/console.py`：`OPTIONAL_PARTS`、`build_heartbeat` 按 kv 带 `caps` 和可选部分、`send_heartbeat` 读写 kv 和 `caps` 的回退；`ticket console show` 显示协商结果

## 4. 文档

- [x] 4.1 spec §12 加「调整」：协商、降级、不再要求上线顺序
- [x] 4.2 CHANGELOG「未发布」

## 5. 验证

- [x] 5.1 全量单测
- [x] 5.2 `scripts/check_private.py`
- [x] 5.3 控制台 `heartbeat-accepts` 做完后，用 `LARKYARD_SRC` 跑控制台端到端：新客户端 × 新控制台
- [x] 5.4 不需要 selftest（不改调度、沙箱）

## 待拍板（2026-12-09 已定：全按推荐）

1. **只协商整块的可选部分（`problems`、`usage`），不做字段级协商？** 推荐**是**（design D1）。今天会因为版本不同而多出来的就是这两块。
2. **不认识的枚举值降成 `other` 存下、记一条「客户端比控制台新」的事件，不整包拒？未知字段照旧拒？** 推荐**是**（design D2）。降级后控制台的页面和统计只有它认识的值；未知字段照旧拒，守住「只收代号和数字」。
3. **`update.last_code` 加一个 `other`（客户端自己不报，只为两边一致）？** 推荐**加**。不加的话控制台降级出来的 `other` 不在契约里，P1-1 的对照测试会挂。
4. **保留现有的 `400 UnknownField` 回退？** 推荐**保留**，要连没升级的控制台；等线上控制台都升级过再删。
5. **控制台的 `heartbeat-accepts` 等本稿审过再起草？** 推荐**是**，它要按这边定下的格式实现。

## 验证记录（2026-12-09）

四种组合都用控制台的端到端测试（真客户端 × 真控制台）跑过：新客户端 × 新控制台 10/10；旧客户端（main）× 新控制台 10/10；新客户端 × 旧控制台（origin/main）心跳往返 9/9，另外两个「两边常量相等」的对照报了漂移（旧控制台不认识 `other`、契约副本是 v1），这是对照测试该报的，控制台 PR 合并后消失。
