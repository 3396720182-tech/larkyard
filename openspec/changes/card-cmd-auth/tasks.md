## 1. 实现（平台路线图 P0-4）

- [x] 1.1 `CallbackAuth.signCommand` / `verifyCommand`
- [x] 1.2 `card/command-signing.ts`：卡片签名、channel 出口包装
- [x] 1.3 `startChannel` 用包过的 channel
- [x] 1.4 `dispatcher` 验签、`chatType` 按会话类型
- [x] 1.5 单测和集成测试；`pnpm test`、`pnpm typecheck`、`pnpm build` 通过
- [x] 1.6 spec §6、CHANGELOG

## 2. 上线

- [ ] 2.1 推分支、开 PR
- [ ] 2.2 发版后在飞书里点一次 `/help`、`/resume`、`/ws` 卡片上的按钮和运行卡的终止按钮，确认都能用；日志里没有意外的 `callback denied`
