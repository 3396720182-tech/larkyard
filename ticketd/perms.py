from __future__ import annotations

import json
import os
from pathlib import Path
from typing import List, Optional

from . import config, host

# V1 实测（spec §6）：lark-cli 在沙箱里做 TLS 校验需要这些 mach 服务（只有 macOS 有，Linux 上不写这一项）
MACH_LOOKUP = ["com.apple.trustd.agent", "com.apple.trustd", "com.apple.SecurityServer", "com.apple.securityd"]
# 这份 deny 列表只是防误发的护栏，不是安全边界
DENY = [
    "Bash(lark-cli im +messages-send:*)", "Bash(lark-cli im +messages-reply:*)",
    "Bash(lark-cli im messages forward:*)", "Bash(lark-cli im messages merge_forward:*)",
    "Bash(lark-cli im messages urgent_app:*)", "Bash(lark-cli im messages urgent_sms:*)",
    "Bash(lark-cli im messages urgent_phone:*)", "Bash(lark-cli im messages delete:*)",
    "Bash(lark-cli im threads forward:*)",
    "Bash(lark-cli api POST /open-apis/im:*)", "Bash(lark-cli api PUT /open-apis/im:*)",
    "Bash(lark-cli api PATCH /open-apis/im:*)", "Bash(lark-cli api DELETE /open-apis/im:*)",
]
BASE_ALLOW = ["Read", "Glob", "Grep", "WebFetch", "WebSearch", "Bash", "TodoWrite", "Agent"]


def rule_paths(p: str) -> List[str]:
    """权限规则里的路径写法（规则格式是 Tool(/<路径>/**)，路径自带开头的 "/"）。
    Windows：Claude Code 先把路径规整成 POSIX 形式再匹配（C:\\Users\\a → /c/Users/a）；盘符大小写两种都写，
    不赌匹配是否区分大小写。UNC 路径（\\\\srv\\share）写成 //srv/share。其他平台原样。"""
    if not host.is_windows():
        return [p]
    q = p.replace("\\", "/")
    if len(q) >= 2 and q[1] == ":" and q[0].isalpha():
        rest = q[2:] if q[2:].startswith("/") else "/" + q[2:]
        return ["/%s%s" % (q[0].lower(), rest.rstrip("/")), "/%s%s" % (q[0].upper(), rest.rstrip("/"))]
    return [q.rstrip("/")]


def writable_paths(workdir: str, grant_paths: List[str]) -> List[str]:
    return [str(Path(workdir).resolve())] + [str(Path(g).resolve()) for g in grant_paths]


def _existing_on_linux(paths: List[str], keep: int) -> List[str]:
    """Linux 上沙箱是 bubblewrap，给它一个不存在的绑定路径会整条命令起不来；前 keep 个（工单目录和授权目录）
    原样保留，其余的（lark-cli、临时目录这类附带路径）不存在就不写。macOS 不过滤，生成的设置保持不变。"""
    if host.is_linux():  # 只有 bubblewrap 会因为不存在的绑定路径起不来；其他平台原样
        return paths[:keep] + [p for p in paths[keep:] if os.path.isdir(p)]
    return paths


def secret_dirs() -> List[str]:
    """worker 读不到也写不了的目录（spec §12「凭据不进 worker」）：控制台目录里放设备令牌，以后 ticketd 代持的
    网关令牌也放这里；诊断包目录（diag.diag_dir()）里是各张单的原话和日志，worker 不能读、也不能换掉要发的文件。
    解析后的真实路径和字面路径不同时两个都写。"""
    out = []
    for name in ("console", "diag"):
        d = config.home() / name
        for p in (str(d.absolute()), str(d.resolve())):
            if p not in out:
                out.append(p)
    return out


def secret_files() -> List[str]:
    """worker 读不到也写不了的单个文件：bridge 各 profile 的卡片回调签名密钥（平台路线图 P0-4，
    bridge/src/card/callback-key.ts）。worker 读到它就能给自己用 lark-cli 发的卡片按钮伪造签名，
    主人一点就以主人身份执行。profile 目录在 bridge 配好后才有，所以每轮生成设置时现找；
    还没有的 profile 下一轮再写（bridge 第一次启动才生成密钥，那之前没有可读的）。"""
    from . import bridge
    out: List[str] = []
    root = bridge.lc_home() / "profiles"
    try:
        profiles = sorted(root.iterdir())
    except OSError:
        return out
    for d in profiles:
        f = d / "callback-key"
        if not f.is_file():
            continue
        for p in (str(f.absolute()), str(f.resolve())):
            if p not in out:
                out.append(p)
    return out


