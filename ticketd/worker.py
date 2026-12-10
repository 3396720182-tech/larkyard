from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import List, Optional

from . import config, gateway, host, paradigms, safefs, skills, templates

ASSIGNMENT = """# 工单 {id}：{title}

- 工单目录（当前 cwd）：{workdir}
- 可写目录：{scope}
- 结果文件：{workdir}/结果.md{sandbox}

## 用户原话
{request}

## 派单备注（只是背景，不是需求）
{note}{project}{paradigms}"""

FOLLOWUP = """## 用户追问（消息 {mid}）
{text}

先判断这条是否属于本工单范围：属于就处理；不属于就执行
`ticket report --status dropped --summary "<一句话>" --ask "<为什么不属于本单>"` 然后结束本轮。"""

# 压缩会话时的保留要求（2026-11-09 实测：不带要求时「已经部署过、不能再部署」这类决定会被丢掉，带上之后保住了）
COMPACT_PROMPT = ("/compact 压缩时必须逐条原样保留：用户明确做出的决定和限制（尤其是「不要做 / 不能再做」的）、授权和审批（可写目录、"
                  "沙箱外执行的申请和结果）、已经执行过的外部动作（部署、推送、发消息、花钱的生成）及其结果、未完成的事项和下一步、"
                  "用户最初的目标和验收标准、关键文件路径和函数名、工单号和工单目录、所属项目和项目档案路径、结果.md 里已写下的本单决定 / 禁区 / 项目现状、结果.md 里记的进度。"
                  "可以丢掉：读过的文件全文、命令的原始输出、探索过程。")

REMINDER = """---
本轮结束前必须执行一次：
`ticket report --status <ready|blocked|failed|dropped|waiting> --summary "<一句话，面向用户>" [--artifact <路径或链接>] [--ask "<一个具体问题>"]`"""

TRANSIENT_MARKERS = ("overloaded", "timed out", "timeout",
                     "econnreset", "econnrefused", "etimedout", "socket hang up", "connection error",
                     "fetch failed", "network error",
                     # 断网 / DNS：「API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)」（issue #10）
                     "enotfound", "eai_again", "getaddrinfo", "can't reach the api server", "enetunreach", "ehostunreach",
                     # Codex：网关断流 / 请求发不出去（重连 5 次后以 turn.failed 结束）
                     "stream disconnected", "error sending request")
TRANSIENT_RE = re.compile(r"\b(?:api error|error|status|http)\b[^\n]{0,20}?\b(?:408|429|5\d\d)\b")

# 账户级故障：重试不会好，所有工单一起失败，要用户去处理（充值、换 key、登录）。
# 实测（网关）：「Failed to authenticate. API Error: 403 insufficient balance」
ACCOUNT_MARKERS = (
    ("余额不足", ("insufficient balance", "insufficient account balance", "credit balance is too low",
                "insufficient_quota", "exceeded your current quota")),
    ("认证失败", ("failed to authenticate", "invalid api key", "invalid x-api-key", "authentication_error",
                "please run /login", "oauth token has expired")),
)


_short = templates.short


def _base(p) -> str:
    p = str(p or "").rstrip("/")
    return p.rsplit("/", 1)[-1] or p


def _program(command) -> str:
    """命令行里真正干活的程序名（跳过 cd），不展示参数和路径。"""
    for seg in re.split(r"&&|\|\||;|\|", str(command or "")):
        words = seg.split()
        while words and "=" in words[0] and not words[0].startswith(("=", "-")):
            words = words[1:]  # 跳过 FOO=bar 这类环境变量前缀
        if words and words[0] != "cd":
            return _short(_base(words[0]), 30)
    return "命令"


