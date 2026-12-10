"""原生 Windows：bridge 的计划任务别被系统停掉（T0119，spec §3.2「调整（T0119）」）。

Windows 上的 bridge 是 npm 装的 lark-channel-bridge，它用 `schtasks /Create /SC ONLOGON` 命令行注册计划任务
（`LarkChannelBridge.Bot.<profile>`，每次 `lark-channel-bridge start` 都 /F 重建一遍）。命令行建的任务带着 Windows 的默认设置：
- 运行超过 72 小时就停止（ExecutionTimeLimit=PT72H）：bridge 一直开着，第 3 天被系统停掉；
- 用电池时不启动、改用电池时停止：笔记本一拔电源就停。
停掉之后要等下次登录才会再启动，这期间飞书里发消息没有任何回应——同事看到的「智能体不响应」。
ticketd 自己的计划任务用 XML 注册，没有这个问题（wininstall.task_xml）。

修法（不改 npm 包）：用 PowerShell 读这个任务，三项里有一项不对就改成不限时长、用电池也跑（只改设置，触发器和动作不动）；
改的时候任务处于「就绪」（注册着、启用着、没在运行——多半就是刚被停掉），顺手启动一次。被停用（Disabled）的不启动。
- 守护进程：启动时查一次，之后每 30 分钟一次（Lane），在后台线程里做，不拖住主循环。
- 安装向导：`lark-channel-bridge start` 重建任务之后立刻改一次（winsetup.step_bridge）。
不是 Windows、任务没注册：什么都不做。
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import threading
import time
from typing import Callable, Optional

from . import host

TASK_PREFIX = "LarkChannelBridge.Bot."
CHECK_EVERY = 1800.0   # 秒：bridge 被停掉后最多这么久就会被拉起来
TIMEOUT = 60           # PowerShell 冷启动在慢机器上要几秒；卡住时不能一直占着后台线程
# ok：设置本来就对、bridge 在跑；started：设置对、bridge 没在跑（被停掉或自己退出了），已启动；
# fixed：改了设置、bridge 在跑（这一轮运行仍按旧设置计时，被停掉后下一次检查会 started）；fixed-started：改了并启动；
# fixed-restarted：改了并重启（只在 restart=True 时：安装向导刚启动 bridge，正在跑的那一轮还带着 72 小时的限制）；
# missing：任务没注册
RESULTS = ("ok", "started", "fixed", "fixed-started", "fixed-restarted", "missing")
CREATE_NO_WINDOW = 0x08000000


class HealError(Exception):
    pass


def task_name(profile: str) -> str:
    """和 bridge 的 windowsTaskName / serviceProfileId（bridge/src/daemon/paths.ts）同一个算法。"""
    p = profile.strip()
    if re.fullmatch(r"[A-Za-z0-9._-]+", p):
        return TASK_PREFIX + p
    base = re.sub(r"^[-.]+|[-.]+$", "", re.sub(r"[^A-Za-z0-9._-]+", "-", p))[:24] or "profile"
    return TASK_PREFIX + "%s-%s" % (base, hashlib.sha1(p.encode("utf-8")).hexdigest()[:8])


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def script(name: str, restart: bool = False) -> str:
    """只用 ASCII（Windows PowerShell 5.1 按本地代码页读命令行）。输出最后一行是 RESULTS 之一。
    「就绪」（启用着、没在运行）就启动：`lark-channel-bridge stop` 会把任务停用（Disabled），用户自己停的不会被拉起来。"""
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "$t = Get-ScheduledTask -TaskPath '\\' -TaskName %s -ErrorAction SilentlyContinue\n"
        "if (-not $t) { 'missing'; return }\n"
        "$s = $t.Settings\n"
        "$fix = -not ($s.ExecutionTimeLimit -eq 'PT0S' -and -not $s.DisallowStartIfOnBatteries -and "
        "-not $s.StopIfGoingOnBatteries)\n"
        "if ($fix) {\n"
        "  $s.ExecutionTimeLimit = 'PT0S'\n"
        "  $s.DisallowStartIfOnBatteries = $false\n"
        "  $s.StopIfGoingOnBatteries = $false\n"
        "  Set-ScheduledTask -InputObject $t | Out-Null\n"
        "}\n"
        "$p = if ($fix) { 'fixed' } else { '' }\n"
        "if ($t.State -eq 'Ready') { Start-ScheduledTask -InputObject $t; ($p + '-started').TrimStart('-'); return }\n"
        "if ($fix -and %s -and $t.State -eq 'Running') {\n"
        "  Stop-ScheduledTask -InputObject $t\n"
        "  for ($i = 0; $i -lt 30 -and (Get-ScheduledTask -TaskPath '\\' -TaskName %s).State -eq 'Running'; $i++) "
        "{ Start-Sleep -Milliseconds 500 }\n"
        "  Start-ScheduledTask -InputObject $t; 'fixed-restarted'; return\n"
        "}\n"
        "if ($fix) { 'fixed' } else { 'ok' }\n"
    ) % (_ps_quote(name), "$true" if restart else "$false", _ps_quote(name))


def _default_run(argv: list) -> subprocess.CompletedProcess:
    # CREATE_NO_WINDOW：守护进程在 pythonw 下没有控制台，不带这个标志 PowerShell 会弹出一个窗口
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
                          timeout=TIMEOUT, creationflags=CREATE_NO_WINDOW if host.is_windows() else 0)


def heal(profile: str, run: Optional[Callable] = None, restart: bool = False) -> str:
    """查并修 bridge 的计划任务。返回 RESULTS 之一；不是 Windows 返回空串；PowerShell 出错抛 HealError。
    restart：改了设置而 bridge 正在跑时重启它（安装向导用；守护进程不用，免得打断正在进行的回复）。"""
    if not host.is_windows():
        return ""
    argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script(task_name(profile), restart)]
    try:
        p = (run or _default_run)(argv)
    except (OSError, subprocess.SubprocessError) as e:
        raise HealError("PowerShell 没跑完：%r" % (e,))
    lines = (p.stdout or "").split()
    if p.returncode != 0 or not lines or lines[-1] not in RESULTS:
        raise HealError("退出码 %s：%s" % (p.returncode, ((p.stderr or "") + (p.stdout or "")).strip()[-300:]))
    return lines[-1]


class Lane:
    """守护进程里的定时检查：只在 Windows 上做，启动时一次、之后每 CHECK_EVERY 秒一次，在后台线程里跑。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic, heal: Callable[[str], str] = None,
                 spawn: Callable = None, profile: Callable[[], str] = None, log: Callable[[str], None] = None):
        self.clock = clock
        self.log = log or (lambda msg: print(msg, flush=True))  # 守护进程的标准输出就是它的日志（winsvc 重定向）
        self.heal = heal or (lambda p: globals()["heal"](p))
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, name="ticketd-winbridge", daemon=True).start())
        self.profile = profile
        self.next_at = 0.0
        self.running = False
        self.last = ""

    def tick(self) -> None:
        if not host.is_windows() or self.running:
            return
        now = self.clock()
        if now < self.next_at:
            return
        self.next_at = now + CHECK_EVERY
        self.running = True
        self.spawn(self._work)

    def _work(self) -> None:
        try:
            from . import bridge
            name = self.profile() if self.profile else bridge.profile_name()
            r = self.heal(name)
            msg = {
                "fixed": "原来 72 小时后会被系统停掉、拔电会停，已改成不限时长、用电池也跑（正在跑的这一轮被停掉后会自动拉起）",
                "fixed-started": "原来 72 小时后会被系统停掉、拔电会停，已改成不限时长、用电池也跑；它当时没在运行，已重新启动",
                "started": "没在运行（被系统停掉或自己退出了），已重新启动",
                # 只记一次：任务名和 npm 的 bridge 对不上时，这个检查就一直白做
                "missing": "没找到；bridge 没用计划任务托管，或任务名和 bridge 的算法对不上" if self.last != "missing" else "",
            }.get(r)
            if msg:
                self.log("winbridge: bridge 的计划任务（%s）%s" % (task_name(name), msg))
            self.last = r
        except Exception as e:  # 只是兜底检查：出错记下，下一轮再试，不影响守护进程
            self.last = "error: %s" % (e,)
            self.log("winbridge: 检查 bridge 的计划任务出错：%s" % (e,))
        finally:
            self.running = False