def readonly_dirs() -> List[str]:
    """worker 能读、不能写的目录（spec §12「下发技能」）：控制台下发的技能和它们的凭据。授权目录再宽也不能改，
    否则一张单的 worker 能改掉别的单要加载的技能。路径和 skills.root() 一致；真实路径不同时两个都写。"""
    d = config.home() / "skills"
    out = [str(d.absolute())]
    real = str(d.resolve())
    if real not in out:
        out.append(real)
    return out


# 主会话工作区里会被主会话（Claude Code / Codex）当成指令或配置读取、在沙箱外生效的文件（平台路线图 P0-5）。
# .claude/ 是目录，单独列进 protected_dirs()
WORKSPACE_CONTROL_FILES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", ".mcp.json")


def _workspace_roots() -> List[str]:
    """主会话工作区的字面路径和真实路径；没配就是空。"""
    from . import workspace
    ws = workspace.bridge_workspace()
    if not ws:
        return []
    c = Path(ws).expanduser()
    if not c.is_absolute():
        return []
    out: List[str] = []
    for p in (str(c.absolute()), str(c.resolve())):
        if p not in out:
            out.append(p)
    return out


def protected_dirs() -> List[str]:
    """worker 写进去的东西会在沙箱外执行的目录（平台路线图 P0-5，spec §6「禁写目录」）：ticketd 自己的数据和代码
    （$TICKETD_HOME 含 app / bin / bridge / runtime / settings、正在运行的这份代码 config.REPO：受管安装时是
    $TICKETD_HOME/app/versions/<v>，不是源码克隆）、Claude Code 的用户配置（钩子、设置、技能）、
    开机自启的服务定义（macOS 的 LaunchAgents、Linux 的 systemd 用户单元，两个平台都列：只是路径，不分平台）、
    bridge 的配置、主会话工作区的 .claude/、ticketd 专用的 CODEX_HOME。
    主会话工作区整个不列：项目一般就放在工作区下面（比如 ~/Projects/<项目>），要能授权。只保护它的 .claude/
    （判断时它的上级也算，所以工作区本身和工作区的上级同样不能授权）和 WORKSPACE_CONTROL_FILES 那几个文件
    （见 workspace_control_files()）。
    core._norm_grant 拒绝授权它们（相等、祖先或后代），build_settings 把它们写进 denyWrite（挡住旧版本已经授权过的单）。
    家目录本身或它的上级不列：列了就什么都不能授权了。真实路径和字面路径不同时两个都写。"""
    from . import bridge
    user = Path.home()
    cands = [config.home(), config.REPO, user / ".claude", user / "Library" / "LaunchAgents",
             user / ".config" / "systemd", bridge.lc_home()]
    cands += [Path(ws) / ".claude" for ws in _workspace_roots()]
    if config.codex_home():
        cands.append(Path(config.codex_home()).expanduser())
    user_parts = user.resolve().parts
    out: List[str] = []
    for c in cands:
        if not c.is_absolute():
            continue
        for p in (str(c.absolute()), str(c.resolve())):
            if Path(p).parts == user_parts[:len(Path(p).parts)]:  # 家目录本身或它的上级
                continue
            if p not in out:
                out.append(p)
    return out


def workspace_control_files() -> List[str]:
    """主会话工作区里的 CLAUDE.md 这类控制文件（平台路线图 P0-5）。授权目录不可能是文件，所以只进 denyWrite，
    挡住旧版本授权过工作区或它上级的单。"""
    out: List[str] = []
    for ws in _workspace_roots():
        for name in WORKSPACE_CONTROL_FILES:
            p = str(Path(ws) / name)
            if p not in out:
                out.append(p)
    return out


def _under(path: str, root: str) -> bool:
    parts, rparts = Path(path).parts, Path(root).parts
    return parts[:len(rparts)] == rparts


def ensure_secret_dirs() -> None:
    """先把控制台目录建好（700、空目录，不算入网）：Linux 的 bubblewrap 只能遮住已经存在的路径，
    这一轮中途才入网时，令牌也落在已被遮住的目录里。下发技能的目录同理（空目录 = 没装技能）。
    建不了就算了，macOS 的规则不依赖目录存在。"""
    for name, mode in (("console", 0o700), ("diag", 0o700), ("skills", 0o755)):
        try:
            (config.home() / name).mkdir(parents=True, exist_ok=True, mode=mode)
        except OSError:
            pass


