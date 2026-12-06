> 状态：进行中（平台路线图 P1-4）。2026-12-07 用户审过，「待拍板」全按推荐。第一个提交做迁移框架和第 1 步索引；清理旧数据（2.6、2.7、3.3、3.4、3.5 的 stats 说明）在第二个提交。

## 1. 规格

- [x] 1.1 proposal / design / specs（db-migrations），和用户确认「待拍板」

## 2. 测试（先写，跑一遍确认失败）

- [x] 2.1 `tests/fixtures/db_v0.py`：本 change 之前 `db.py` 的 `SCHEMA` / `MIGRATIONS` / `_migrate` / `connect` 原样副本（去掉 config 依赖），外加旧代码对 tickets / inputs / reports / outbox / events 的主要 INSERT 和查询语句。文件头写明冻结
- [x] 2.2 `tests/test_db_migrations.py` 迁移部分：新装机；旧库（v0 建、带数据）升级；两个连接同时打开只迁一次；注入失败的步骤后整体回滚；已是最新时不等写锁（另一个连接拿着 `BEGIN IMMEDIATE`）
- [ ] 2.3 同一文件的回滚部分：迁移 + 清理后用 `db_v0` 打开并读写，再用新代码打开不重复迁移、`integrity_check` ok；加假的第 2 步迁到 2，再截回 1 打开照常、版本号不降、插入成功，再加回不重复执行；`min_compatible > db.latest()` 抛 `SchemaTooNew`；钉住 `MIN_COMPATIBLE == 0`
- [x] 2.4 同一文件的静态检查：`STEPS` 每条都合规；构造 DROP / RENAME / UNIQUE / 没有默认值的 NOT NULL / UPDATE 各一条，检查函数能拦下
- [x] 2.5 同一文件的查询计划：spec 列的 8 类查询用上索引，没有 SCAN 和 AUTOMATIC
- [ ] 2.6 `tests/test_prune.py`：D7 每条规则各一个用例（发件箱 pending、当前卡对应的行、本轮的行、终态汇报、每单最新一条、全表最大事件、故障等待中的单、系统行、inputs 不删）；保留天数的 0 / 小于 30 / 写错 / 没设；分批上限；库忙停下；`prune.last_at` 和「启动满 10 分钟」；CLI 打开库不清理
- [ ] 2.7 读历史回归：清理前后 `ticket show` / `ticket ls` / `metrics.stats(days=7)` / `telemetry.build`（昨天）/ `console._problems_part` 输出相同

## 3. 实现

- [x] 3.1 `ticketd/db.py`：`STEPS`、`db.latest()`、`MIN_COMPATIBLE = 0`、`SchemaTooNew`、`connect()` 里的版本处理；基线两段加注释「冻结，新东西写进 STEPS」
- [x] 3.2 第 1 步：7 个 `CREATE INDEX IF NOT EXISTS`
- [ ] 3.3 `ticketd/prune.py`；`ticketd/daemon.py` 主循环加 `_guarded(throttle, "prune", …)`
- [ ] 3.4 `ticketd/config.py` 的 `retention_days()`（经 `_env`），同步 `config.example.env` 和 README 配置表
- [ ] 3.5 `ticketd/cli.py`：`cmd_doctor` 末尾加版本行（不进 `doctor_checks`）；`cmd_stats` 在天数超过保留期时加说明

## 4. 文档

- [ ] 4.1 `docs/spec.md` §4 写「调整」：结构版本、索引、保留规则；§10 写「调整」：旧代码能读新库的规则、库比代码新时的处理
- [ ] 4.2 `CHANGELOG.md`「未发布」：加了索引；默认只保留 90 天内的过程记录（终态汇报和你说过的话不删），`TICKETD_RETENTION_DAYS` 可以改或关

## 5. 验证

- [ ] 5.1 `/usr/bin/python3 -m unittest discover -s tests` 全过（沙箱里 6 个查真实进程的孤儿清理用例失败属于环境限制）
- [ ] 5.2 `/usr/bin/python3 scripts/check_private.py`：测试和示例只用 `ou_owner` / `oc_1` / `om_1` 这类假值
- [ ] 5.3 `scripts/validate_cards.py`：不需要（不改卡片结构）
- [ ] 5.4 `scripts/selftest.py`：按 CLAUDE.md 不要求（没改调度、沙箱、沙箱外执行、卡住处置）。它会经 `db.connect()` 建新库，建议跑一次，几分钟、几美分
- [ ] 5.5 手工（维护者，不进仓库）：临时 HOME 里，用上一版发布包的 `ticket ls/show/stats/doctor` 和守护进程（假 claude、假 lark-cli）读一份迁移、清理过的库副本

## 6. 审查

- [ ] 6.1 小范围独立审查，重点看 D7 的删除条件和 D3 的分支，修完阻断项

## 待拍板（2026-12-07 已定：全按推荐）

1. **清理做成迁移还是定期任务？** 推荐**定期任务**（守护进程每天一次）。这和路线图原文「第一个迁移…和旧数据清理」不一样，原因在 design D6：迁移在 bridge 快速通道的 `ticket lookup` 里也会跑，而且清理不是一次性的事。
2. **保留天数？** 推荐**默认 90 天，最少 30，0 = 关**。30 天下限大于卡片能编辑的 14 天和各处 7 天的窗口。
3. **默认开还是关？** 推荐**默认开**。规则保守，只删上一轮及更早的过程数据，终态汇报和你说过的话都留着。如果想更稳，可以默认关、只在文档里说明怎么开。
4. **inputs 清不清？** 推荐**不清**，这也和路线图「四张表」的说法不一样。inputs 里是用户原话，换会话、引用回复、追问去重都要用；系统输入行数很少，删了省不了多少。
5. **要不要 `min_compatible` 标记？** 推荐**记下来，本期钉死为 0**。默认行为和控制台 P0-3 相反：库比代码新时照常运行，只有库明确声明不兼容才拒绝。拒绝这条路本期走不到；以后真要做破坏性迁移，得先另开 change 做「迁移前备份 + 切回时恢复」。
6. **events 和发件箱、progress 汇报用同一个保留天数吗？** 推荐**用同一个**，少一个配置项。事件本身很小，单独留更久也行，但收益不大。
7. **什么时候开工？** 推荐**等 P0 批量合并之后**，从新的 main 切 `fenshen-a/P1-4-db-migrations`。和 P0-6 / P0-7 只会在 `CHANGELOG.md` 末尾冲突；spec 改的是 §4 / §10，避开了 §8。
