## ADDED Requirements

### Requirement: 库忙时汇报不丢

收汇报写库遇到库忙（`db.is_busy`：SQLITE_BUSY / SQLITE_LOCKED）时，ticketd SHALL 把文件改回原名留到下一轮，并且本轮 MUST NOT 越过它收同一目录后面的文件。

#### Scenario: 库被占着
- **WHEN** 待收件里有 `01.json`（progress）、`02.json`（ready），写库报 `database is locked`
- **THEN** 两个文件原样留着，库里没有新汇报；下一轮按 01、02 的顺序收进

### Requirement: 汇报本身写不进的标 .bad，整库出错的留着

写库出 `IntegrityError` / `DataError`（和这份汇报的内容有关）时，ticketd SHALL 把它标 `.bad`，接着收后面的文件。其他非库忙的 `sqlite3.Error`（整库的错）SHALL 和库忙一样改回原名、本轮停收，并记 `alerts.log`；MUST NOT 标 `.bad`。

#### Scenario: 完整性错误
- **WHEN** `01.json` 写库报 `IntegrityError`，`02.json` 正常
- **THEN** `01.json` 改名 `01.json.bad`，`02.json` 收进库

#### Scenario: 缺表 / 磁盘满
- **WHEN** 写库报 `no such table` 或 `database or disk is full`
- **THEN** 两个文件原样留着，alerts.log 记一条；库恢复后按顺序收进

### Requirement: 孤儿认领文件被找回

收件时 SHALL 把没有同名原文件的 `.claimed-*.json` 改回原名再收；收完但删不掉的文件 MUST 改名 `.done-*`，不再被收。

#### Scenario: 守护进程认领后被杀
- **WHEN** 待收件目录里只有 `.claimed-01.json`
- **THEN** 下一次收件把它收进库，目录清空

#### Scenario: 删不掉的已收文件
- **WHEN** 收完后 unlink 失败
- **THEN** 再收一次库里仍只有一份汇报

### Requirement: 落库之后的错误不导致重收

汇报落库之后的项目档案合并出错 SHALL NOT 让同一份汇报被再收一遍。

#### Scenario: 档案合并时库忙
- **WHEN** `on_final_report` 抛 `database is locked`
- **THEN** 文件已删，库里只有一份汇报
