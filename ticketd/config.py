from __future__ import annotations

import os
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def home() -> Path:
    return Path(os.environ.get("TICKETD_HOME", str(Path.home() / ".ticketd"))).expanduser()


def config_file() -> Path:
    """个人配置：$TICKETD_HOME/config.env，一行一个 KEY=VALUE。环境变量优先于这个文件。"""
    return home() / "config.env"


_file_cache: dict = {}


def _file_values() -> dict:
    p = config_file()
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}
    hit = _file_cache.get(str(p))
    if hit and hit[0] == mtime:
        return hit[1]
    values = {}
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        values[k.strip()] = v
    _file_cache[str(p)] = (mtime, values)
    return values


def file_value(name: str):
    """config.env 里的值（不看环境变量）；没有返回 None。守护进程由 launchd / systemd 启动，只看得到这个。"""
    return _file_values().get(name)


def _env(name: str, default: str) -> str:
    if name in os.environ:
        return os.environ[name]
    return _file_values().get(name, default)


def db_dir() -> Path:
    return home() / "db"


def db_path() -> Path:
    return db_dir() / "ticketd.db"


def runs_dir() -> Path:
    """沙箱外执行的脚本快照（worker 写不到这里）。"""
    return home() / "runs"


def heartbeat_path() -> Path:
    return home() / "heartbeat"


def settings_dir() -> Path:
    return home() / "settings"


def logs_dir() -> Path:
    return home() / "logs"


def workroot() -> Path:
    return Path(_env("TICKETD_WORKROOT", str(Path.home() / "larkyard-tickets"))).expanduser()


def projects_dir() -> Path:
    """项目档案的根（每个项目一个子目录，里面是 档案.md）。"""
    return Path(_env("TICKETD_PROJECTS", str(workroot() / "项目"))).expanduser()


def claude_bin() -> str:
    return _env("TICKETD_CLAUDE", "claude")


def executor() -> str:
    """新单默认用哪个执行器（ticket new 不带 --executor 时）。"""
    return _env("TICKETD_EXECUTOR", "claude")


def codex_bin() -> str:
    return _env("TICKETD_CODEX", "codex")


def codex_model() -> str:
    """Codex worker 的模型；空为 CODEX_HOME/config.toml 里的默认。和 TICKETD_MODEL 分开：两家模型名不通用。"""
    return _env("TICKETD_CODEX_MODEL", "")


def codex_home() -> str:
    """ticketd 专用的 CODEX_HOME；空则沿用用户的 ~/.codex（此时不写 execpolicy 规则）。"""
    return _env("TICKETD_CODEX_HOME", "")


def codex_git_writable() -> bool:
    """1（默认）= 让 Codex worker 能在授权仓库里 git commit（把 <授权目录>/.git 也列为可写根），和 Claude worker 一致；
    0 = 保留 Codex 自带的 .git 只读保护。"""
    return _env("TICKETD_CODEX_GIT_WRITABLE", "1") != "0"


def win_sandbox() -> str:
    """Windows 上 Claude worker 的 Bash 命令用什么沙箱（spec §3.2）。Claude Code 自带的沙箱不支持原生 Windows。
    srt（默认）= 每条 Bash 命令经 Anthropic 的 sandbox-runtime（srt，Windows 版为 alpha，要管理员装一次）运行；
    off = 不套沙箱，只靠 Claude Code 的权限规则（只管它自己的读写工具，管不住 Bash 命令），要用户明确选。
    其他平台不看这一项。"""
    v = _env("TICKETD_WIN_SANDBOX", "srt").strip().lower()
    return v if v in ("srt", "off") else "srt"


def srt_bin() -> str:
    """sandbox-runtime 的命令行（npm 全局装的 srt，或它的完整路径）。"""
    return _env("TICKETD_SRT", "srt")


def codex_win_sandbox() -> str:
    """Windows 上 Codex worker 的沙箱实现（Codex 的 [windows] sandbox）：unelevated（默认，不要管理员，
    当前用户的受限令牌 + ACL，不能禁读）/ elevated（要管理员先跑一次 codex sandbox setup）/ mxc（Windows 11 24H2+）。"""
    v = _env("TICKETD_CODEX_WIN_SANDBOX", "unelevated").strip().lower()
    return v if v in ("unelevated", "elevated", "mxc") else "unelevated"


def lark_bin() -> str:
    return _env("TICKETD_LARK", "lark-cli")


def video_folder() -> str:
    """视频产物上传到的云空间文件夹 token（用户身份）；空 = 用户云空间根目录。"""
    return _env("TICKETD_VIDEO_FOLDER", "")


