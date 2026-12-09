## 1. 实现（平台路线图 P0-11，开源仓库部分）

- [x] 1.1 `git()` 和 `ShipTest.setUp` 隔离全局 / 系统 git 配置
- [x] 1.2 `GitIsolationTest`（先失败后通过）

## 2. 验证

- [ ] 2.1 在装了全局 pre-push 钩子的本机终端跑 `/usr/bin/python3 -m unittest discover -s tests -p test_release_ship.py` 全过（Claude Code 会话里 `git push` 被拦，跑不了）
- [ ] 2.2 推分支、开 PR
