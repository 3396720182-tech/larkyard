## 1. 实现（平台路线图 P0-9）

- [x] 1.1 先写测试：`tests/unit/bot/intake-order.test.ts`、`tests/integration/bot/ticket-fast-path.test.ts` 新增一例（修之前失败：后一句排在前面）
- [x] 1.2 `IntakeOrder`（按 key 串行、10 秒等待上限、key 用完即删）
- [x] 1.3 `startChannel` 的 `message` 处理按 chatId 套上
- [x] 1.4 `pnpm test`、`pnpm typecheck` 通过
- [x] 1.5 spec §13.x、CHANGELOG

## 2. 上线

- [ ] 2.1 推分支、开 PR