def group_doc_perm() -> str:
    """群聊里的工单：导入的云文档、传到云空间的视频默认给本群加什么权限（T0081）。
    edit = 群成员可编辑（默认），view = 只读，off = 不共享（只有你自己能打开）。认不出的值按 edit。"""
    v = _env("TICKETD_GROUP_DOC_PERM", "edit").strip().lower()
    return v if v in ("edit", "view", "off") else "edit"


def model() -> str:
    return _env("TICKETD_MODEL", "")


def max_workers() -> int:
    return int(_env("TICKETD_MAX_WORKERS", "3"))


def _positive_int(name: str, default: int) -> int:
    try:
        return max(1, int(_env(name, str(default))))
    except ValueError:
        return default


def media_workers() -> int:
    """媒体通道里最多同时准备几行（图片/视频上传、稿子导入、视频消息）。不同工单之间并行，同一工单仍按顺序。"""
    return _positive_int("TICKETD_MEDIA_WORKERS", 2)


def media_video_workers() -> int:
    """其中最多几个在上传视频（云空间上传或视频消息）：大文件占带宽、内存，也容易撞飞书限流。不超过 media_workers。"""
    return min(_positive_int("TICKETD_MEDIA_VIDEO_WORKERS", 1), media_workers())


def turn_timeout() -> float:
    return float(_env("TICKETD_TURN_TIMEOUT", "7200"))


def owner() -> str:
    """主用户的 open_id（ou_ 开头）：只为这个人发起的消息派单。没配置时拒绝所有带 --sender 的派单。"""
    return _env("TICKETD_OWNER", "").strip()


def retry_delays() -> list:
    return [float(x) for x in _env("TICKETD_RETRY_DELAYS", "10,40,160").split(",")]


def compact_tokens() -> int:
    """上一轮的上下文峰值到这么多 token，下一轮开始前先压缩会话（Claude Code 的 /compact）；0 = 不压缩。
    实测（2026-11-09）：T0005 的真实会话 91 万 → 2.4 万 token，关键决定、授权、预算、进度都保住了。"""
    try:
        return max(0, int(_env("TICKETD_COMPACT_TOKENS", "150000")))
    except ValueError:
        return 150000


def compact_model() -> str:
    """压缩会话用的模型（空 = 会话本来的模型）。实测 sonnet 压缩 Opus 会话质量没问题、便宜得多，之后续做照常用原模型。"""
    return _env("TICKETD_COMPACT_MODEL", "sonnet").strip()


def run_timeout() -> float:
    """一次沙箱外执行最长多久（秒），超时先 SIGTERM，10 秒后 SIGKILL。"""
    return max(1.0, float(_env("TICKETD_RUN_TIMEOUT", "1800")))


def outage_retry_every() -> float:
    """故障等待期间多久自动续跑一次（秒）：短重试用完的网络/接口故障，以及余额不足、认证失败。"""
    return max(1.0, float(_env("TICKETD_OUTAGE_RETRY_EVERY", "900")))


def outage_retry_hours() -> float:
    """故障等待最长多久（小时），超过就记失败；0 = 不进入故障等待，短重试用完直接失败。"""
    return max(0.0, float(_env("TICKETD_OUTAGE_RETRY_HOURS", "24")))


def card_heartbeat() -> float:
    """运行中的状态卡没有阶段变化时，多久刷新一次（秒）。"""
    return float(_env("TICKETD_CARD_HEARTBEAT", "150"))


def round_card_delay() -> float:
    """追问等后续轮次跑了多久还没出结果，才给这一轮另发一张状态卡（秒）。短的轮次只推结果。"""
    return float(_env("TICKETD_ROUND_CARD_DELAY", "120"))


def done_ping() -> bool:
    """结果覆盖到状态卡上（编辑不推送提醒）后，做完（ready）/ 做不成（failed）也另推一行提醒（T0137）。
    off / 0 / false / no 关掉，回到只有需要用户回答时才另推。"""
    return _env("TICKETD_DONE_PING", "on").strip().lower() not in ("off", "0", "false", "no")


def done_ping_after() -> float:
    """做完提醒的门槛（秒）：从用户最近一条消息算起不到这么久结果就送到了，不推（用户多半还在看）。
    写错时按默认值：它在发件箱记账的路上，抛异常会让结果一直发不完。"""
    try:
        return max(0.0, float(_env("TICKETD_DONE_PING_AFTER", "120")))
    except ValueError:
        return 120.0


def stall_seconds() -> float:
    """运行中多久没有任何工具调用就判定为疑似卡住、主动推一条消息。"""
    return float(_env("TICKETD_STALL_SECONDS", "600"))


def stall_interrupt() -> float:
    """卡住处置第二级（秒，从最后一个动作算起；0 = 不做）：这次工具调用起的进程期间没在消耗 CPU，就结束它们，
    worker 收到工具报错后接着做（issue #16）。"""
    return max(0.0, float(_env("TICKETD_STALL_INTERRUPT", "1800")))