def build_settings(workdir: str, grant_paths: List[str], net: Optional[dict] = None) -> dict:
    paths = writable_paths(workdir, grant_paths)
    allow = list(BASE_ALLOW)
    for p in paths:
        # 规则格式是 Tool(//绝对路径/**)：p 自带开头的 "/"
        for r in rule_paths(p):
            allow += ["Edit(/%s/**)" % r, "Write(/%s/**)" % r, "NotebookEdit(/%s/**)" % r]
    secrets = secret_dirs()
    # 内置文件工具（Read / Grep / Glob / Edit 等）按 permissions 拦，Bash 及其子进程按 sandbox 拦，两边都要写。
    # 写也禁：授权目录很宽（比如整个家目录）时，worker 也不能改 console.json 把令牌引到别的地址
    deny = list(DENY)
    for s in secrets:
        for r in rule_paths(s):
            deny += ["%s(/%s/**)" % (tool, r) for tool in ("Read", "Edit", "Write", "NotebookEdit")]
    secret_f = secret_files()
    for f in secret_f:
        for r in rule_paths(f):
            deny += ["%s(/%s)" % (tool, r) for tool in ("Read", "Edit", "Write", "NotebookEdit")]
    readonly = readonly_dirs()
    for s in readonly:
        for r in rule_paths(s):
            deny += ["%s(/%s/**)" % (tool, r) for tool in ("Edit", "Write", "NotebookEdit")]
    if host.is_windows():
        return _windows_settings(allow, deny)
    sandbox_write = paths + [host.lark_cli_data_dir(), host.shared_tmp()]
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir:
        sandbox_write.append(str(Path(tmpdir).resolve()))
    lark_cfg = os.environ.get("LARKSUITE_CLI_CONFIG_DIR")
    if lark_cfg:
        sandbox_write.append(str(Path(lark_cfg).resolve()))
    # 禁写目录：装着工单目录或必须能写的附带路径（如 ~/.lark-channel 下的 lark-cli 配置）的不写进来，只靠不能授权挡住；
    # 旧版本授权过的目录不算，照样禁写。Linux 上只写存在的（bubblewrap 绑定不存在的路径会让命令起不来）
    needed = [paths[0]] + sandbox_write[len(paths):]
    protected = [d for d in protected_dirs() if not any(_under(w, d) for w in needed)]
    if host.is_linux():
        protected = [d for d in protected if os.path.isdir(d)]
    for s in protected:
        deny += ["%s(/%s/**)" % (tool, s) for tool in ("Edit", "Write", "NotebookEdit")]
    control = workspace_control_files()
    if host.is_linux():
        control = [f for f in control if os.path.exists(f)]
    for f in control:
        deny += ["%s(/%s)" % (tool, f) for tool in ("Edit", "Write", "NotebookEdit")]
    protected = protected + control
    sandbox_write = _existing_on_linux(sandbox_write, len(paths))
    network = {"allowedDomains": ["*"]}
    if host.is_darwin():
        network["allowMachLookup"] = list(MACH_LOOKUP)
    # 用户逐单授权的本机网络 / unix socket（issue #20）。字段名和语义按 Claude Code 2.1.316 内置的沙箱规则核对过：
    # allowLocalBinding 一次放开本机 bind/listen 和连 localhost 的所有端口（不能按端口细分）；
    # allowUnixSockets 按路径（含子路径）放开 unix socket 的连接和 bind
    if net and net.get("local"):
        network["allowLocalBinding"] = True
    if net and net.get("sockets"):
        network["allowUnixSockets"] = list(net["sockets"])
    return {
        "permissions": {"allow": allow, "deny": deny},
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            # Linux / WSL2 上沙箱靠 bubblewrap + socat：没装时宁可让 worker 起不来，也不裸跑
            "failIfUnavailable": True,
            "filesystem": {"allowWrite": sandbox_write, "denyRead": list(secrets) + secret_f,
                           "denyWrite": list(secrets) + secret_f + readonly + protected},
            "network": network,
        },
    }


def _windows_settings(allow: List[str], deny: List[str]) -> dict:
    """Windows 上给 Claude worker 的设置（spec §3.2）。Claude Code 自带的沙箱不支持原生 Windows：开着它、
    再加 failIfUnavailable 会让 Claude Code 直接起不来，不加则命令照样在沙箱外跑。所以这里关掉它，
    Bash 命令的系统级边界改由 worker 环境里的 CLAUDE_CODE_SHELL_PREFIX 套上 sandbox-runtime（见 write_srt_settings、
    bin/ticketd-wsandbox）。PowerShell 工具不经过 shell 前缀，一律禁用（worker 环境里也关掉了它）。"""
    deny = list(deny) + ["PowerShell"]
    return {
        "permissions": {"allow": allow, "deny": deny},
        "sandbox": {"enabled": False},
    }


