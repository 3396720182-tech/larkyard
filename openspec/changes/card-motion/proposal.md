## Why

用户反馈：等待回复时，卡片上能看到推理流程和进度，但样式平、工具调用铺的是工具英文名和整条命令，等待过程没有动效。飞书卡片没有 CSS 动画，能用的动效只有官方旋转图标。

## What Changes

bridge 流式卡片（`messageReply: card`）的展示层：

- 进行中的工具面板、思考面板和页脚，标题前用旋转的 `loading_outlined` 图标，代替静态的 ⏳。
- 工具标题从「`⏳ **Bash** — <整条命令>`」改成「人话动作」：读/改/写 + 文件名、搜索 + 关键词、上网搜、看网页 + 域名、派子代理 + 描述；Bash 优先用工具调用自带的 description，没有时只留程序名。原始命令和路径仍在面板正文里。
- 页脚和卡片摘要不再写笼统的「正在调用工具」，改成当前这一步在做什么；一步做完、下一步还没开始时回到「正在思考」。
- markdown / text 模式没有图标位，工具行同步改成人话（进行中保留 ⏳），页脚同样写当前动作。
- 过程消息（COT）的标题维持「工具名 + 摘要」的原格式，不跟着改。

## Capabilities

### New Capabilities
- `card-motion`：流式卡片等待态的旋转图标、工具调用的人话标题、页脚的当前动作。

### Modified Capabilities
（无。现有行为以 `docs/spec.md` 为准；本变更在 bridge 的 README 里记一句。）

## Impact

- 代码：`bridge/src/card/run-renderer.ts`、`tool-render.ts`、`text-renderer.ts`、`run-state.ts`（工具结果后页脚回到思考）、`bot/cot.ts`（过程消息标题改回独立实现，避免被卡片的人话标题带过去）。
- 不变：工具折叠阈值（连续 3 个才折叠）、正文截断上限、终止按钮、终态文案、卡片协议和数据流。
- 生效：bridge 要重新构建并重启后，新的回复才用上。