def stall_abort() -> float:
    """卡住处置第三级（秒；0 = 不做）：仍然没有进展就中止这一轮、报 blocked（会话保留，回复「继续」接着做）。"""
    return max(0.0, float(_env("TICKETD_STALL_ABORT", "3600")))


def workspace() -> str:
    """bridge 的工作目录（放主会话约定 CLAUDE.md 的地方）。没配时 ticket doctor 尝试从 bridge 的配置里读默认工作目录。"""
    return _env("TICKETD_WORKSPACE", "").strip()


def digest() -> str:
    """每周运行概况私信给主用户的时刻，如 "mon 10:00"；空 = 不发。"""
    return _env("TICKETD_DIGEST", "mon 10:00").strip()


def cost_hint_usd() -> float:
    """会话累计成本到这个数（美元）就在结果卡和周报里提示「会话已很长，换新会话或开新单更便宜」；0 = 不提示。"""
    return max(0.0, float(_env("TICKETD_COST_HINT_USD", "30")))


def linger_grace() -> float:
    """worker 已交终态汇报、本轮也已结束，但进程还挂着（在等后台任务）时，再等多久就结束它。"""
    return float(_env("TICKETD_LINGER_GRACE", "60"))


def prompt_file() -> Path:
    return REPO / "prompts" / "worker.md"


def worker_path() -> list:
    """追加到 worker（和沙箱外执行的脚本）PATH 里的目录，冒号分隔。服务由 launchd / systemd 托管，
    PATH 比登录 shell 短，装在 /opt/homebrew/bin、Docker.app 里的工具 worker 找不到（issue #19）。"""
    return [p for p in _env("TICKETD_WORKER_PATH", "").split(os.pathsep) if p.strip()]


def worker_env_names() -> list:
    """白名单：这些变量从 config.env（或服务环境）里取值传给 worker 和沙箱外执行的脚本，逗号分隔。"""
    return [n.strip() for n in _env("TICKETD_WORKER_ENV", "").split(",") if n.strip()]


def worker_env_value(name: str):
    """白名单变量的值：服务环境优先，其次 config.env；都没有返回 None。"""
    if name in os.environ:
        return os.environ[name]
    return _file_values().get(name)


def update_url() -> str:
    """自动更新的更新源（file:// 或 https://，静态文件布局见 docs/spec.md §11）。空 = 关闭；仓库里没有默认地址。"""
    return _env("TICKETD_UPDATE_URL", "").strip()


def update_channel() -> str:
    """本机跟哪个通道：canary / early / stable。"""
    ch = _env("TICKETD_UPDATE_CHANNEL", "stable").strip()
    return ch if ch in ("canary", "early", "stable") else "stable"


def update_every() -> int:
    """多久检查一次新版本（秒，下限 600）；每次另加 0 到 1/6 间隔的随机抖动。"""
    try:
        return max(600, int(_env("TICKETD_UPDATE_EVERY", "3600")))
    except ValueError:
        return 3600


def bridge_idle_minutes() -> int:
    """新版本带的 bridge 待生效时，bridge 连续这么多分钟没人用（没收到消息、没有在跑的主会话）就由守护进程自动换上
    （T0112）；0 = 关掉，只在每天 04:07 的重启窗口换。"""
    try:
        return max(0, int(_env("TICKETD_BRIDGE_IDLE_MINUTES", "15")))
    except ValueError:
        return 15


def retention_days() -> int:
    """过程记录保留多少天（平台路线图 P1-4，ticketd/prune.py）：守护进程每天清一次更早的、上一轮及以前的
    已发出消息、进度汇报和事件。终态汇报和你说过的话（inputs）不删。0 = 不清理；小于 30 按 30（大于卡片能编辑的
    14 天和各处 7 天的窗口）；写错或没设按 90。"""
    try:
        n = int(_env("TICKETD_RETENTION_DAYS", "90").strip())
    except ValueError:
        return 90
    if n == 0:
        return 0
    if n < 0:
        return 90
    return max(30, n)


def update_probation() -> int:
    """新版本的试用期（秒）：这之内没通过自检就由启动器切回上一个版本。"""
    try:
        return max(180, int(_env("TICKETD_UPDATE_PROBATION", "600")))
    except ValueError:
        return 600


def update_stale_days() -> float:
    """本机通道当前清单的签名时间早于这么多天，ticket doctor 标黄（可能被冻结在旧清单上）。"""
    try:
        return max(1.0, float(_env("TICKETD_UPDATE_STALE_DAYS", "30")))
    except ValueError:
        return 30.0


def bin_dir() -> Path:
    return REPO / "bin"