def step_label(name, inp) -> str:
    """把一次工具调用说成人话，给状态卡的「最近」一行用（不展示原始命令行）。"""
    inp = inp if isinstance(inp, dict) else {}
    name = str(name or "")
    if name == "Bash":
        d = inp.get("description")
        return _short(d, 40) if d else "运行 " + _program(inp.get("command", ""))
    if name == "Read":
        return "读 " + _base(inp.get("file_path"))
    if name in ("Edit", "MultiEdit"):
        return "改 " + _base(inp.get("file_path"))
    if name == "Write":
        return "写 " + _base(inp.get("file_path"))
    if name == "NotebookEdit":
        return "改 " + _base(inp.get("notebook_path"))
    if name in ("Grep", "Glob"):
        return "搜索 " + _short(inp.get("pattern", ""), 30)
    if name == "WebSearch":
        return "上网搜 " + _short(inp.get("query", ""), 30)
    if name == "WebFetch":
        return "看网页 " + _short(re.sub(r"^https?://", "", str(inp.get("url", ""))).split("/")[0], 30)
    if name in ("Agent", "Task"):
        return "派子代理：" + _short(inp.get("description") or inp.get("prompt") or "", 30)
    if name == "Skill":
        return "用技能 " + _short(inp.get("skill", ""), 30)
    if name == "TodoWrite":
        return "更新待办"
    if name.startswith("mcp__"):
        return "调用 " + _short(name.split("__")[-1], 30)
    return "调用 " + _short(name, 30)


def last_step(d: dict) -> Optional[str]:
    """assistant 事件里最后一个工具调用的人话描述；没有工具调用返回 None（纯文字不算一步）。"""
    if d.get("type") != "assistant":
        return None
    msg = d.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    step = None
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and c.get("type") == "tool_use":
                step = step_label(c.get("name"), c.get("input"))
    return step


def _ticket_project(ticket) -> Optional[str]:
    try:
        return ticket["project"] or None
    except (KeyError, IndexError):
        return None


def _project_section(ticket, con) -> str:
    """任务卡里的项目档案摘要（含前导空行）；没有项目或档案读不了时是空串（读不了记 project_brief_failed）。"""
    name = _ticket_project(ticket)
    if not name:
        return ""
    from . import metrics, projects
    try:
        path = projects.archive_path(name)
        return "\n\n" + projects.brief(path.read_text(encoding="utf-8"), str(path))
    except Exception as e:  # 档案不在 / 损坏 / 名字不合法：不放这一节，工单照常开工
        metrics.record(con, ticket["id"], "project_brief_failed", "任务卡读不了项目档案「%s」：%s" % (name, e))
        return ""


def compose_card(ticket, grant_paths: List[str], inputs, include_assignment: bool, con=None) -> str:
    parts = []
    if include_assignment:
        cat = ticket["cat"] if "cat" in ticket.keys() else None
        section = paradigms.card_section(paradigms.pick(cat, ticket["title"], ticket["request_text"]))
        parts.append(ASSIGNMENT.format(
            id=ticket["id"], title=ticket["title"], workdir=ticket["workdir"],
            scope="、".join([ticket["workdir"]] + list(grant_paths)) if grant_paths
            else templates.scope_text([]) + "（%s）" % ticket["workdir"],
            request=ticket["request_text"], note=ticket["router_note"] or "无", sandbox=_sandbox_line(ticket),
            project=_project_section(ticket, con),
            paradigms="\n\n" + section if section else ""))
    briefs = [i for i in inputs if i["kind"] == "project_brief"]
    for i in inputs:
        if i["kind"] == "assignment":
            continue
        if i["kind"] == "project_brief":
            # 改归属：只渲染最后一次，摘要按现在的归属现读；第一轮的任务卡已经带了摘要，只留通知
            if i is briefs[-1]:
                brief = "" if include_assignment else _project_section(ticket, con)
                parts.append("## 系统通知（改归属）\n%s%s" % (i["text"], brief))
        elif i["kind"] == "project_set_failed":
            parts.append("## 系统通知（改归属没成）\n%s" % i["text"])
        elif i["kind"] == "followup":
            parts.append(FOLLOWUP.format(mid=i["source_message_id"], text=i["text"]))
        elif i["kind"] == "run_result":
            parts.append(i["text"])  # 自带标题
        else:
            parts.append("## 系统通知（%s）\n%s" % (i["kind"], i["text"]))
    parts.append(REMINDER)
    return "\n\n".join(parts)


def _sandbox_line(ticket) -> str:
    """Claude worker 的沙箱事实（issue #21：worker 不知道自己的沙箱配了什么，把网络抖动误判成权限问题）。
    Codex 的沙箱由 codex 自己管，这里不写。"""
    if executor_of(ticket) != "claude":
        return ""
    return ("\n- 沙箱：只能写可写目录和临时目录；出网放开；连本机端口、unix socket（如 docker.sock）、"
            "在本机 bind socket 默认被拒，用户可以逐单放开（本机网络、某个 socket 路径）；"
            "ticketd 的控制台目录（放凭据）禁读禁写，不能授权。完整设置：%s"
            % (config.settings_dir() / ("%s.json" % ticket["id"])))


