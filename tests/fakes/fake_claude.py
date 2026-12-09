#!/usr/bin/env python3
"""测试用的 claude：行为由任务卡里最后一个 [[fake:<mode>]] 标记决定。"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

argv = sys.argv[1:]
card = sys.stdin.read()
with Path(".fake_argv.jsonl").open("a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": argv, "card": card}, ensure_ascii=False) + "\n")
# 模拟会话记忆：--resume 时卡片里可能没有标记（如 retry 通知），沿用本工单之前卡片里的最后一个标记
history = [json.loads(x)["card"] for x in Path(".fake_argv.jsonl").read_text(encoding="utf-8").splitlines() if x]
modes = re.findall(r"\[\[fake:([a-z_]+)\]\]", "\n".join(history))
mode = modes[-1] if modes else "ready"
if os.environ.get("FAKE_MODE_OVERRIDE") and "--session-id" in argv:  # 换会话后的首轮按测试指定的行为
    mode = os.environ["FAKE_MODE_OVERRIDE"]
sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else argv[argv.index("--resume") + 1]


def emit(d):
    print(json.dumps(d, ensure_ascii=False), flush=True)


def report(*args):
    subprocess.run(["ticket", "report"] + list(args), check=True)


if "--resume" in argv and Path(".lost_sessions").exists() and sid in Path(".lost_sessions").read_text().split():
    # 会话在 claude 里不存在（T0140）：真实 claude 不发 init，0 秒退出，stderr 和 result.errors 都是这句
    msg = "No conversation found with session ID: %s" % sid
    sys.stderr.write(msg + "\n")
    emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 0,
          "session_id": sid, "total_cost_usd": 0, "errors": [msg]})
    sys.exit(1)
emit({"type": "system", "subtype": "init", "session_id": sid})
if argv and argv[-1].startswith("/compact"):
    # 会话压缩（ticketd 在上下文很大时先跑这一轮）：不读任务卡、不汇报
    once = Path(".compact_failed_once")
    if os.environ.get("FAKE_COMPACT_SLEEP"):  # 压缩跑得慢：测暂停 / 停止打断压缩
        time.sleep(float(os.environ["FAKE_COMPACT_SLEEP"]))
    if os.environ.get("FAKE_COMPACT_FAIL") and not (os.environ.get("FAKE_COMPACT_FAIL_ONCE") and once.exists()):
        once.write_text("1")
        msg = os.environ["FAKE_COMPACT_FAIL"]
        if msg == "1":
            msg = "API Error: 400 compaction failed"
        emit({"type": "result", "subtype": "success", "is_error": True, "result": msg})
        sys.exit(1)
    emit({"type": "system", "subtype": "compact_boundary"})
    emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10,
          "total_cost_usd": float(os.environ.get("FAKE_COMPACT_COST", "0"))})
    sys.exit(0)
if mode == "ready":
    msg = {"content": [{"type": "text", "text": "做完了"}]}
    if os.environ.get("FAKE_CTX"):  # 这一轮的上下文规模（真实 claude 在 assistant 事件的 usage 里报）
        msg["usage"] = {"input_tokens": 10, "cache_read_input_tokens": int(os.environ["FAKE_CTX"]),
                        "cache_creation_input_tokens": 100}
    emit({"type": "assistant", "message": msg})
    report("--status", "ready", "--summary", "已完成测试任务", "--artifact", "结果.md")
elif mode == "blocked":
    report("--status", "blocked", "--summary", "需要权限", "--ask", "能授权 /x 吗？")
elif mode == "noreport":
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "我忘了汇报"}]}})
elif mode == "transient":
    sys.stderr.write("API Error: 529 overloaded\n")
    sys.exit(1)
elif mode == "transient_until_marker":
    # 网络 / 接口故障，直到测试放下 .recovered 标记（模拟恢复）
    if not Path(".recovered").exists():
        sys.stderr.write("API Error: 529 overloaded\n")
        sys.exit(1)
    report("--status", "ready", "--summary", "恢复后接着做完了")
elif mode == "transient_once":
    marker = Path(".transient_done")
    if not marker.exists():
        marker.write_text("1")
        sys.stderr.write("API Error: 529 overloaded\n")
        sys.exit(1)
    report("--status", "ready", "--summary", "重试后完成")
elif mode == "sleep":
    time.sleep(60)
    report("--status", "ready", "--summary", "睡醒了")
elif mode == "ready_child":
    child = subprocess.Popen(["sleep", "60"])
    Path(".child_pid").write_text(str(child.pid))
    report("--status", "ready", "--summary", "留下了后台进程")
elif mode in ("orphan", "orphan_ready"):
    # 像真实 Bash 工具那样逃出 worker 进程组，但继承 worker 的环境变量
    child = subprocess.Popen(["sleep", "60"], start_new_session=True)
    Path(".child_pid").write_text(str(child.pid))
    if mode == "orphan":
        time.sleep(60)
    else:
        report("--status", "ready", "--summary", "留下了脱组进程")
elif mode == "reassign_b":
    # 用户说「归到 B」：按 worker 提示改归属、报 progress 结束本轮；下一轮拿到 B 的摘要后报 ready
    if "改到项目「B」" in card:
        v = re.search(r"^- 版本：(\d+)$", Path(os.environ["TICKETD_PROJECT_ARCHIVE"]).read_text(encoding="utf-8"), re.M)
        Path("结果.md").write_text("## 本单决定\n- 无\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：%s\n按 B 做完\n"
                                 % v.group(1), encoding="utf-8")
        report("--status", "ready", "--summary", "按 B 的档案做完了")
    else:
        subprocess.run(["ticket", "project", "set", "B"], check=True)
        report("--status", "progress", "--summary", "已申请改到 B")
elif mode == "reassign_same":
    # 申请改到本来就在的项目 A：报 progress 结束本轮；下一轮拿到「不用改归属」的通知后报 ready
    if "不用改归属" in card:
        v = re.search(r"^- 版本：(\d+)$", Path(os.environ["TICKETD_PROJECT_ARCHIVE"]).read_text(encoding="utf-8"), re.M)
        Path("结果.md").write_text("## 本单决定\n- 无\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：%s\n按 A 做完\n"
                                 % v.group(1), encoding="utf-8")
        report("--status", "ready", "--summary", "按 A 接着做完了")
    else:
        subprocess.run(["ticket", "project", "set", "A"], check=True)
        report("--status", "progress", "--summary", "已申请改到 A")
elif mode == "reassign_b_crash":
    # 改了归属、报了 progress，随后模型接口出错退出：要按临时故障重试，不能当成正常的交接轮
    if "改到项目「B」" in card:
        v = re.search(r"^- 版本：(\d+)$", Path(os.environ["TICKETD_PROJECT_ARCHIVE"]).read_text(encoding="utf-8"), re.M)
        Path("结果.md").write_text("## 本单决定\n- 无\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：%s\n按 B 做完\n"
                                 % v.group(1), encoding="utf-8")
        report("--status", "ready", "--summary", "重试后按 B 做完了")
    else:
        subprocess.run(["ticket", "project", "set", "B"], check=True)
        report("--status", "progress", "--summary", "已申请改到 B")
        sys.stderr.write("API Error: 529 overloaded\n")
        sys.exit(1)
elif mode == "progress":
    report("--status", "progress", "--summary", "写核心代码")
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "echo hi"}}]}})
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "content": "hi"}]}})
    report("--status", "ready", "--summary", "分阶段完成")
elif mode == "linger":
    # 交了终态汇报、本轮也结束了，但进程还挂着（像真实 claude 在等后台子代理）
    report("--status", "ready", "--summary", "做完了但进程还挂着")
    emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "permission_denials": []})
    time.sleep(60)
elif mode == "stall":
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "sleep 600"}}]}})
    time.sleep(60)
elif mode in ("bg_wait", "bg_api_error"):
    # 照 T0005 的真实 stream：后台 Bash 起任务 → 本轮 result（不交汇报）→ 等任务通知 → 唤醒模型接着做
    bg_seconds = float(os.environ.get("FAKE_BG_SECONDS", "3"))
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {
        "command": "genshot shoot", "run_in_background": True}}]}})
    emit({"type": "system", "subtype": "task_started", "task_id": "b1", "description": "后台批量出镜头",
          "task_type": "local_bash"})
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "content": "started"}]}})
    if mode == "bg_wait":
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "后台在跑，跑完我再汇报"}]}})
        emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "permission_denials": []})
    else:
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text":
              "Failed to authenticate. API Error: 403 insufficient balance"}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "duration_ms": 10,
              "result": "Failed to authenticate. API Error: 403 insufficient balance", "permission_denials": []})
    time.sleep(bg_seconds)
    emit({"type": "system", "subtype": "task_notification", "task_id": "b1", "status": "completed"})
    emit({"type": "system", "subtype": "init", "session_id": sid})
    if mode == "bg_api_error":
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text":
              "Failed to authenticate. API Error: 403 Insufficient account balance"}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "duration_ms": 0,
              "result": "Failed to authenticate. API Error: 403 Insufficient account balance"})
        sys.exit(1)
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {
        "command": "genshot sheet", "description": "出联系表"}}]}})
    report("--status", "ready", "--summary", "后台任务跑完了")
elif mode == "fg_task_noreport":
    # 只有前台命令的任务事件、没交汇报：照常记失败，不补一轮
    emit({"type": "system", "subtype": "task_started", "task_id": "bfg", "description": "跑全部单测",
          "task_type": "local_bash", "is_backgrounded": False})
    emit({"type": "system", "subtype": "task_notification", "task_id": "bfg", "status": "completed", "output_file": ""})
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "我忘了汇报"}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "permission_denials": []})
elif mode in ("bg_agent_missed", "bg_agent_missed_always"):
    # T0140：后台子代理在本轮还在干活时就结束了（通知夹在轮中），模型没注意到，结束本轮、没交汇报，进程退出
    if mode == "bg_agent_missed" and "后台任务已经结束" in card:
        report("--status", "ready", "--summary", "读了审查结果接着做完了")
        sys.exit(0)
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Agent", "input": {
        "description": "对抗审查", "run_in_background": True}}]}})
    # 真实 claude 对较长的前台命令、子代理自己的命令也发任务事件（is_backgrounded=False / 带 parent_task_id）
    emit({"type": "system", "subtype": "task_started", "task_id": "bfg", "description": "跑全部单测",
          "task_type": "local_bash", "is_backgrounded": False})
    emit({"type": "system", "subtype": "task_notification", "task_id": "bfg", "status": "completed",
          "output_file": "", "summary": "前台命令跑完了"})
    emit({"type": "system", "subtype": "task_started", "task_id": "a1", "description": "对抗审查",
          "task_type": "local_agent", "is_backgrounded": True})
    emit({"type": "system", "subtype": "task_started", "task_id": "bsub", "description": "子代理里的命令",
          "task_type": "local_bash", "is_backgrounded": False, "parent_task_id": "a1", "owned_by_subagent": True})
    emit({"type": "system", "subtype": "task_notification", "task_id": "bsub", "status": "completed", "summary": "子代理命令"})
    emit({"type": "system", "subtype": "task_started", "task_id": "b2", "description": "后台端到端",
          "task_type": "local_bash", "is_backgrounded": False})
    emit({"type": "system", "subtype": "task_updated", "task_id": "b2", "patch": {"is_backgrounded": True}})
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "content": "started"}]}})
    emit({"type": "system", "subtype": "task_notification", "task_id": "a1", "status": "completed",
          "output_file": "/tmp/fake-tasks/a1.output", "summary": "审查发现 3 个问题。" + "细节" * 400 + "【结论末尾】"})
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "等审查子代理的结果"}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "permission_denials": []})
elif mode == "poison":
    msg = "API Error: 400 tool_result content[1] is a document, which the tool-result protocol cannot represent"
    emit({"type": "result", "subtype": "success", "is_error": True, "duration_ms": 10, "result": msg})
    sys.exit(1)
elif mode == "balance_until_marker":
    # 余额不足，直到测试放下 .topped_up 标记（模拟用户充值）
    if not Path(".topped_up").exists():
        emit({"type": "result", "subtype": "success", "is_error": True, "duration_ms": 10,
              "result": "Failed to authenticate. API Error: 403 insufficient balance"})
        sys.exit(1)
    report("--status", "ready", "--summary", "充值后接着做完了")
elif mode == "run_request":
    # 申请沙箱外执行；拿到执行结果的那一轮把结果写进汇报
    if "沙箱外执行结果" in card:
        report("--status", "ready", "--summary", "拿到执行结果：" + card[card.index("退出码"):][:300].replace("\n", " "))
    else:
        Path("push.sh").write_text(os.environ.get("FAKE_RUN_SCRIPT", "echo hello-from-outside\necho run=$TICKETD_RUN\npwd\n"))
        report("--status", "blocked", "--summary", "要推送", "--run", "push.sh")
elif mode in ("hang_tool", "busy_tool"):
    # 像 Bash 工具那样起一个子进程跑命令：hang_tool 一直挂着不耗 CPU（卡在网络盘上那种），busy_tool 是在算的慢命令
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {
        "command": "ls /Volumes/x", "description": "列网络盘"}}]}})
    time.sleep(0.5)
    code = ("import time; time.sleep(600)" if mode == "hang_tool"
            else "import time\nt=time.time()\nwhile time.time()-t<float(%s): pass" % os.environ.get("FAKE_BUSY_SECONDS", "4"))
    child = subprocess.Popen([sys.executable, "-c", code])
    Path(".child_pid").write_text(str(child.pid))
    rc = child.wait()
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": rc != 0,
                                                    "content": "Exit code %s" % rc}]}})
    if rc != 0:
        report("--status", "blocked", "--summary", "列网络盘的命令卡住被中断了", "--ask", "网络盘是不是断了？")
    else:
        report("--status", "ready", "--summary", "慢命令跑完了")
elif mode == "balance":
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text":
          "Failed to authenticate. API Error: 403 insufficient balance"}]}})
    emit({"type": "result", "subtype": "success", "is_error": True, "duration_ms": 10,
          "result": "Failed to authenticate. API Error: 403 insufficient balance"})
    sys.exit(1)
elif mode == "sleep_child":
    child = subprocess.Popen(["sleep", "60"])
    Path(".child_pid").write_text(str(child.pid))
    time.sleep(60)
final = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 10, "permission_denials": []}
if os.environ.get("FAKE_COST"):  # 会话累计成本（和真实 claude 一样按会话累计，不是本轮）
    final["total_cost_usd"] = float(os.environ["FAKE_COST"])
emit(final)
