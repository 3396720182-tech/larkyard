## 1. 实现（平台路线图 P0-6）

- [x] 1.1 `ingest_spool` 接住 `sqlite3.Error`（改回原名、停本轮）和其他异常（标 `.bad`）
- [x] 1.2 收件前找回孤儿 `.claimed-*`；删不掉的已收文件改名 `.done-*`
- [x] 1.3 `add_report` 兜住 `on_final_report` 的异常
- [x] 1.4 单测（`test_core.SpoolDbErrorTest`；`test_card.SpoolClaimTest` 照旧通过）
- [x] 1.5 spec §8、CHANGELOG

## 2. 上线

- [ ] 2.1 推分支、开 PR
