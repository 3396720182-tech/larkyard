## 1. 实现

- [x] 1.1 `ticketd/config.py`：`done_ping()`、`done_ping_after()`
- [x] 1.2 `ticketd/templates.py`：`ping_message(..., done=)`，ready / failed 两种文案，结论取法与结果卡一致
- [x] 1.3 `ticketd/outbox.py`：`_done_ping_due` 按用户最近一次开口算到送达等了多久、同一次开口只推一次，`_ping` 按开关和它决定是否推

## 2. 验证

- [x] 2.1 单测 `tests/test_card.py`（spec 每个场景：ready、failed、结论截短去代码、短单不推、排队后短轮照推、waiting / dropped 不推、开关、门槛可调、需要回答照推、作为新消息发出不重复推、门槛写错不挡投递、晚送到照推、同一轮改口只推一次）
- [x] 2.2 全部单测

## 3. 文档

- [x] 3.1 `docs/spec.md` §7.1「T0137 调整」
- [x] 3.2 README（中英）「你会看到什么」和配置表、`config.example.env`、`CHANGELOG.md`
