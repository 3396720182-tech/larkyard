> 状态：已实现（开源 + 控制台两半）。2026-12-10 用户审过。「待拍板」第 1、3、4、5 条按推荐；第 2 条改：**视频默认 Seedance 2.5 · 16:9 · 5 秒 · 480p**（图、音频照推荐）。控制台那一半在控制台仓库 `direct-gen-console`。

## 1. 规格

- [x] 1.1 proposal / design / specs（direct-gen），和用户确认「待拍板」

## 2. 测试（先写，跑一遍确认失败）

- [x] 2.1 `tests/test_direct.py` 解析：各类指令、冒号 / 空白、提示词为空、「画」后面直接跟内容不认、首尾参数（模型 / 比例 / 时长 / 分辨率 / 张数）认出并拿掉、中间的不动、全角冒号、大小写
- [x] 2.2 同一文件 判断：直出关着 / 没令牌 / 不是主人 / 不是指令都退回；同一条消息第二次退回
- [x] 2.3 生成（假网关）：图同步、带参考图；视频建任务 → 轮询 → 回送，重启后续查、幂等键不变；音频；网关错误原样回、不重试
- [x] 2.4 心跳：响应带 `direct: true/false` 写 kv，没有字段写 `"0"`
- [x] 2.5 bridge `tests/unit/larkyard/direct-gen.test.ts`：像指令才调 `ticket direct`；接了不进队列；退回照常进队列；附件路径传过去

## 3. 实现

- [x] 3.1 `ticketd/direct.py`：解析、判断、请求体、调网关、视频通道
- [x] 3.2 `db.STEPS` 第 2 步：`direct_jobs`
- [x] 3.3 `ticketd/console.py`：心跳响应的 `direct` 写 kv
- [x] 3.4 `ticketd/cli.py`：`ticket direct`；`ticketd/daemon.py`：视频通道
- [x] 3.5 `bridge/src/larkyard/direct-gen.ts`，`channel.ts` 在快速通道之前调
- [x] 3.6 `contracts/heartbeat.json`：响应字段 `direct`（契约补一节响应）

## 4. 文档

- [x] 4.1 spec 新增一节「直出」；CHANGELOG「未发布」；README 一段怎么用
- [x] 4.2 gen-image 技能说明：去掉「优化器是默认入口」的写法，改成「用户给的就是完整提示词时直接 raw」（控制台仓库）

## 5. 验证

- [x] 5.1 全量单测；bridge `pnpm test && pnpm typecheck`
- [x] 5.2 `scripts/check_private.py`
- [x] 5.3 `scripts/selftest.py`（动了守护进程主循环）
- [ ] 5.4 真机：自己开直出，飞书里发一次图、一次视频，记下从发出到收到的秒数，和工单流程对比

## 待拍板（2026-12-10 已定）

1. **指令词表（design D2）够不够、有没有导演常用的说法漏了？** 推荐先用这张表上线，导演用起来缺什么再加；「画」后面直接跟内容不认（太常见）。
2. **默认值**：图 Seedream 5.5 · 1:1 · 1 张；视频 Seedance 2.0 · 16:9 · 5 秒 · 720p；音频 Seed-Audio 1.5。推荐**照这个**，和 gen-image 现在的默认一致。
3. **群聊**：只认这台电脑的主人发的（网关按设备主人记账）。推荐**是**；导演在群里要给别人出图，就自己发。
4. **gen-image 技能说明里「优化器是默认入口」改掉（4.2）**：没开直出的人走工单时，也不再默认先跑优化器，用户给的提示词完整就直接 raw。推荐**改**，数据上本来就没人用优化器；这一条会让工单流程也快一些。
5. **控制台那一半（能力 + 心跳字段）在控制台仓库另起 `direct-gen-console`，两边一起做？** 推荐**是**。
