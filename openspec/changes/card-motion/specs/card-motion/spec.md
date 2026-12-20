## ADDED Requirements

### Requirement: 等待时有持续的动效

流式卡片在运行中时，进行中的工具面板和思考面板 MUST 使用飞书 `standard_icon` 的 `loading_outlined`（该图标会旋转），而不是静态的 ⏳。工具完成后，该工具面板 MUST 不再显示旋转图标，改为这一步自己的图标（读文件、跑命令、搜索各不相同），标题以 ✅ 或 ❌ 开头。思考结束后思考面板换成静态图标。页脚在思考和输出时 MUST 使用旋转图标，在调用工具时 MUST 换成当前这一步的图标。

#### Scenario: 工具进行中

- **WHEN** 一个工具调用已开始、结果还没回来
- **THEN** 它的面板标题前是旋转的 `loading_outlined`，边框为蓝色，标题是这一步在做什么

#### Scenario: 工具完成

- **WHEN** 该工具的结果已回来
- **THEN** 它的面板不再含 `loading_outlined`，换成这一步自己的图标（读文件是 file、跑命令是 terminal），标题以 ✅（失败时 ❌）开头

#### Scenario: 页脚跟着这一步走

- **WHEN** 一个 Read 工具正在运行
- **THEN** 页脚图标是 file，不再是旋转的 loading

- **WHEN** 还没有任何工具、正在思考
- **THEN** 页脚图标是旋转的 loading

#### Scenario: 还没开始任何工具

- **WHEN** 回复刚开始、模型还在思考
- **THEN** 页脚显示旋转图标和「正在思考」

### Requirement: 工具调用显示人话动作

卡片上的工具标题 MUST 写这一步在做什么，而不是工具的英文名和原始输入。Bash MUST 优先使用调用自带的 description，没有时只显示程序名；读、改、写 MUST 只显示文件名；搜索 MUST 显示关键词；看网页 MUST 只显示域名。原始命令和完整路径 MUST 仍保留在面板正文里。

#### Scenario: 带描述的命令

- **WHEN** 一次 Bash 调用带有 description「看工作区状态」，命令是 `git status --short`
- **THEN** 标题含「看工作区状态」、不含「Bash」，面板正文仍含 `git status --short`

#### Scenario: markdown 模式

- **WHEN** 回复模式是 markdown 或 text
- **THEN** 工具行用同一套人话动作，进行中的以 ⏳ 开头（该模式没有图标位）

### Requirement: 页脚说当前这一步

运行中的页脚和卡片摘要 MUST 在有工具进行时显示该工具的人话动作，而不是「正在调用工具」。一个工具的结果回来后、下一个动作开始前，页脚 MUST 回到「正在思考」。

#### Scenario: 正在读文件

- **WHEN** 正在读 `src/a.ts`
- **THEN** 页脚显示「读 a.ts」，不显示「正在调用工具」

### Requirement: 过程消息标题不变

过程消息（COT）的工具标题 MUST 保持「状态符号 + 工具名 + 输入摘要」的格式，不使用卡片的人话动作。

#### Scenario: 过程消息里的命令

- **WHEN** 过程消息展示一次命令执行
- **THEN** 标题含工具名和命令内容

### Requirement: 卡片有状态色带

流式卡片 MUST 带 header：进行中 template 为 blue 并带旋转图标，完成时为 green，出错或超时时为 red，被中断时为 grey。标题 MUST 写当前状态（进行中时是正在做的那一步），subtitle MUST 在进行中写「正在回复」，结束后写结果概要。

#### Scenario: 正在读文件

- **WHEN** 一个 Read 工具正在运行
- **THEN** header 的 template 是 blue，标题含文件名，subtitle 是「正在回复」

#### Scenario: 回复完成

- **WHEN** 回复正常结束且用过工具
- **THEN** header 的 template 是 green，标题是「已完成」，subtitle 写用了几个工具

### Requirement: 已完成的步骤让位

已经做完的工具面板和折叠的工具汇总 MUST 使用灰色边框和更小的内边距；正在运行的工具面板 MUST 保持蓝色边框。工具面板正文 MUST 直接是内容（命令、路径、输出），不含 Command、Output、File、Error 这类英文标签。

#### Scenario: 一步做完、下一步在跑

- **WHEN** 前一个工具已完成、后一个还在运行
- **THEN** 完成的面板边框是 grey，运行中的面板边框是 blue
