## ADDED Requirements

### Requirement: 同一个群或私聊的消息按到达顺序处理

bridge SHALL 让同一个 chatId 的消息按 SDK 交来的顺序依次走完收件流程（访问控制、命令、快速通道、入队），后一条 MUST NOT 在前一条走完之前开始；不同 chatId 之间 MUST NOT 互相等待。前一条超过 10 秒还没走完时 SHALL 放行后一条并记 `intake order-wait-timeout`。

#### Scenario: 引用回复后紧跟一句
- **WHEN** 用户引用一条非工单消息说「第一句」，`ticket lookup` 要 300ms，期间又发「第二句」
- **THEN** 主会话收到的这一批里「第一句」在「第二句」前面

#### Scenario: 别的群不受影响
- **WHEN** 群 A 的一条消息还在收件流程里
- **THEN** 群 B 的消息照常立即处理

#### Scenario: 前一条卡住
- **WHEN** 同一个群的前一条消息 10 秒还没处理完
- **THEN** 后一条照常处理，日志记 `intake order-wait-timeout`
