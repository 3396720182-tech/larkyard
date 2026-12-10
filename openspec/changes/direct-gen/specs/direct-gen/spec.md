## ADDED Requirements

### Requirement: 谁直出
控制台 SHALL 有内置能力 `direct-gen`，管理员逐人开通。心跳响应 SHALL 带 `direct`：设备主人同时有 `direct-gen` 和 `gen-image` 时为 true，否则 false。ticketd SHALL 把它记在 kv `console.direct`；响应里没有 `direct` 时 SHALL 记为不直出。没入网、没有网关令牌时 MUST NOT 直出。

#### Scenario: 管理员开了直出
- **WHEN** 管理员给张三勾上「直出」，张三电脑的下一次心跳成功
- **THEN** `console.direct` 是 `"1"`，张三之后带指令的消息直出

#### Scenario: 旧控制台
- **WHEN** 心跳响应里没有 `direct`
- **THEN** `console.direct` 是 `"0"`，所有消息照旧走主会话

### Requirement: 什么消息直出
`ticket direct` SHALL 只在以下都满足时接下消息：本机直出开着、网关令牌在、发送人是 `TICKETD_OWNER`、正文（去掉开头的 @）以设计里列的生成指令开头并跟着冒号或空白、提示词非空。任何一条不满足 SHALL 退回（退出码 1、不输出、不留记录），bridge 照常交给主会话。同一条消息 MUST NOT 直出两次。

#### Scenario: 带指令
- **WHEN** 主人发「/视频 16:9 5秒 雨夜霓虹街道，一个人撑伞走过」
- **THEN** 直出，类型视频，比例 16:9，时长 5 秒，提示词是「雨夜霓虹街道，一个人撑伞走过」

#### Scenario: 没带指令
- **WHEN** 主人发「帮我看看这张图哪里不对」并附一张图
- **THEN** 退回，交给主会话

#### Scenario: 「画」后面直接跟内容
- **WHEN** 主人发「画一只猫」
- **THEN** 退回（要写「画：一只猫」才直出）

#### Scenario: 群里别人发
- **WHEN** 群里不是主人的人发「/图 一只猫」
- **THEN** 退回

### Requirement: 提示词原样
直出 SHALL 只从提示词的首尾拿掉认出的参数写法（模型、比例、时长、分辨率、张数），其余文字 MUST 原样作为请求的 `prompt`，不改写、不扩写、不翻译。认不出的写法 SHALL 留在提示词里，参数用默认值。回执 SHALL 写明实际用的模型、比例、时长、分辨率。

#### Scenario: 中间的数字不动
- **WHEN** 主人发「/图 一张 16:9 的老电视机特写」
- **THEN** 比例用默认值，提示词是「一张 16:9 的老电视机特写」（16:9 在中间，是提示词的一部分）

### Requirement: 生成和回送
图和音频 SHALL 同步调网关；视频 SHALL 先建任务、回执，再由守护进程轮询，完成后回送。结果 SHALL 经发件箱回在原消息下面。网关或方舟的错误 SHALL 原样告诉用户，MUST NOT 自动重试、MUST NOT 改写提示词。视频任务 SHALL 先把请求键落库再提交，守护进程重启后接着查，MUST NOT 重复提交。

#### Scenario: 视频跨过重启
- **WHEN** 视频任务已提交，守护进程在生成期间重启
- **THEN** 重启后接着查同一个任务，完成后照常回送，网关只记一次账

#### Scenario: 额度不够
- **WHEN** 网关返回 `GatewayQuotaExceeded`
- **THEN** 回「直出失败：<网关给的说明>」，不重试
