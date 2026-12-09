## Why

`tests/test_release_ship.py` 的 38 个用例在 setUp 里 `git push origin main` 到临时裸仓库；用户全局 `core.hooksPath` 里有禁推 main 的 pre-push（Git 协作规范 v1），这些用例在装了这个钩子的机器上全部报错，掩盖真正的失败（平台路线图 P0-11）。

## What Changes

- `tests/test_release.py` 的 `git()`（`test_release_ship` 共用）设 `GIT_CONFIG_GLOBAL=/dev/null`、`GIT_CONFIG_NOSYSTEM=1`，不读用户的全局 / 系统配置（钩子、提交签名、模板）。
- `ShipTest.setUp` 同样设到进程环境里（测试结束还原），`release.py` 自己起的 git 也隔离。
- 新增 `GitIsolationTest`：模拟全局配置里的失败钩子和提交签名，确认测试用的 git 不受影响。

## Impact

只改测试。不改 `release.py`、不改 CI。
