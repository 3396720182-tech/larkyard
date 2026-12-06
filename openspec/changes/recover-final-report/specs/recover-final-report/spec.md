## ADDED Requirements

### Requirement: 本轮已交终态汇报的单重启后不再续做

重启恢复 SHALL 先收待收件，再查这一轮（汇报时间不早于 `tickets.started_at`）有没有非 progress 的汇报；有就按最后一份的状态收尾（`failed` → failed，其余 → idle），MUST NOT 补 `recovery` 输入。

#### Scenario: 结果已落库、进程没退时重启
- **WHEN** 工单 running，这一轮已有 ready 汇报
- **THEN** 重启后状态为 idle，没有 recovery 输入，不起新的 worker

#### Scenario: 结果还在待收件里
- **WHEN** 工单 running，`.reports/` 里有一份 failed
- **THEN** 重启后收进库，状态为 failed，没有 recovery 输入

#### Scenario: 只有上一轮的结果
- **WHEN** 工单 running，终态汇报都早于这一轮的 started_at
- **THEN** 照旧补 recovery 输入、改 idle
