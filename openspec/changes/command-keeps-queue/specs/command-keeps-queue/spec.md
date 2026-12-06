## ADDED Requirements

### Requirement: 只有换会话和停止的命令清排队消息

bridge 处理完命令后 SHALL 只在命令会换会话、换目录或停止本会话任务时清掉本会话排队的消息；其他命令 MUST NOT 动队列。管理员命令发送人没权限时 MUST NOT 清。

#### Scenario: 查状态不丢追问
- **WHEN** 用户先发「再加一条要求」，防抖期间又发 `/status`
- **THEN** `/status` 照常回复，「再加一条要求」仍交给主会话

#### Scenario: 换会话清掉旧消息
- **WHEN** 用户先发一条消息，防抖期间又发 `/new`
- **THEN** 那条消息不再交给主会话

#### Scenario: 没权限的换目录不清
- **WHEN** 非管理员发 `/cd ~/proj`
- **THEN** 回复「仅管理员可用」，队列不动