def srt_settings(workdir: str, grant_paths: List[str], net: Optional[dict] = None) -> dict:
    """Windows：sandbox-runtime（srt）的设置，和 macOS / Linux 上 Claude 沙箱的 allowWrite / denyRead / denyWrite 对齐。
    临时目录不用写：srt 让命令以专用的 srt-sandbox 账户运行，它自己的 %TEMP% 本来就能写。
    本机网络（allowLocalBinding）在 Windows 上是 srt 装机时的全机开关（--allow-loopback），不能按单放开，这里照写只是
    表明意图；unix socket 在 Windows 上没有对应物。"""
    paths = writable_paths(workdir, grant_paths)
    allow_write = list(paths)
    lark_cfg = os.environ.get("LARKSUITE_CLI_CONFIG_DIR")
    if lark_cfg:
        allow_write.append(str(Path(lark_cfg).resolve()))
    secrets = secret_dirs()
    network = {"allowedDomains": ["*"]}
    if net and net.get("local"):
        network["allowLocalBinding"] = True
    return {
        "network": network,
        "filesystem": {"allowWrite": allow_write, "denyRead": list(secrets),
                       "denyWrite": list(secrets) + readonly_dirs()},
    }


def srt_settings_path(ticket_id: str) -> Path:
    return config.settings_dir() / ("%s.srt.json" % ticket_id)


def write_srt_settings(ticket_id: str, workdir: str, grant_paths: List[str], net: Optional[dict] = None) -> Path:
    ensure_secret_dirs()
    p = srt_settings_path(ticket_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(srt_settings(workdir, grant_paths, net), ensure_ascii=False, indent=1),
                 encoding="utf-8")
    return p


def codex_writable_roots(workdir: str, grant_paths: List[str]) -> List[str]:
    """Codex workspace-write 的可写根：和 Claude 沙箱的 allowWrite 对齐（/tmp、$TMPDIR 是 Codex 默认可写的）。"""
    paths = writable_paths(workdir, grant_paths)
    roots = paths + [d for d in [host.lark_cli_data_dir()] if d]
    lark_cfg = os.environ.get("LARKSUITE_CLI_CONFIG_DIR")
    if lark_cfg:
        roots.append(str(Path(lark_cfg).resolve()))
    roots = _existing_on_linux(roots, len(paths))
    if config.codex_git_writable():
        # Codex 把每个可写根下的 .git 设为只读（V1 实测：授权仓库里 git commit 失败）。
        # 把 .git 本身也列为可写根即可放开，和 Claude worker 能在授权仓库里提交保持一致。
        # （macOS 实测；Linux 上 Codex 用 bubblewrap，这一条未实测，多列一个可写根不会放宽到 .git 以外。）
        roots += [str(Path(g).resolve() / ".git") for g in grant_paths if (Path(g) / ".git").is_dir()]
    return roots


# 和 DENY 同一份护栏，写成 Codex execpolicy 规则（只是防误发，不是安全边界）
CODEX_RULES = '''# 由 ticketd 生成，勿手改：ticketd worker 只能通过 ticket report 对外沟通
prefix_rule(
    pattern = ["lark-cli", "im", ["+messages-send", "+messages-reply"]],
    decision = "forbidden",
    justification = "ticketd worker 只能通过 ticket report 对外沟通",
)
prefix_rule(
    pattern = ["lark-cli", "im", ["messages", "threads"], ["forward", "merge_forward", "urgent_app", "urgent_sms", "urgent_phone", "delete"]],
    decision = "forbidden",
    justification = "ticketd worker 只能通过 ticket report 对外沟通",
)
prefix_rule(
    pattern = ["lark-cli", "api", ["POST", "PUT", "PATCH", "DELETE"]],
    decision = "forbidden",
    justification = "ticketd worker 不能用 lark-cli api 做写操作",
)
'''


def write_codex_rules() -> None:
    """只写进 ticketd 专用的 CODEX_HOME（TICKETD_CODEX_HOME）；没配就不写，免得改到用户自己的 ~/.codex。"""
    home = config.codex_home()
    if not home:
        return
    d = Path(home) / "rules"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "ticketd.rules"
    if not p.exists() or p.read_text(encoding="utf-8") != CODEX_RULES:
        p.write_text(CODEX_RULES, encoding="utf-8")


def write_settings(ticket_id: str, workdir: str, grant_paths: List[str], net: Optional[dict] = None) -> Path:
    ensure_secret_dirs()
    d = config.settings_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / ("%s.json" % ticket_id)
    p.write_text(json.dumps(build_settings(workdir, grant_paths, net), ensure_ascii=False, indent=1),
                 encoding="utf-8")
    if host.is_windows():
        write_srt_settings(ticket_id, workdir, grant_paths, net)
    return p
