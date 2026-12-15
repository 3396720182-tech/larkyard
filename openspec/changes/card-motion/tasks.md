## 1. 展示层

- [x] 1.1 `tool-render.ts`：`actionText` 把工具调用说成人话；标题只在结束时带 ✅ / ❌
- [x] 1.2 `run-renderer.ts`：进行中的面板和页脚用旋转的 `loading_outlined`；页脚写当前动作
- [x] 1.3 `run-state.ts`：工具结果回来后页脚回到「正在思考」
- [x] 1.4 `text-renderer.ts`：markdown / text 模式用同一套人话，页脚写当前动作
- [x] 1.5 `cot.ts`：过程消息标题独立实现，保持「工具名 + 摘要」

## 2. 验证

- [x] 2.1 单测 `tests/unit/card/run-renderer-motion.test.ts`（动效、人话、页脚、markdown 模式）
- [x] 2.2 更新渲染快照；`pnpm typecheck` 通过；卡片相关单测全绿
- [x] 2.3 bridge README 记一句；`CHANGELOG.md` 记用户可见的变化
