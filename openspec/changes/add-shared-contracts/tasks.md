> 状态：草稿，待用户审（2026-12-09 起草）。原草稿分支 `fenshen-a/P1-1-shared-contracts` 没交接过来，本稿按路线图 12-06 复核结论对开源 main 27c7eb6、控制台 origin/main 8345f4f 重新起草。控制台那边的 `consume-shared-contracts` 等本稿审过后在控制台仓库另起。

## 1. 规格

- [ ] 1.1 proposal / design / specs（shared-contracts），和用户确认「待拍板」

## 2. 测试（先写，跑一遍确认失败）

- [ ] 2.1 `tests/test_contracts.py`：bridge 日志常量和 `contracts/bridge-log.json` 一致；心跳常量（`update.CODES` 的键、`PROBLEM_STEPS`、`PROBLEM_CODE_RE`、`usage.CATS`、`CONSENTS` 等、`build_heartbeat()["schema"]`）和 `contracts/heartbeat.json` 一致；`_vnum("c10") > _vnum("c9")`
- [ ] 2.2 同一文件：按契约造的日志行喂给 `fast_path_counts`（顶层 `msgId`、只有 `_msgId` 两种）、`bridge_costs`、`sender_with_code` 都读得出；`comment/enter` 不被成本统计和认主人当成私聊
- [ ] 2.3 `bridge/tests/unit/contracts/bridge-log.test.ts`：契约里每个 `(phase, event)` 在 `bridge/src` 有字面量发出处；每个 `activity_phases` 有人发；`pool` 的 `active`、`agent/usage` 的 `costUsd`、`intake/enter` 的 `chatType` / `preview` / `sender` 在发出处带着
- [ ] 2.4 契约文件本身：JSON 能解析、有整数 `version`；`README.md` 提到 `telemetry_schema.json`

## 3. 实现

- [ ] 3.1 `contracts/bridge-log.json`、`contracts/heartbeat.json`、`contracts/README.md`
- [ ] 3.2 `ticketd/bridge.py`：`ACTIVITY_NOISE` 去掉 `meeting/poll-page`
- [ ] 3.3 `ticketd/metrics.py`：`bridge_costs` 加 phase 检查；`fast_path_counts` 的消息 id 先取 `msgId` 再取 `_msgId`
- [ ] 3.4 `ticketd/setup.py`：`sender_with_code` 加 phase 检查

## 4. 文档

- [ ] 4.1 spec §13（bridge 源码并入）加「调整」：契约文件、两边的测试；§12（控制台心跳）指向 `contracts/heartbeat.json`
- [ ] 4.2 CLAUDE.md「bridge 源码」一节：改 bridge 日志时看 `contracts/bridge-log.json`
- [ ] 4.3 CHANGELOG「未发布」：没有用户可见变化，可以不写；写一行开发者说明
- [ ] 4.4 路线图（控制台仓库）P1-1 进度

## 5. 验证

- [ ] 5.1 全量单测；`cd bridge && pnpm test && pnpm typecheck`
- [ ] 5.2 `scripts/check_private.py`
- [ ] 5.3 不需要 selftest（不改调度、沙箱）

## 待拍板

1. **契约放开源仓库 `contracts/`，JSON 格式，运行时不读、测试对照？** 推荐**是**（复核时已定方向，design D1、D2）。
2. **顺手修的三处（删 `poll-page`、两处读日志补 phase 检查、快速通道消息 id 的取法）放在这个 change 里？** 推荐**放**。都是一两行，不改今天的结果，契约写下来时正好对齐。
3. **`cardAction`（卡片按钮）和 `comment`（文档评论会话）现在不算 bridge 活动，要不要算？** 推荐**这期不动**，只在契约 README 里记一笔。算进去会让空闲换 bridge 推迟，是行为变化，单独讨论。
4. **控制台没设 `LARKYARD_SRC` 时读仓库里的一份副本，设了时校验副本和开源仓库一致（design D6）？** 推荐**是**。另一种做法是没设就跳过，但控制台没有 CI，等于大部分时间不校验。
5. **控制台的 `consume-shared-contracts`（含按整数比版本）等本稿审过再起草？** 推荐**是**，它要引用这边定下的文件格式。