# worker 里禁用的 Claude Code 工具（T0140）：自己定时唤醒。ticketd 的 worker 一轮一个进程，定时唤醒让进程在本轮结束后
# 空挂着（期间用户追问投不进来，「等后台任务」也看不出来）；醒来时模型又常常已经错过了后台任务的完成通知，接着空等。
# 等后台任务靠 claude 自己的完成通知；通知被错过时由调度器补一轮（scheduler._missed_bg）。
DISALLOWED_TOOLS = ("ScheduleWakeup", "CronCreate")


def build_command(ticket, settings_path, prompt_text: str) -> List[str]:
    """旧接口（只给 Claude 用，保留给现有测试）；调度器走 executors.get(...).build_command。"""
    cmd = [config.claude_bin(), "-p", "--setting-sources", "user"]
    if ticket["session_started"]:
        cmd += ["--resume", ticket["session_id"]]
    else:
        cmd += ["--session-id", ticket["session_id"]]
    cmd += ["--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
            "--settings", str(settings_path), "--append-system-prompt", prompt_text,
            "--disallowedTools", ",".join(DISALLOWED_TOOLS)]
    if config.model():
        cmd += ["--model", config.model()]
    return cmd


def user_env(env: dict) -> dict:
    """按配置补上用户自己的环境（issue #19）：TICKETD_WORKER_ENV 白名单里的变量、TICKETD_WORKER_PATH 追加的目录。
    worker 和沙箱外执行的脚本共用。原地修改并返回 env。"""
    for name in config.worker_env_names():
        value = config.worker_env_value(name)
        if value is not None:
            env[name] = value
    extra = config.worker_path()
    if extra:
        have = env.get("PATH", "").split(os.pathsep)
        env["PATH"] = os.pathsep.join(have + [p for p in extra if p not in have])
    return env


def build_compact_command(ticket) -> List[str]:
    """压缩这张单的会话：只跑 /compact，不投递输入、不调用工具（dontAsk 且不给任何放行规则）。"""
    cmd = [config.claude_bin(), "-p", "--setting-sources", "user", "--resume", ticket["session_id"],
           "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk"]
    if config.compact_model():
        cmd += ["--model", config.compact_model()]
    return cmd + [COMPACT_PROMPT]


def context_tokens(d: dict) -> int:
    """assistant 事件这一次调用读入的上下文规模（新输入 + 缓存读 + 缓存写）；不是 assistant 事件返回 0。"""
    if d.get("type") != "assistant":
        return 0
    msg = d.get("message")
    u = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(u, dict):
        return 0
    total = 0
    for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        v = u.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            total += v
    return total


ENV_SKILLS = "LARKYARD_SKILLS_DIR"


def worker_env(ticket) -> dict:
    env = user_env(dict(os.environ))
    env["TICKETD_TICKET"] = ticket["id"]
    env["TICKETD_SPOOL"] = str(Path(ticket["workdir"]) / ".reports")
    env["PATH"] = str(config.bin_dir()) + os.pathsep + env.get("PATH", "")
    for name in (gateway.ENV_TOKEN, gateway.ENV_URL, gateway.ENV_STATE):
        env.pop(name, None)  # 只认这一轮签的，不继承守护进程环境里的
    env.update(gateway.worker_env(ticket["id"]))  # 生图网关的子令牌（spec §12），没入网 / 没领到时为空
    env.pop(ENV_SKILLS, None)
    plugin = skills.plugin_dir() if executor_of(ticket) == "claude" else None
    if plugin:  # 控制台下发技能的插件目录（和 --plugin-dir 同一个）：worker 凭它判断生图工具在不在（T0123）
        env[ENV_SKILLS] = plugin
    env["TICKETD_PROJECTS"] = str(config.projects_dir())  # 沙箱里 ticket project set 要查项目在不在；config.env 沙箱里未必读得到
    name = _ticket_project(ticket)
    if name:
        from . import projects
        try:
            env["TICKETD_PROJECT_ARCHIVE"] = str(projects.archive_path(name))
        except Exception:
            pass
    if executor_of(ticket) == "codex" and config.codex_home():
        env["CODEX_HOME"] = config.codex_home()
    if host.is_windows():
        _windows_env(env, ticket)
    return env


