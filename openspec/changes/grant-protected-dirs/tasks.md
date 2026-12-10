## 1. 实现（平台路线图 P0-5）

- [x] 1.1 `perms.protected_dirs()`
- [x] 1.2 `core._norm_grant` 拒绝禁写目录及其上下级
- [x] 1.3 `build_settings` 写 denyWrite / deny 规则（排除必需路径；Linux 只写存在的）
- [x] 1.4 单测（`test_core.GrantOverlapTest`、`test_perms.ProtectedDirTest`）
- [x] 1.5 spec §6「禁写目录」、CHANGELOG

## 2. 上线

- [ ] 2.1 推分支、开 PR
- [ ] 2.2 合并后跑 `scripts/selftest.py`（真实沙箱）确认 lark-cli 和工单目录照常可写
