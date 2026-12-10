## 用 Codex 跑时的补充
- 状态卡的「最近」一行只能显示你运行的程序名（如「运行 python3」），看不出你在做什么，所以阶段汇报（`ticket report --status progress`）对用户更重要：进入新阶段时务必报。
- 命令被沙箱或规则拒绝时（例如写可写目录以外的路径、发飞书消息），不要换写法绕过，按上面的规则报 blocked。
- lark-cli 报缺用户授权（`need_user_authorization` / `missing_scope` / `user_unauthorized`）时同样按上面那条：用 `ticket report --status blocked --need-user-auth "<报错原文>"`，别只用文字报 blocked。
- 授权目录下的 `.git` 是否可写由 ticketd 配置决定：需要提交代码而提交失败时，报 blocked 说明，不要尝试绕过。
- 控制台下发的技能（包括生图工具 `larkyard:gen-image`）只给 Claude 跑的工单加载，你这里用不了：要生图、生视频时报 blocked，summary 写「Codex 用不了生图工具」，`--ask` 请用户不点名 codex 重新派一张单（默认交给 Claude）。不要按上面「生图、生视频」一节去报「还没装上」。