def _windows_env(env: dict, ticket) -> None:
    """Windows 上 worker 的附加环境（spec §3.2）：
    - Python（ticket 命令）输出 UTF-8，Git Bash 里中文不乱码；
    - Claude：Bash 工具用 Git Bash（不是 System32 里的 WSL 入口）；关掉 PowerShell 工具（它不经过 shell 前缀，
      等于绕开沙箱）；TICKETD_WIN_SANDBOX=srt 时用 CLAUDE_CODE_SHELL_PREFIX 把每条 Bash 命令套进 sandbox-runtime。"""
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if executor_of(ticket) != "claude":
        return
    bash = host.git_bash()
    if bash:
        env["CLAUDE_CODE_GIT_BASH_PATH"] = bash
        env["TICKETD_BASH"] = bash.replace("\\", "/")
    env["CLAUDE_CODE_USE_POWERSHELL_TOOL"] = "0"
    env.pop("CLAUDE_CODE_SHELL_PREFIX", None)
    if config.win_sandbox() == "srt":
        from . import perms
        env["CLAUDE_CODE_SHELL_PREFIX"] = str(config.bin_dir() / "ticketd-wsandbox").replace("\\", "/")
        env["TICKETD_SRT_SETTINGS"] = str(perms.srt_settings_path(ticket["id"])).replace("\\", "/")
        env["TICKETD_SRT"] = (srt_path(env.get("PATH")) or config.srt_bin()).replace("\\", "/")
        # 包装脚本把命令写在这里再交给 srt（srt-sandbox 账户要能读到，所以放在工单目录里）
        env["TICKETD_SANDBOX_DIR"] = str(Path(ticket["workdir"]) / ".sandbox").replace("\\", "/")
        # srt 只给命令一份干净的环境：这些变量由包装脚本带进去（ticket report / ticket project set 和报 ready 前的
        # 项目档案检查、生图网关、用户白名单里的变量）
        names = ["TICKETD_TICKET", "TICKETD_SPOOL", "TICKETD_PYTHON", "TICKETD_HOME", "PYTHONUTF8", "PYTHONIOENCODING",
                 "TICKETD_PROJECTS", "TICKETD_PROJECT_ARCHIVE",
                 "LARK_CHANNEL", "LARK_CHANNEL_HOME", "LARK_CHANNEL_PROFILE", "LARK_CHANNEL_CONFIG",
                 "LARKSUITE_CLI_CONFIG_DIR", gateway.ENV_TOKEN, gateway.ENV_URL, gateway.ENV_STATE] + list(
                     config.worker_env_names())
        env["TICKETD_SANDBOX_ENV"] = " ".join(n for n in dict.fromkeys(names) if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", n))


def srt_path(path=None) -> str:
    """sandbox-runtime 命令行的完整路径；找不到返回空串。"""
    import shutil
    b = config.srt_bin()
    if os.path.dirname(b):
        return b if os.path.isfile(b) else ""
    return shutil.which(b, path=path) or ""


def windows_preflight(ticket) -> None:
    """Windows 上起 Claude worker 之前的检查：沙箱要用的东西不在就不起（和 macOS / Linux 的 failIfUnavailable
    一样宁可不跑也不裸跑），报错原样进「无法启动 worker」的汇报，用户照着装好后回复「继续」。"""
    if not host.is_windows() or executor_of(ticket) != "claude":
        return
    if not host.git_bash():
        raise OSError("没找到 Git Bash：先装 Git for Windows（https://git-scm.com/download/win），"
                      "或在 config.env 里设 CLAUDE_CODE_GIT_BASH_PATH")
    if config.win_sandbox() == "srt" and not srt_path():
        raise OSError("Windows 沙箱没装好：没找到 sandbox-runtime（srt）。执行 "
                      "npm install -g @anthropic-ai/sandbox-runtime，再执行一次 npx @anthropic-ai/sandbox-runtime "
                      "windows-install（会弹一次管理员确认）；"
                      "确实不要沙箱时在 config.env 里写 TICKETD_WIN_SANDBOX=off")


def executor_of(ticket) -> str:
    try:
        return ticket["executor"] or "claude"
    except (KeyError, IndexError):
        return "claude"


def _result_text(content) -> str:
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    return str(content)


def summarize_event(d: dict) -> List[str]:
    t = d.get("type")
    out: List[str] = []
    if t == "system" and d.get("subtype") == "init":
        out.append("会话就绪 %s" % d.get("session_id"))
    elif t == "system" and d.get("subtype") == "notice":  # Codex 的 error 事件（含自动重连提示）
        out.append("提示：%s" % _short(d.get("text"), 200))
    elif t == "assistant":
        msg = d.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            content = []
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                inp = c.get("input") or {}
                target = (inp.get("command") or inp.get("file_path") or inp.get("pattern")
                          or inp.get("url") or inp.get("query") or json.dumps(inp, ensure_ascii=False))
                out.append("调用 %s：%s" % (c.get("name"), _short(target)))
            elif c.get("type") == "text" and (c.get("text") or "").strip():
                out.append("说：%s" % _short(c["text"], 200))
    elif t == "user":
        msg = d.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                    out.append("工具报错：%s" % _short(_result_text(c.get("content")), 200))
    elif t == "result":
        # is_error 时 Claude Code 的 subtype 仍是 success，不能照抄（issue #15）
        how = "出错（%s）" % _short(result_error_text(d), 120) if d.get("is_error") else d.get("subtype")
        out.append("本轮结束：%s，用时 %.0fs，被拒操作 %d 次" % (
            how, (d.get("duration_ms") or 0) / 1000.0, len(d.get("permission_denials") or [])))
    return out


def is_action(d: dict) -> bool:
    """是否算一次「动作」：任何代理（含子代理）发起工具调用、收到工具结果，或后台任务报进度、结束。"""
    t = d.get("type")
    if t == "system":
        return d.get("subtype") in ("task_progress", "task_notification")
    if t not in ("assistant", "user"):
        return False
    msg = d.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return False
    want = "tool_use" if t == "assistant" else "tool_result"
    return any(isinstance(c, dict) and c.get("type") == want for c in content)


class StreamTail:
    """增量读取 stream-json 文件，只返回完整的行。"""

    def __init__(self, path, offset: int = 0):
        self.path = Path(path)
        self.offset = offset
        self.buf = b""

    MAX_READ = 1024 * 1024

    def read_events(self) -> List[dict]:
        try:
            fd = safefs.open_read(self.path)  # 工单目录由 worker 控制：不跟随链接、不在 FIFO 上阻塞
        except OSError:
            return []
        if fd is None:
            return []
        try:
            data = safefs.read_at(fd, self.offset, self.MAX_READ)
        finally:
            os.close(fd)
        self.offset += len(data)
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        if len(self.buf) > self.MAX_READ:
            self.buf = b""  # 超长的半行直接丢弃，防止内存无限增长
        events = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(ev, dict):
                events.append(ev)
        return events


def result_error_text(result_event: Optional[dict]) -> str:
    """本轮 result 事件是错误时的报错原文（模型接口报错等）；不是错误返回空串。"""
    if not isinstance(result_event, dict) or not result_event.get("is_error"):
        return ""
    return str(result_event.get("result") or result_event.get("subtype") or "").strip()


SESSION_MISSING = "no conversation found with session id"


def session_missing(result_event: Optional[dict], stderr_text: str) -> bool:
    """claude --resume 的会话不存在（T0140：0 秒退出，result.errors 和 stderr 都是「No conversation found with
    session ID: …」）。原样重试永远不会好，要换新会话。"""
    errs = result_event.get("errors") if isinstance(result_event, dict) else None
    parts = [stderr_text or "", result_error_text(result_event)]
    if isinstance(errs, list):
        parts += [e for e in errs if isinstance(e, str)]
    text = "\n".join(parts)
    return SESSION_MISSING in text.lower()


CLIENT_ERROR_RE = re.compile(r"\bapi error:?\s*(?:400|404|413|422)\b")


def is_client_error(text: str) -> bool:
    """模型接口返回的请求错误（4xx，不含限流和账户问题）：请求本身被拒，原样重试不会好。"""
    return bool(text) and bool(CLIENT_ERROR_RE.search(text.lower()))


def account_error(*texts: str) -> Optional[str]:
    """报错里认出账户级故障时返回「余额不足」/「认证失败」，否则 None。余额判断在前（网关常把余额不足报成认证失败）。"""
    low = "\n".join(t for t in texts if t).lower()
    for label, markers in ACCOUNT_MARKERS:
        if any(m in low for m in markers):
            return label
    return None


RATE_LIMIT_RE = re.compile(r"\b(?:api error|error|status|http)\b[^\n]{0,20}?\b429\b|rate[ _-]?limit")
SERVER_RE = re.compile(r"\b(?:api error|error|status|http)\b[^\n]{0,20}?\b5\d\d\b")
NETWORK_MARKERS = ("econnreset", "econnrefused", "etimedout", "socket hang up", "connection error", "fetch failed",
                   "network error", "enotfound", "eai_again", "getaddrinfo", "can't reach the api server",
                   "enetunreach", "ehostunreach", "stream disconnected", "error sending request", "timed out", "timeout")


def error_code(*texts: str, result_event: Optional[dict] = None) -> str:
    """模型接口错误归类，只返回写死的枚举值（匿名统计用，绝不带出原文）：
    balance / auth / rate_limit / overloaded / network / server_5xx / client_4xx / other。"""
    acct = account_error(*texts)
    if acct:
        return "balance" if acct == "余额不足" else "auth"
    st = result_event.get("api_error_status") if isinstance(result_event, dict) else None
    low = "\n".join(t for t in texts if t).lower()
    if st == 429 or RATE_LIMIT_RE.search(low):
        return "rate_limit"
    if st == 529 or "overloaded" in low:
        return "overloaded"
    if any(m in low for m in NETWORK_MARKERS):
        return "network"
    if (isinstance(st, int) and st >= 500) or SERVER_RE.search(low):
        return "server_5xx"
    if (isinstance(st, int) and 400 <= st < 500) or is_client_error(low):
        return "client_4xx"
    return "other"


def bg_task_event(d: dict):
    """后台任务事件：返回 ("start", task_id, 描述) / ("end", task_id, "")；其他事件返回 None。
    Claude Code 对后台 Bash、后台子代理发 system/task_started，结束（完成、失败、被停）时发 system/task_notification。"""
    if d.get("type") != "system":
        return None
    tid = d.get("task_id")
    if not isinstance(tid, str) or not tid:
        return None
    sub = d.get("subtype")
    if sub == "task_started":
        desc = d.get("description") or d.get("task_type") or "后台任务"
        return ("start", tid, _short(desc, 60))
    if sub == "task_notification":
        return ("end", tid, "")
    return None


BG_SUMMARY_CHARS = 6000  # 子代理的完成通知里 summary 就是它交回的全文（T0140 约 4000 字），output_file 是原始对话记录


def bg_task_is_background(d: dict) -> bool:
    """task_started 是不是 worker 自己放到后台的任务。Claude Code 2.1.316 对较长的前台 Bash 也发 task_started /
    task_notification（is_backgrounded=False）；子代理自己跑的命令带 parent_task_id / owned_by_subagent。"""
    return bool(d.get("is_backgrounded")) and not d.get("parent_task_id") and not d.get("owned_by_subagent")


def bg_task_moved_to_background(d: dict) -> bool:
    """前台命令中途被转到后台：system/task_updated，patch.is_backgrounded=True。"""
    patch = d.get("patch")
    return (d.get("type") == "system" and d.get("subtype") == "task_updated" and isinstance(d.get("task_id"), str)
            and isinstance(patch, dict) and patch.get("is_backgrounded") is True)


def bg_task_done(d: dict) -> Optional[dict]:
    """后台任务的完成通知（system/task_notification）里给下一轮看的东西：状态 / 结果文件 / 摘要。"""
    if d.get("type") != "system" or d.get("subtype") != "task_notification":
        return None
    return {"status": _short(str(d.get("status") or ""), 40), "output_file": _short(str(d.get("output_file") or ""), 300),
            "summary": _short(str(d.get("summary") or ""), BG_SUMMARY_CHARS)}


def is_transient(exit_code: Optional[int], result_event: Optional[dict], stderr_text: str) -> bool:
    if result_event is not None:
        st = result_event.get("api_error_status")
        if isinstance(st, int) and (st in (408, 429) or st >= 500):
            return True
        if exit_code == 0 and not result_event.get("is_error"):
            return False
    text = stderr_text or ""
    if result_event is not None and result_event.get("is_error"):
        text += "\n" + str(result_event.get("result") or "")
    low = text.lower()
    return any(m in low for m in TRANSIENT_MARKERS) or bool(TRANSIENT_RE.search(low))
