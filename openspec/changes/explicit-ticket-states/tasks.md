> 状态：已实现（平台路线图 P1-7）。2026-12-09 用户审过，「待拍板」5 条全按推荐。原草稿分支 `fenshen-a/P1-7-explicit-ticket-states` 没交接过来，本稿按路线图 12-06 复核结论对 main e76b437 重新起草。

## 1. 规格

- [x] 1.1 proposal / design / specs（ticket-states），和用户确认「待拍板」

## 2. 测试（先写，跑一遍确认失败）

- [x] 2.1 `tests/test_states.py` 迁移表：状态都在 `ALL` 里；每个迁移名都被调用；迁移表的起点和 design 背景表一致（逐条钉住，以后改表要连测试一起改）
- [x] 2.2 `states.move`：合法迁移改成功并写事件；起点不对返回 False、不改任何列、不写事件；未知迁移名抛 `IllegalTransition`；不在事务里时自己开事务；写事件失败时状态回滚
- [x] 2.3 静态守卫：`ticketd/` 里没有 `touch(…, state=…)` / `touch_if(…, state=…)` / `UPDATE tickets SET … state`；`INSERT INTO tickets` 用 `states.INITIAL`；`core.touch(state=…)` 抛 `ValueError`
- [x] 2.4 事件时间线：新单跑完一轮（start、finish）；失败一轮（start、fail）；运行中停止（user_stop，之后没有别的状态事件）；暂停后放开（user_hold、user_release）；换新会话（user_restart 自环）；沙箱外执行（start_run、finish）
- [x] 2.5 恢复竞态：`recover()` 收汇报时另一个连接 `core.stop`，结束后仍是 `stopped`、没有 `recovery` 输入（修复前失败）；正常恢复照旧
- [x] 2.6 `ticket stats` 的事件行不列 `state`；匿名统计的事件计数不含 `state`

## 3. 实现

- [x] 3.1 `ticketd/states.py`：枚举、`INITIAL`、`RUNNABLE`、`TRANSITIONS`、`IllegalTransition`、`move()`
- [x] 3.2 `core.touch` 拒绝 `state=`；`core.create` 用 `states.INITIAL`。测试里造数据用 `touch(state=…)` 的 5 处（test_card、test_scheduler）改成直接 `UPDATE tickets SET state=…`，和其余 52 处一样；静态守卫只扫 `ticketd/`，不管 `tests/`
- [x] 3.3 `core.py` 5 处、`scheduler.py` 20 处改成 `states.move`（迁移名按 design 背景表）；`scheduler._launch` 的选单条件用 `states.RUNNABLE` 拼
- [x] 3.4 `scheduler.recover()` 按 design D5 改
- [x] 3.5 `metrics.py`：`state` 加进 stats 不列出的事件种类

## 4. 文档

- [x] 4.1 spec §5.2 / §5.5 加「调整」：状态迁移集中在 `states.py`、状态变化写事件、恢复竞态
- [x] 4.2 CHANGELOG「未发布」：恢复竞态（用户可见）；状态事件（诊断包里能看到）
- [x] 4.3 路线图（控制台仓库）P1-7 进度

## 5. 验证

- [x] 5.1 全量单测
- [x] 5.2 `scripts/check_private.py`
- [x] 5.3 `scripts/selftest.py`（动了调度，CLAUDE.md 要求）
- [x] 5.4 不需要 `validate_cards.py`（不改卡片）

## 待拍板（2026-12-09 已定：全按推荐）

1. **第 1 期只做「规则显式化 + 竞态」，起点一律照抄现状、不收紧？** 推荐**是**。收紧（比如不允许从 `queued` 直接暂停）会改用户可见行为，应该单独讨论、单独发。
2. **状态事件写失败时，连状态一起回滚？** 推荐**是**（design D4）。另一种做法是像其他事件一样吞掉异常、状态照改，代价是时间线可能缺条，P2-11 的钩子会漏触发。
3. **换新会话（idle → idle）也记状态事件？** 推荐**记**，`code=user_restart`。不记的话换会话在时间线上看不出来。
4. **第 2 期（`ticket show` / 诊断包显示状态时间线、P2-11 钩子）另开 change？** 推荐**另开**。第 1 期不改任何显示，好审。
5. **原草稿分支找不到，以本稿为准？** 如果原稿还在另一台机器上，建议导出来对一下差异再定。
