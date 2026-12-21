from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

from . import card as status_card, config, core, db, executors, host, metrics, procs, safefs, states, templates, usage, worker

RECOVERY_TEXT = ("服务重启打断了上一轮。先检查工单目录和已发出的消息，确认哪些外部动作已经完成，"
                 "再决定是否重做；不要重复发送或重复创建。")
RETRY_TEXT = "上一轮因网络或模型接口临时故障中断，请从中断处继续。"
BG_MISSED_TEXT = ("上一轮没交汇报就结束了，但你起的这些后台任务已经结束（完成通知可能夹在你干活的中途、被漏看了）。"
                  "它们不会再通知你，不要再等：用下面交回的结果接着把工单做完并汇报。\n\n")
BG_STATUS = {"completed": "已完成", "failed": "失败", "stopped": "被停止，没有完整结果", "killed": "被停止，没有完整结果"}
STDERR_TAIL = 64 * 1024
ROUND_MAX_REPORTS = 20  # 一轮最多收这么多份汇报（含 progress），防止 worker 刷屏
STALL_SAMPLE = 30.0     # 疑似卡住之后，每隔多少秒看一次这次工具调用起的进程有没有在消耗 CPU
STALL_CPU_SHARE = 0.03  # 两次采样之间这些进程至少用了 3% 的单核 CPU，就算还在干活（30 秒采样约 0.9 秒）
RUN_TAIL_CHARS = 3000   # 沙箱外执行的输出交回 worker 时保留的末尾长度（完整输出在工单目录的日志里）
RUN_INTERRUPTED_TEXT = ("## 沙箱外执行结果（R%d）\n服务重启打断了这次执行，结果未知：脚本可能执行了一部分。"
                        "先检查它要做的事（推送、部署、文件）实际到了哪一步，需要的话重新用 --run 申请。")


def overlaps(a: str, b: str) -> bool:
    if procs.host.is_windows():  # 盘符和路径不分大小写，分隔符两种都认
        a, b = a.replace("\\", "/").lower(), b.replace("\\", "/").lower()
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _pid_matches(pid: int, markers) -> bool:
    """markers 由执行器给出（Claude：session_id；Codex：工单目录或 thread_id），命令行里出现任何一个即可。"""
    out = procs.command_line(pid)
    return any(m and m in out for m in markers)


def _signal_group(proc_or_pid, sig: int, fallback: bool = True) -> None:
    """给 worker 的整个进程组发信号（worker 以 start_new_session 启动，组号即 pid）；失败时退回只发给该 pid。
    组长已退出时必须传 fallback=False：它的 pid 可能已被复用，只有 killpg 是安全的
    （组里还有成员时组号不会被复用；没有成员时 killpg 报 ProcessLookupError，忽略即可）。
    Windows 上按作业结束整棵进程树（procs.signal_group）。"""
    procs.signal_group(getattr(proc_or_pid, "pid", proc_or_pid), sig, fallback)


def _short_join(descs) -> str:
    descs = list(descs)
    text = "、".join(descs[:2])
    if len(descs) > 2:
        text += " 等 %d 个" % len(descs)
    return templates.short(text, 80)


def _spool_of(workdir: str) -> str:
    return str(Path(workdir) / ".reports")  # 与 worker.worker_env 设置的 TICKETD_SPOOL 完全一致


def _sweep_orphans(spool: str, sig: int) -> int:
    """真实 Bash 工具让每条命令自成进程组，`cmd &` 会被 PID 1 收养而逃过 killpg；
    但它们继承了 worker 环境，按 TICKETD_SPOOL 标记找出来补发信号。
    macOS 15 起 ps -E 看不到系统自带程序（sh、sleep…）的环境变量，所以再按目录补一道：
    已被收养（macOS：launchd；Linux：PID 1 或 ticketd 的祖先，如 systemd --user）、没有控制终端、当前目录在工单目录内的进程也算残留
    （有终端的是用户自己的 shell / claude --resume，父进程还在的有正常的父进程，都不碰）。
    进程怎么查见 procs.py。永不抛异常。
    Windows：worker 的子孙进程都在按汇报目录命名的作业里，直接结束这个作业（procs.kill_job）。"""
    if procs.host.is_windows():
        try:
            return procs.kill_job(spool)
        except Exception:
            return 0
    try:
        targets, orphans = procs.scan(spool)
        if orphans:
            try:
                targets |= procs.cwd_within(orphans, os.path.dirname(spool))
            except Exception:
                pass
        n = 0
        for pid in targets:
            try:
                os.kill(pid, sig)
                n += 1
            except (ProcessLookupError, PermissionError):
                pass
        return n
    except Exception:
        return 0


def _wait_exited(pid: int, timeout: float = 3.0) -> None:
    """等 pid 退出或变成僵尸：只有这之后它的脱组子进程才会被 launchd / init 收养，按目录清理才认得出。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if procs.is_gone(pid):
                return
        except Exception:
            return
        time.sleep(0.05)


def _read_from(path: Path, offset: int) -> str:
    try:
        fd = safefs.open_read(path)
    except OSError:
        return ""
    if fd is None:
        return ""
    try:
        size = os.fstat(fd).st_size
        return safefs.read_at(fd, max(offset, size - STDERR_TAIL), STDERR_TAIL).decode("utf-8", "replace")
    finally:
        os.close(fd)


class Running:
    def __init__(self, proc, ticket_id: str, workdir: str, input_ids: List[int], report_mark: int,
                 stream_offset: int, stderr_offset: int, executor: str = "claude", session_id: str = ""):
        self.proc = proc
        self.normalize = executors.get(executor).normalizer()
        self.executor = executor
        self.session_id = session_id
        self.ticket_id = ticket_id
        self.workdir = workdir
        self.input_ids = input_ids
        self.report_mark = report_mark
        self.stderr_offset = stderr_offset
        self.tail = worker.StreamTail(Path(workdir) / ".stream.jsonl", stream_offset)
        self.started = time.monotonic()
        self.term_at: Optional[float] = None
        # 发停止信号时记下的用户打断原因（held / stopped）。收尾时工单状态可能已经被「继续」改回 idle，
        # 只看收尾时的状态会把这次打断当成普通失败（外部复查：发信号 → 继续 → 收尾）
        self.user_halt: Optional[str] = None
        self.timed_out = False
        self.handoff = False  # 本轮是改归属的交接轮（报了 progress、留下新项目的输入、正常退出）
        self.last_text = ""
        self.result: Optional[dict] = None
        # 状态卡用：ticketd 观测到的最后动作（工具调用/结果），和 worker 是否已交终态汇报
        self.last_action_at: Optional[float] = None
        self.last_step: Optional[str] = None
        self.activity_dirty = False
        self.action_moved = False
        self.reported = False
        self.idle_since: Optional[float] = None  # 最近一个事件是 result（本轮已结束、进程还挂着）的起始时刻
        self.bg: Dict[str, str] = {}             # 还没结束的后台任务：task_id → 描述
        self.bg_done: Dict[str, dict] = {}       # 本轮里已结束的后台任务：task_id → 描述 / 状态 / 结果文件 / 摘要（T0140）
        self.bg_back: Dict[str, str] = {}        # 真放到后台的任务（不含前台命令和子代理自己的命令）：task_id → 描述
        self.bg_shown: Optional[str] = None      # 已写进 tickets.bg_wait 的内容
        self.api_alerted = False                 # 本轮的模型接口报错已推过提醒
        # 卡住分级处置（issue #16）
        self.tool_started: Optional[float] = None  # 最近一次工具调用（含子代理）的墙钟时间
        self.cpu_last: Optional[float] = None      # 上次采样时这次工具调用起的进程累计 CPU 秒数
        self.cpu_sampled = 0.0                     # 上次采样的 monotonic 时间
        self.flat_since: Optional[float] = None    # CPU 从什么时候起不再增长（monotonic）
        self.busy_logged = False
        self.interrupted = False
        self.stall_aborted = False
        self.cost_seen = 0.0                       # 已经记进库的会话累计成本（Claude 的 total_cost_usd 按会话累计）
        self.round_cost = 0.0
        self.ctx_max = 0                           # 这一轮的上下文峰值（token）
        self.started_wall = db.now()               # 这一轮（含压缩轮）真实的开始时刻，rounds 表用
        self.compact = False                       # 这是一轮会话压缩（不投递输入、不要求汇报）
        self.compacted = False                     # 看到了 compact_boundary
        self.init_seen = False                     # 看到了 system/init（会话真的起来了）
        self.session_switched = False              # 会话找不到、调度器已自动换了新会话（T0140）
        self.cap_pending: Dict[str, str] = {}      # 调用了技能脚本、还没看到结果的工具调用：tool_use_id → 技能名


def _halted(r: "Running", t) -> Optional[str]:
    """这一轮是不是被用户暂停 / 停止打断的：优先用发信号时记下的原因，没发过信号再看工单当前状态。
    工单已经换了会话（停止后马上 restart，T0140）也算停止：这个进程属于旧会话，它的汇报和退出都不能再改工单。"""
    if r.user_halt:
        return r.user_halt
    if _replaced(r, t) and not r.session_switched:
        return "stopped"
    return t["state"] if t["state"] in ("held", "stopped") else None


def _replaced(r: "Running", t) -> bool:
    """进程跑的会话已经不是工单现在的会话（用户换了会话）。Codex 首轮拿到 thread_id 时 r.session_id 会一起更新。"""
    return bool(r.session_id) and r.session_id != t["session_id"]


class AdoptedProc:
    """守护进程重启后重新认领的沙箱外执行：不是本进程的子进程，拿不到 wait 状态，退出码从包装脚本写的文件里读。"""

    def __init__(self, pid: int, exit_path: Path):
        self.pid = pid
        self.exit_path = exit_path
        self.returncode: Optional[int] = None

    def poll(self) -> Optional[int]:
        if self.returncode is not None:
            return self.returncode
        if not procs.is_gone(self.pid):
            return None
        try:
            self.returncode = int(self.exit_path.read_text().strip())
        except (OSError, ValueError):
            self.returncode = -1  # 结束了但没留下退出码：被杀掉了
        return self.returncode


# 包装：跑完把退出码写进文件，守护进程重启后重新认领时据此交代结果（$1 脚本快照，$2 退出码文件）
RUN_WRAPPER = 'bash "$1"; c=$?; echo "$c" > "$2"; exit "$c"'


class RunProc:
    """一次正在进行的沙箱外执行（用户批准后由守护进程运行 worker 申请时存下的脚本快照）。"""

    def __init__(self, proc, run_id: int, ticket_id: str, workdir: str, log_path: Path, script_path: Path):
        self.proc = proc
        self.run_id = run_id
        self.ticket_id = ticket_id
        self.workdir = workdir
        self.log_path = log_path
        self.script_path = script_path
        self.started = time.monotonic()
        self.term_at: Optional[float] = None
        self.why: Optional[str] = None


def _bash() -> str:
    if procs.host.is_windows():
        # Windows：Git Bash（不是 System32 里那个 WSL 入口）；找不到时启动会失败并如实交代
        return procs.host.git_bash() or "bash.exe"
    return "/bin/bash" if os.path.exists("/bin/bash") else "bash"


class Scheduler:
    def __init__(self, con):
        self.con = con
        self.running: Dict[str, Running] = {}
        self.runs: Dict[str, RunProc] = {}
        self.update_hold = False  # 自动更新正在安装（ticketd/update.py）：不启动新 worker 和沙箱外脚本，已有的照常盯

    # ---------- 日志 ----------
    def log(self, workdir: str, line: str) -> None:
        # 工单目录对 worker 可写：不跟随链接、不阻塞；写不进去就丢掉这行，日志永不抛异常
        try:
            Path(workdir).mkdir(parents=True, exist_ok=True)
            fd = safefs.open_append(Path(workdir) / "过程.log")
            try:
                os.write(fd, ("%s %s\n" % (time.strftime("%m-%d %H:%M:%S"), line)).encode("utf-8"))
            finally:
                os.close(fd)
        except OSError:
            pass

    # ---------- 生命周期 ----------
    def recover(self) -> None:
        for run in self.con.execute("SELECT * FROM runs WHERE status='running'").fetchall():
            # 沙箱外执行跑在自己的进程组里，守护进程重启（部署）不杀它：还在跑就接着盯，跑完了就按退出码文件交代结果。
            # 只有既不在跑、也没留下退出码的（被一起杀掉了，比如 Linux 上 systemd 停服务会杀整个 cgroup）才算结果未知
            exit_path = config.runs_dir() / ("R%d.exit" % run["id"])
            alive = bool(run["pid"]) and not procs.is_gone(run["pid"]) and _pid_matches(run["pid"], ["R%d.sh" % run["id"]])
            if alive or exit_path.exists():
                t = core.get(self.con, run["ticket_id"])
                procs.adopt(run["pid"] or 0, str(config.runs_dir() / ("R%d.sh" % run["id"])))
                rp = RunProc(AdoptedProc(run["pid"] or 0, exit_path), run["id"], run["ticket_id"], t["workdir"],
                             Path(t["workdir"]) / ("沙箱外执行-R%d.log" % run["id"]),
                             config.runs_dir() / ("R%d.sh" % run["id"]))
                rp.started = time.monotonic() - max(0.0, time.time() - (run["started_at"] or time.time()))
                self.runs[run["ticket_id"]] = rp
                self.log(t["workdir"], "服务重启，%s沙箱外执行 R%d" % ("接着盯还在跑的" if alive else "收回已经跑完的",
                                                              run["id"]))
                continue
            with db.tx(self.con):
                self.con.execute("UPDATE runs SET status='interrupted', finished_at=? WHERE id=?",
                                 (db.now(), run["id"]))
                core.add_input(self.con, run["ticket_id"], "run_result", RUN_INTERRUPTED_TEXT % run["id"])
        for t in self.con.execute("SELECT * FROM tickets WHERE state='running'").fetchall():
            if t["id"] in self.runs:
                continue  # 状态是沙箱外执行占着的，不是 worker 被打断
            if t["pid"] and _pid_matches(t["pid"], executors.get(worker.executor_of(t)).pid_markers(t)):
                _signal_group(t["pid"], procs.SIGKILL)
                _wait_exited(t["pid"])
            _sweep_orphans(_spool_of(t["workdir"]), procs.SIGKILL)
            core.ingest_spool(self.con, t["id"], str(Path(t["workdir"]) / ".reports"))
            # 这一轮已经交了终态汇报（结果卡已排进发件箱）：照正常结束收尾。原来一律补恢复输入，worker 会再跑一轮、
            # 再发一张结果卡（平台路线图 P0-7）。按 started_at 分轮，和状态卡、结果卡一致
            final = self.con.execute(
                "SELECT status FROM reports WHERE ticket_id=? AND status<>'progress' AND created_at>=?"
                " ORDER BY id DESC LIMIT 1", (t["id"], t["started_at"])).fetchone() if t["started_at"] else None
            if final:
                self._close_round(t["id"], final["status"])
                self.log(t["workdir"], "服务重启，这一轮已经交了汇报，不再续做")
                continue
            with db.tx(self.con):
                # 只认还是 running 的：杀进程、收汇报这几秒里用户可能停了或暂停了，不能改回 idle 再续做（P1-7）
                recovered = states.move(self.con, t["id"], "recover", pid=None, bg_wait=None)
                if recovered:
                    core.add_input(self.con, t["id"], "recovery", RECOVERY_TEXT)
            self.log(t["workdir"], "服务重启，已安排恢复" if recovered else "服务重启时用户已经停止或暂停了这张单，不再续做")
        self.con.execute("DELETE FROM locks")

    def shutdown(self, wait: float = 10.0) -> None:
        for rp in self.runs.values():
            # 不杀：它在自己的进程组里，守护进程停了也会跑完并写下退出码，重启后由 recover 重新认领
            # （部署要重启守护进程，原来每次都会把正在推送 / 部署的脚本打断在一半）
            if rp.proc.poll() is None:
                self.log(rp.workdir, "服务停止，沙箱外执行 R%d 留着继续跑，重启后接着盯" % rp.run_id)
        self.runs.clear()
        for r in self.running.values():
            if r.proc.poll() is None:
                _signal_group(r.proc, signal.SIGTERM)
        end = time.monotonic() + wait
        for r in self.running.values():
            try:
                r.proc.wait(timeout=max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                _signal_group(r.proc, procs.SIGKILL)
        self.running.clear()

    def tick(self) -> None:
        for tid in list(self.running):
            try:
                self._watch(tid)
            except Exception as e:  # 一张单出错不能耽误其他单和启动
                r = self.running.get(tid)
                if r is not None:
                    self.log(r.workdir, "监视出错：%r" % e)
        for tid in list(self.runs):
            try:
                self._watch_run(tid)
            except Exception as e:
                rp = self.runs.get(tid)
                if rp is not None:
                    self.log(rp.workdir, "监视沙箱外执行出错：%r" % e)
        if self.update_hold:
            return
        try:
            self._launch_runs()
        except Exception:
            pass  # 单个申请出错已在 _start_run 里交代；这里只保证不耽误派单
        self._launch()

    # ---------- 启动 ----------
    def _launch(self) -> None:
        rows = self.con.execute(
            "SELECT * FROM tickets t WHERE t.state IN (%s) AND t.retry_at<=? AND t.auto_halted=0"
            " AND EXISTS(SELECT 1 FROM inputs i WHERE i.ticket_id=t.id AND i.status='pending'"
            # 改归属的输入只在最近一份汇报是 progress（worker 改完归属报 progress 等下一轮）或还没有汇报时才起一轮；
            # 已做完、在等用户的单留给下一次追问一起送，不为它单独花一轮
            "   AND (i.kind NOT IN (%s) OR COALESCE((SELECT r.status FROM reports r WHERE r.ticket_id=t.id"
            "        ORDER BY r.id DESC LIMIT 1), 'progress')='progress'))"
            " ORDER BY t.created_at" % (",".join("'%s'" % k for k in states.RUNNABLE),
                                        ",".join("'%s'" % k for k in core.PROJECT_INPUT_KINDS)),
            (db.now(),)).fetchall()
        for t in rows:
            if len(self.running) >= config.max_workers():
                break
            if t["id"] not in self.running:
                try:
                    self.start(t)
                except Exception as e:
                    self.log(t["workdir"], "启动出错：%r" % e)

    def _needs_compact(self, t) -> bool:
        limit = config.compact_tokens()
        return bool(limit and t["session_started"] and worker.executor_of(t) == "claude"
                    and (t["ctx_tokens"] or 0) >= limit)

    def _start_compact(self, t) -> bool:
        """上一轮的上下文已经很大：先压缩会话，再投递这一轮的输入（下一个 tick 照常开轮）。
        长单每一轮的成本几乎全来自上下文规模（T0005 后半程每轮读 1700 万 token 缓存），压缩后从 2 万多 token 起步。
        不改 started_at（状态卡、结果卡按它分轮）；last_action_at 从现在算，免得一开始就被当成卡住。"""
        tid = t["id"]
        workdir = Path(t["workdir"])
        with db.tx(self.con):
            t = core.get(self.con, tid)  # 候选行读出后用户可能换了会话：会话号、任务卡一律用事务里的这一行
            if t["state"] not in ("queued", "idle", "failed") or not self._needs_compact(t):
                return False
            mark = self.con.execute("SELECT COALESCE(MAX(id),0) FROM reports WHERE ticket_id=?", (tid,)).fetchone()[0]
            states.move(self.con, tid, "start", last_action_at=db.now(), stall_alerted=0,
                        last_step="压缩会话（上一轮上下文约 %d 万 token）" % ((t["ctx_tokens"] or 0) // 10000))
        fds: List[int] = []
        try:
            fout = safefs.open_append(workdir / ".stream.jsonl")
            fds.append(fout)
            ferr = safefs.open_append(workdir / ".stderr.log")
            fds.append(ferr)
            so, eo = os.fstat(fout).st_size, os.fstat(ferr).st_size
            proc = procs.spawn(worker.build_compact_command(t), _spool_of(str(workdir)), cwd=str(workdir),
                               stdin=subprocess.DEVNULL, stdout=fout, stderr=ferr, env=worker.worker_env(t))
        except Exception as e:
            # 压缩起不来就不压了，照常续做（ctx_tokens 清零，不会每个 tick 都再试）
            core.touch(self.con, tid, ctx_tokens=0)
            states.move(self.con, tid, "finish")
            metrics.record(self.con, tid, "compact_failed", repr(e))
            self.log(str(workdir), "压缩会话没能启动，照常续做：%r" % e)
            return False
        finally:
            for fd in fds:
                os.close(fd)
        core.touch(self.con, tid, pid=proc.pid)
        r = Running(proc, tid, str(workdir), [], mark, so, eo, "claude", t["session_id"])
        r.compact = True
        r.cost_seen = float(t["session_cost"] or 0)
        self.running[tid] = r
        self.log(str(workdir), "上一轮上下文约 %d 万 token，先压缩会话再接着做" % ((t["ctx_tokens"] or 0) // 10000))
        return True

    def start(self, t) -> bool:
        tid = t["id"]
        if self._needs_compact(t):
            return self._start_compact(t)
        gp = core.grants(self.con, tid)
        workdir = Path(t["workdir"])
        with db.tx(self.con):
            # 读取候选行之后用户可能已停止/暂停，或「换会话」（restart）：会话号、任务卡、命令一律用事务里重读的这一行，
            # 否则新会话的输入会被 --resume 旧会话的进程领走，下一个 tick 又被当成换过会话杀掉，输入白白消耗
            t = core.get(self.con, tid)
            if t["state"] not in ("queued", "idle", "failed") or self._needs_compact(t):
                return False
            held = self.con.execute("SELECT path, ticket_id FROM locks WHERE ticket_id<>?", (tid,)).fetchall()
            if any(overlaps(g, h["path"]) for g in gp for h in held):
                return False
            for g in gp:
                self.con.execute("INSERT OR REPLACE INTO locks VALUES(?,?)", (g, tid))
            inputs = self.con.execute("SELECT * FROM inputs WHERE ticket_id=? AND status='pending' ORDER BY id",
                                      (tid,)).fetchall()
            ids = [i["id"] for i in inputs]
            # 输入此时只是「认领」：进程真的起来之后才标 delivered（见下面）。原来在这里就标掉，worker 没起来时
            # 追问已经算投递过，用户说「继续」时任务卡里没有它（外部评测 P1）；守护进程在两者之间崩溃同理
            mark = self.con.execute("SELECT COALESCE(MAX(id),0) FROM reports WHERE ticket_id=?", (tid,)).fetchone()[0]
            states.move(self.con, tid, "start")
        fds: List[int] = []
        try:
            # 工单目录对 worker 可写而守护进程不在沙箱里：这里的文件一律经 safefs 打开（不跟随链接、不阻塞）
            workdir.mkdir(parents=True, exist_ok=True)
            card = worker.compose_card(t, gp, inputs, include_assignment=not t["session_started"], con=self.con)
            n = len(list(workdir.glob(".input-*.md"))) + 1
            card_path = workdir / (".input-%03d-%d.md" % (n, time.time_ns()))
            safefs.create_excl(card_path, card.encode("utf-8"))
            ex = executors.get(worker.executor_of(t))
            cmd = ex.build_command(t, gp, executors.prompt_text(ex.name), net=core.net_grants(self.con, tid))
            env = worker.worker_env(t)
            fin = safefs.open_read(card_path)
            if fin is None:
                raise OSError("任务卡不存在：%s" % card_path)
            fds.append(fin)
            fout = safefs.open_append(workdir / ".stream.jsonl")
            fds.append(fout)
            ferr = safefs.open_append(workdir / ".stderr.log")
            fds.append(ferr)
            so, eo = os.fstat(fout).st_size, os.fstat(ferr).st_size
            proc = procs.spawn(cmd, _spool_of(str(workdir)), cwd=str(workdir), stdin=fin, stdout=fout, stderr=ferr,
                               env=env)
        except Exception as e:
            self._start_failed(tid, str(workdir), e)
            return False
        finally:
            for fd in fds:
                os.close(fd)
        # 不写 state：可能已被停止/暂停
        t0 = db.now()
        try:
            with db.tx(self.con):
                self.con.executemany("UPDATE inputs SET status='delivered' WHERE id=?", [(i,) for i in ids])
                core.expire_pending_runs(self.con, tid)
                core.touch(self.con, tid, pid=proc.pid, started_at=t0, last_action_at=t0, last_step=None,
                           stall_alerted=0, bg_wait=None)
        except Exception as e:
            # 进程起来了但没记下来（如库被锁）：不能让它没人盯着跑，工单也不能卡在 running。杀掉，按没起来处理
            _signal_group(proc, procs.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            self._start_failed(tid, str(workdir), e)
            return False
        self.running[tid] = Running(proc, tid, str(workdir), ids, mark, so, eo, ex.name, t["session_id"])
        self.running[tid].cost_seen = float(t["session_cost"] or 0) if t["session_started"] else 0.0
        self.log(str(workdir), "开始第 %d 轮（输入 %d 条）" % (n, len(inputs)))
        return True

    def _start_failed(self, tid: str, workdir: str, e: Exception) -> None:
        """worker 没起来：输入还是 pending（没标 delivered），原样留给下一次；停止自动调度，免得每个 tick 都再起一次、
        再报一次失败。用户追问「继续」、授权、换会话后接着调度，那时这一轮的输入和新消息一起投递。"""
        self.con.execute("DELETE FROM locks WHERE ticket_id=?", (tid,))
        core.touch(self.con, tid, started_at=db.now())  # 这一轮从这里算起：结果卡的用时、阶段不串到上一轮
        core.add_report(self.con, tid, "failed", "无法启动 worker：%s" % e,
                        ask="处理好之后引用这条消息回复「继续」，这一轮的输入会原样交给 worker")
        states.move(self.con, tid, "fail", pid=None, auto_halted=1)
        self.log(workdir, "无法启动 worker，停止自动调度：%r" % e)

    # ---------- 监视与收割 ----------
    def _on_event(self, r: Running, ev: dict) -> None:
        for line in worker.summarize_event(ev):
            self.log(r.workdir, line)
        step = worker.last_step(ev)
        if step:
            r.last_step = step
            r.activity_dirty = True
        for use_id, cap in usage.tool_calls(ev):  # 能力用量（c3）：只记技能名、成没成、归类码
            r.cap_pending[use_id] = cap
        if r.cap_pending:
            for use_id, ok, code in usage.tool_results(ev):
                cap = r.cap_pending.pop(use_id, None)
                if cap:
                    usage.record_call(self.con, r.ticket_id, cap, ok, code)
        r.ctx_max = max(r.ctx_max, worker.context_tokens(ev))
        if ev.get("type") == "system" and ev.get("subtype") == "compact_boundary":
            r.compacted = True
        bg = worker.bg_task_event(ev)
        if bg is not None:
            if bg[0] == "start":
                r.bg[bg[1]] = bg[2]
                r.bg_done.pop(bg[1], None)  # 结束过又被 SendMessage 续跑：旧结果作废
                if worker.bg_task_is_background(ev):
                    r.bg_back[bg[1]] = bg[2]
            else:
                desc = r.bg.pop(bg[1], None)
                if bg[1] in r.bg_back:
                    done = worker.bg_task_done(ev) or {}
                    done["desc"] = r.bg_back[bg[1]] or desc or "后台任务"
                    r.bg_done[bg[1]] = done
        elif worker.bg_task_moved_to_background(ev):  # 前台命令中途转到后台（task_updated）
            tid_ = ev.get("task_id")
            r.bg_back[tid_] = r.bg.get(tid_) or "后台任务"
        kind, sub = ev.get("type"), ev.get("subtype")
        if kind == "result":
            r.idle_since = time.monotonic()
        elif kind in ("assistant", "user") or (kind == "system" and sub == "init"):
            r.idle_since = None
        if worker.is_action(ev):
            r.last_action_at = db.now()
            r.activity_dirty = r.action_moved = True
            r.cpu_last = r.flat_since = None  # 有了新动作：卡住处置从头算
            r.busy_logged = r.interrupted = False
        if worker.last_step(ev):
            r.tool_started = time.time()
        if ev.get("type") == "system" and ev.get("subtype") == "init":
            r.init_seen = True
            # 只改「工单现在的会话仍是这个进程的会话」的那一行：用户已换会话时，旧进程的 init 不能把新会话标成已建立
            # （T0140：之后每一轮都 --resume 一个不存在的会话，0 秒失败）
            sid = ev.get("session_id")
            if isinstance(sid, str) and sid and sid != r.session_id:
                # Codex 不能预先指定会话 ID：首轮从 thread.started 拿到真实 ID 再回写
                if self.con.execute("UPDATE tickets SET session_started=1, session_id=?, updated_at=? WHERE id=?"
                                    " AND session_id=?", (sid, db.now(), r.ticket_id, r.session_id)).rowcount:
                    r.session_id = sid
            else:
                self.con.execute("UPDATE tickets SET session_started=1, updated_at=? WHERE id=? AND session_id=?",
                                 (db.now(), r.ticket_id, r.session_id))
        elif ev.get("type") == "assistant":
            msg = ev.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list):
                content = []
            for c in content:
                if not isinstance(c, dict):
                    continue
                text = c.get("text")
                if c.get("type") == "text" and isinstance(text, str) and text.strip():
                    r.last_text = text
        elif ev.get("type") == "result":
            r.result = ev
            self._add_cost(r, ev.get("total_cost_usd"))

    def _add_cost(self, r: Running, total) -> None:
        """result 事件带的是会话累计成本：和上次记的差就是这段新增；变小了说明换了会话（ticket restart）。"""
        if not isinstance(total, (int, float)) or isinstance(total, bool):
            return
        delta = total - r.cost_seen if total >= r.cost_seen else total
        r.cost_seen = total
        if delta <= 0:
            return
        r.round_cost += delta
        self.con.execute("UPDATE tickets SET cost_usd=cost_usd+?, session_cost=? WHERE id=?",
                         (delta, total, r.ticket_id))

    def _terminate(self, r: Running, why: str) -> None:
        _signal_group(r.proc, signal.SIGTERM)
        r.term_at = time.monotonic()
        self.log(r.workdir, "中止进程：%s" % why)

    def _handle_events(self, r: Running) -> None:
        for raw in r.tail.read_events():
            try:
                for ev in r.normalize(raw):  # 非 Claude 执行器的事件先翻译成 Claude 形状
                    self._on_event(r, ev)
            except Exception as e:  # 单个坏事件不能打断整个 tick
                self.log(r.workdir, "事件处理出错：%r" % e)

    def _flush_activity(self, r: Running) -> None:
        if not r.activity_dirty:
            return
        r.activity_dirty = False
        if r.action_moved:  # 只有真的有了新动作才解除「已提醒卡住」，纯文字输出不算
            r.action_moved = False
            self.con.execute("UPDATE tickets SET last_action_at=?, last_step=?, stall_alerted=0 WHERE id=?",
                             (r.last_action_at, r.last_step, r.ticket_id))
        else:
            self.con.execute("UPDATE tickets SET last_step=? WHERE id=?", (r.last_step, r.ticket_id))

    def _ingest_round(self, r: Running, workdir: str) -> None:
        got = self.con.execute("SELECT COUNT(*) FROM reports WHERE ticket_id=? AND id>?",
                               (r.ticket_id, r.report_mark)).fetchone()[0]
        core.ingest_spool(self.con, r.ticket_id, _spool_of(workdir), max(0, ROUND_MAX_REPORTS - got))

    def _while_running(self, r: Running, t) -> None:
        """进程运行中：随时收汇报（结果不必等进程退出才发出），检查卡死和「已汇报但进程不退」。"""
        self._ingest_round(r, t["workdir"])
        if not r.reported and self.con.execute(
                "SELECT 1 FROM reports WHERE ticket_id=? AND id>? AND status<>'progress' LIMIT 1",
                (r.ticket_id, r.report_mark)).fetchone():
            r.reported = True
            self.log(r.workdir, "已收到终态汇报")
        # 本轮已结束（最后一个事件是 result）、没交终态汇报、还有后台任务没结束：claude 在等后台任务的通知，
        # 任务结束时会唤醒模型接着做。这不是卡住（T0005：被误报卡住后用户停单，后台出图一起被杀）
        waiting = not r.reported and r.idle_since is not None and bool(r.bg)
        self._show_bg_wait(r, waiting)
        if r.reported:
            if (r.term_at is None and r.idle_since is not None
                    and time.monotonic() - r.idle_since >= config.linger_grace()):
                self._terminate(r, "已汇报且本轮已结束，结束仍在等待的后台任务")
            return
        if waiting:
            err = worker.result_error_text(r.result)
            if err and not r.api_alerted:
                # 模型接口报错（如余额不足）而后台任务还在跑：进程要等任务结束才会退出，马上告诉用户，
                # 赶在后台任务结束、模型被唤醒之前处理好，这一轮就能接着做
                r.api_alerted = True
                core.enqueue_message(self.con, r.ticket_id, templates.api_error_message(
                    r.ticket_id, err, worker.account_error(err), r.bg_shown))
                self.log(r.workdir, "模型接口报错，后台任务还在跑，已提醒用户")
                metrics.record(self.con, r.ticket_id, "api_error", err, code=worker.error_code(err, result_event=r.result))
            return  # 单轮超时照旧兜底
        quiet = db.now() - max(t["last_action_at"] or 0, t["started_at"] or 0)
        if quiet >= config.stall_seconds() and not t["stall_alerted"]:
            # 本轮有状态卡：卡片自己会标「疑似卡住」，不另推消息（不需要用户回答；真卡死到超时会报 blocked 提醒）
            on_card = status_card.live_card(t, db.now()) is not None and not t["card_closed"]
            with db.tx(self.con):
                if not on_card:
                    core.enqueue_message(self.con, r.ticket_id,
                                         templates.stall_message(r.ticket_id, int(quiet // 60), t["last_step"]))
                self.con.execute("UPDATE tickets SET stall_alerted=1 WHERE id=?", (r.ticket_id,))
            self.log(r.workdir, "疑似卡住：%d 秒没有新动作，%s" % (quiet, "状态卡已标出" if on_card else "已提醒用户"))
            metrics.record(self.con, r.ticket_id, "stall_flag", t["last_step"] or "")
        if quiet >= config.stall_seconds():
            self._escalate_stall(r, t, quiet)

    def _tool_procs(self, r: Running) -> list:
        """这次工具调用起的进程：worker 的后代里，启动时间不早于最近一次工具调用的（后台任务、MCP 服务更早，不碰）。"""
        if r.tool_started is None:
            return []
        window = time.time() - r.tool_started + 2
        return [(pid, cpu) for pid, age, cpu in procs.tree(r.proc.pid) if age <= window]

    def _escalate_stall(self, r: Running, t, quiet: float) -> None:
        """卡住分级处置（issue #16，实测 Claude Code 2.1.316 的 -p 模式）：
        ① 标「疑似卡住」（上面）；② 没有动作满 TICKETD_STALL_INTERRUPT、且这次工具调用起的进程这段时间没在消耗 CPU：
        结束这些进程，worker 收到工具报错后由模型接着做或汇报（给 claude 发 SIGINT 会直接结束这一轮、交不了汇报，不用）；
        ③ 满 TICKETD_STALL_ABORT 仍没进展（如进程卡在不可中断的 I/O 里）：中止这一轮，报 blocked，会话保留。
        还在消耗 CPU 的是在跑的慢命令，不算卡死，静止计时从头算。"""
        now = time.monotonic()
        if r.flat_since is not None and now - r.cpu_sampled < STALL_SAMPLE:
            pass
        else:
            tool = self._tool_procs(r)
            cpu = sum(c for _, c in tool)
            busy = r.cpu_last is not None and cpu - r.cpu_last >= max(0.01, STALL_CPU_SHARE * (now - r.cpu_sampled))
            if r.cpu_last is None or busy:
                if r.cpu_last is not None and not r.busy_logged:
                    self.log(r.workdir, "疑似卡住，但这次命令还在消耗 CPU（+%.0f 秒），先不中断" % (cpu - r.cpu_last))
                    r.busy_logged = True
                r.flat_since = now
            r.cpu_last, r.cpu_sampled = cpu, now
        flat = now - r.flat_since
        stall = config.stall_seconds()
        interrupt, abort = config.stall_interrupt(), config.stall_abort()
        if interrupt and not r.interrupted and quiet >= interrupt and flat >= interrupt - stall:
            r.interrupted = True
            tool = self._tool_procs(r)
            for pid, _ in tool:
                try:
                    os.kill(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
            metrics.record(self.con, r.ticket_id, "stall_interrupt", "%d 个进程" % len(tool))
            self.log(r.workdir, "卡住 %d 分钟、命令没在消耗 CPU：%s" % (
                quiet // 60, "已结束这次命令的 %d 个进程，worker 会收到报错接着做" % len(tool) if tool
                else "没有找到可中断的命令进程"))
        if (abort and r.term_at is None and quiet >= abort and flat >= abort - stall):
            r.stall_aborted = True
            metrics.record(self.con, r.ticket_id, "stall_abort", t["last_step"] or "")
            self._terminate(r, "卡住 %d 分钟没有进展" % (quiet // 60))

    # ---------- 沙箱外执行（只跑用户批准过的脚本快照） ----------
    def _launch_runs(self) -> None:
        rows = self.con.execute(
            "SELECT r.* FROM runs r JOIN tickets t ON t.id=r.ticket_id"
            " WHERE r.status='approved' AND t.state IN ('idle','failed') ORDER BY r.id").fetchall()
        for run in rows:
            tid = run["ticket_id"]
            if tid not in self.running and tid not in self.runs:
                self._start_run(run)

    def _start_run(self, run) -> None:
        tid, rid = run["ticket_id"], run["id"]
        now = db.now()
        with db.tx(self.con):
            t = core.get(self.con, tid)
            cur = self.con.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()
            if t["state"] not in ("idle", "failed") or cur is None or cur["status"] != "approved":
                return
            self.con.execute("UPDATE runs SET status='running', started_at=? WHERE id=?", (now, rid))
            # 不改 started_at：这不是新的一轮，状态卡保持上一轮的结果；state=running 挡住同时起 worker
            states.move(self.con, tid, "start_run", last_step="沙箱外执行 R%d" % rid, last_action_at=now)
        workdir = t["workdir"]
        log_path = Path(workdir) / ("沙箱外执行-R%d.log" % rid)
        fout = None
        try:
            d = config.runs_dir()
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(str(d), 0o700)
            script_path = d / ("R%d.sh" % rid)
            fd = os.open(str(script_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_BINARY", 0), 0o600)
            try:
                os.write(fd, run["script"].encode("utf-8"))
            finally:
                os.close(fd)
            fout = safefs.open_append(log_path)  # 工单目录对 worker 可写：不跟随链接
            env = worker.user_env(dict(os.environ, TICKETD_TICKET=tid, TICKETD_RUN="R%d" % rid))
            env.pop("TICKETD_SPOOL", None)
            exit_path = d / ("R%d.exit" % rid)
            try:
                exit_path.unlink()
            except OSError:
                pass
            proc = procs.spawn([_bash(), "-c", RUN_WRAPPER, "ticketd-run", str(script_path), str(exit_path)],
                               str(script_path), cwd=workdir, stdin=subprocess.DEVNULL, stdout=fout,
                               stderr=subprocess.STDOUT, env=env)
        except Exception as e:
            with db.tx(self.con):
                self.con.execute("UPDATE runs SET status='done', exit_code=-1, finished_at=? WHERE id=?",
                                 (db.now(), rid))
                core.add_input(self.con, tid, "run_result",
                               "## 沙箱外执行结果（R%d）\n没能启动：%s。脚本没有执行。" % (rid, e))
                states.move(self.con, tid, "finish")
            self.log(workdir, "沙箱外执行 R%d 没能启动：%r" % (rid, e))
            return
        finally:
            if fout is not None:
                os.close(fout)
        self.con.execute("UPDATE runs SET pid=? WHERE id=?", (proc.pid, rid))
        self.runs[tid] = RunProc(proc, rid, tid, workdir, log_path, script_path)
        self.log(workdir, "沙箱外执行 R%d 开始（用户已批准）：%s" % (rid, run["path"]))

    def _watch_run(self, tid: str) -> None:
        rp = self.runs[tid]
        if rp.proc.poll() is None:
            state = core.get(self.con, tid)["state"]
            if rp.term_at is None and state in ("stopped", "held"):
                rp.why = "被用户%s中止" % ("停止" if state == "stopped" else "暂停")
            elif rp.term_at is None and time.monotonic() - rp.started > config.run_timeout():
                rp.why = "运行超过 %d 分钟被中止" % int(config.run_timeout() // 60)
            if rp.why and rp.term_at is None:
                _signal_group(rp.proc, signal.SIGTERM)
                rp.term_at = time.monotonic()
                self.log(rp.workdir, "沙箱外执行 R%d %s" % (rp.run_id, rp.why))
            elif rp.term_at is not None and time.monotonic() - rp.term_at > 10:
                _signal_group(rp.proc, procs.SIGKILL)
            return
        del self.runs[tid]
        _signal_group(rp.proc.pid, signal.SIGTERM, fallback=False)  # 脚本留在进程组里的后台进程
        procs.forget(rp.proc.pid)
        code = rp.proc.returncode
        took = time.monotonic() - rp.started
        tail = _read_from(rp.log_path, 0)
        if len(tail) > RUN_TAIL_CHARS:
            tail = "…" + tail[-RUN_TAIL_CHARS:]
        lines = ["## 沙箱外执行结果（R%d，用户批准后由 ticketd 在沙箱外执行）" % rp.run_id,
                 "退出码：%s，用时 %s%s" % (code, templates.dur(took), "（%s）" % rp.why if rp.why else ""),
                 "完整输出：%s" % rp.log_path,
                 "输出末尾：", "```", tail.rstrip() or "（没有输出）", "```",
                 "根据结果接着做。还需要在沙箱外做别的事，就再写脚本用 --run 申请。"]
        with db.tx(self.con):
            self.con.execute("UPDATE runs SET status='done', exit_code=?, finished_at=? WHERE id=?",
                             (code, db.now(), rp.run_id))
            core.add_input(self.con, tid, "run_result", "\n".join(lines))
            states.move(self.con, tid, "finish", last_action_at=db.now())
        for p in (rp.script_path, rp.script_path.with_suffix(".exit")):
            try:
                p.unlink()
            except OSError:
                pass
        self.log(rp.workdir, "沙箱外执行 R%d 结束：退出码 %s，用时 %.0fs" % (rp.run_id, code, took))

    def _requeue_inputs(self, r: Running, t, add_input: bool) -> None:
        """这一轮没做完：让下一轮还能拿到它的输入。会话已建立则加一条「从中断处继续」，否则把原输入改回 pending。"""
        if not add_input:
            return  # 压缩轮：输入还没投递，原样留着
        if t["session_started"]:
            core.add_input(self.con, r.ticket_id, "retry", RETRY_TEXT)
        else:
            self.con.executemany("UPDATE inputs SET status='pending' WHERE id=?", [(i,) for i in r.input_ids])

    def _schedule_retry(self, r: Running, t, delay: float, add_input: bool = True, **fields) -> None:
        tid = r.ticket_id
        with db.tx(self.con):
            self._requeue_inputs(r, t, add_input)
            states.move(self.con, tid, "finish", pid=None, retries=t["retries"] + 1,
                        retry_at=db.now() + delay, **fields)

    def _outage(self, r: Running, t, reason: str, detail: str, account: bool, add_input: bool = True) -> None:
        tid = r.ticket_id
        now = db.now()
        since = t["outage_since"] or now
        limit = config.outage_retry_hours() * 3600
        if now - since < limit:
            every = config.outage_retry_every()
            if t["outage_since"] is None:  # 只在进入故障等待时告诉用户一次，之后的自动重试不再打扰
                metrics.record(self.con, tid, "outage_start", "%s：%s" % (reason, detail),
                               code="balance" if "余额" in reason else "auth" if "认证" in reason else "network")
                until = time.strftime("%m-%d %H:%M", time.localtime(since + limit))
                plan = "每 %d 分钟自动试一次，最晚到 %s" % (max(1, int(every // 60)), until)
                if account:
                    core.add_report(self.con, tid, "waiting", "%s，这一轮没做完：%s" % (reason, detail),
                                    ask="处理好之后会自动接着做（%s）；也可以引用这条消息回复「继续」马上重试" % plan)
                else:
                    core.add_report(self.con, tid, "waiting",
                                    "%s，这一轮没做完，恢复后会自动接着做（%s）：%s" % (reason, plan, detail))
            self._schedule_retry(r, t, every, add_input=add_input, outage_since=since)
            self.log(r.workdir, "%s，故障等待中，%.0fs 后自动重试" % (reason, every))
            return
        if account:
            core.add_report(self.con, tid, "failed", "%s，这一轮没做完：%s" % (reason, detail),
                            ask="处理好之后引用这条消息回复「继续」，我从中断处接着做")
        else:
            core.add_report(self.con, tid, "failed",
                            "%s，自动重试 %.0f 小时仍未恢复：%s" % (reason, limit / 3600, detail),
                            ask="恢复后引用这条消息回复「继续」，我从中断处接着做")
        # 到期：停止自动调度（auto_halted），但输入照样留好——压缩轮的追问原本就还是 pending，普通轮按重试的规则补上。
        # 原来只标 failed，压缩轮留着的追问让调度器下一拍又选中这张单，一直重试下去（外部评测 P1）。
        # 用户追问「继续」、放开、授权、换会话时清掉 auto_halted，连同留着的输入一起投递
        metrics.end_outage(self.con, tid, "expired")
        with db.tx(self.con):
            self._requeue_inputs(r, t, add_input)
            states.move(self.con, tid, "fail", pid=None, outage_since=None, auto_halted=1)
        self.log(r.workdir, "%s，不再自动重试，本轮失败，等用户回复「继续」" % reason)

    def _show_bg_wait(self, r: Running, waiting: bool) -> None:
        text = _short_join(r.bg.values()) if waiting else None
        if text != r.bg_shown:
            r.bg_shown = text
            self.con.execute("UPDATE tickets SET bg_wait=? WHERE id=?", (text, r.ticket_id))
            if text:
                self.log(r.workdir, "本轮已结束，等后台任务：%s" % text)

    def _watch(self, tid: str) -> None:
        r = self.running[tid]
        self._handle_events(r)
        self._flush_activity(r)
        if r.proc.poll() is None:
            t = core.get(self.con, tid)
            state = t["state"]
            if state == "running" and not _replaced(r, t):
                self._while_running(r, t)
            if r.term_at is None and (state != "running" or _replaced(r, t)):
                # 进程还活着，工单却已不在 running：用户停止 / 暂停了它。停止后马上「继续」或「换会话」时，调度器
                # 一个 tick 都没看到 stopped，状态已经回到 idle（T0140：stop + restart 相隔几毫秒，旧进程又跑了 44 分钟，
                # 还把 session_started 记到了从没建出来的新会话上）。只有 _settle 会在进程活着时把 running 改走
                r.user_halt = state if state in ("stopped", "held") else ("stopped" if _replaced(r, t) else "held")
                why = {"held": "用户暂停"}.get(r.user_halt, "用户停止")
                if state not in ("stopped", "held"):
                    why += "（工单已%s）" % ("换了会话" if _replaced(r, t) else "恢复")
                self._terminate(r, why)
            elif r.term_at is None and time.monotonic() - r.started > config.turn_timeout():
                r.timed_out = True
                self._terminate(r, "超时")
            elif r.term_at is not None and time.monotonic() - r.term_at > 10:
                _signal_group(r.proc, procs.SIGKILL)
            return
        self._handle_events(r)
        self._flush_activity(r)
        self._reap(r)

    def _reap(self, r: Running) -> None:
        tid = r.ticket_id
        del self.running[tid]
        _signal_group(r.proc.pid, signal.SIGTERM, fallback=False)  # 清理 worker 留下的后台子进程
        try:
            swept = _sweep_orphans(_spool_of(core.get(self.con, tid)["workdir"]), signal.SIGTERM)
        except Exception:
            swept = 0
        procs.forget(r.proc.pid)
        if swept:
            self.log(r.workdir, "清理残留进程 %d 个" % swept)
        try:
            self._settle(r)
            t = core.get(self.con, tid)
            halt = _halted(r, t)
            if r.session_switched:
                outcome = "session_lost"
            elif r.compact and halt:
                outcome = halt  # 被用户打断的压缩不算压缩失败（不进压缩统计）
            elif r.compact:
                outcome = "compact" if r.compacted else "compact_failed"
            else:
                outcome = "handoff" if r.handoff else metrics.round_outcome(self.con, t)
                if halt and outcome == t["state"]:  # 没有汇报：按打断原因记，不记成收尾时已恢复的 idle
                    outcome = halt
                if r.ctx_max:
                    core.touch(self.con, tid, ctx_tokens=r.ctx_max)
            metrics.add_round(self.con, t, r.round_cost, outcome, r.ctx_max, started=r.started_wall)
        except Exception as e:  # 收割出错也不能让工单卡在 running、锁不释放
            self.con.execute("DELETE FROM locks WHERE ticket_id=?", (tid,))
            states.move(self.con, tid, "fail", pid=None)
            self.log(r.workdir, "收割出错：%r" % e)
            try:
                core.add_report(self.con, tid, "failed", "ticketd 内部错误：%r" % e)
            except Exception:
                pass

    def _settle_compact(self, r: Running) -> None:
        """压缩轮结束：不看汇报、不消耗输入。
        - 成功：ctx_tokens 清零，下一个 tick 投递这一轮的输入。
        - 临时故障（网络、429、5xx）：保留 ctx_tokens（下次仍先压缩），按普通轮次的规则退避重试或进入故障等待，
          不拿着几十万 token 的上下文去续做——那一轮多半也会失败，就算成功也是在烧钱。
        - 账户级故障（余额不足、认证失败）：保留 ctx_tokens，停在 waiting 并停止自动调度，不排重试。
          这类重试不会自己好，每 15 分钟空跑一次只是在等（T0173 连失败 24 次）；用户处理好后回复「继续」再压。
        - 其他（确定性）失败：清零后照常续做，不卡工单；结果卡上会提示会话没能压缩（core.add_report）。"""
        tid = r.ticket_id
        err = worker.result_error_text(r.result)
        if r.compacted and not err:
            core.touch(self.con, tid, pid=None, ctx_tokens=0, bg_wait=None)
            states.move(self.con, tid, "finish")
            metrics.record(self.con, tid, "compact")
            self.log(r.workdir, "会话压缩完成，接着投递这一轮的输入")
            return
        core.touch(self.con, tid, pid=None, bg_wait=None)
        t = core.get(self.con, tid)
        halt = _halted(r, t)
        if halt:
            # 用户暂停 / 停止打断了压缩：会话没有变短，保留 ctx_tokens，放开后由 start 重新判断、先压缩。
            # 原来落到下面的「确定性失败」分支清零，放开后直接拿大上下文跑普通轮（外部评测 P2）。不算压缩失败。
            # 用发信号时记下的原因判断：信号发出后、收尾前用户已经点了「继续」，工单状态已是 idle
            self.log(r.workdir, "会话压缩被用户%s打断，保留上下文规模，恢复后重新判断是否压缩" % (
                "暂停" if halt == "held" else "停止"))
            return
        if self._session_lost(r, t):
            return
        stderr_text = _read_from(Path(r.workdir) / ".stderr.log", r.stderr_offset)
        acct = worker.account_error(err, r.last_text, stderr_text)
        transient = not acct and worker.is_transient(r.proc.returncode, r.result, stderr_text)
        if acct or transient or err:
            metrics.record(self.con, tid, "model_error", "", code=worker.error_code(
                err, r.last_text, stderr_text, result_event=r.result))
        detail = worker._short(err or r.last_text or stderr_text or "没有看到 compact_boundary", 200)
        if t["state"] == "running" and acct:
            # 账户级故障（余额不足、认证失败）重试不会好，每 15 分钟空跑一次压缩只是在等（T0173：失败 24 次）。
            # 保留 ctx_tokens，停在 waiting，等用户充值后回复「继续」再压；不排 retry_at，不再自动重试。
            metrics.record(self.con, tid, "compact_failed", "等用户处理：" + detail)
            metrics.record(self.con, tid, "outage_start", "模型接口%s：%s" % (acct, detail),
                           code="balance" if "余额" in acct else "auth")
            core.add_report(self.con, tid, "waiting", "模型接口%s，会话没能压缩：%s" % (acct, detail),
                            ask="处理好之后引用这条消息回复「继续」，我会先压缩会话再接着做")
            states.move(self.con, tid, "finish", pid=None, auto_halted=1)
            self.log(r.workdir, "会话压缩遇到%s，不再自动重试，等用户回复「继续」" % acct)
            return
        if t["state"] == "running" and transient:
            # 临时故障（网络、429、5xx）会自己好：保留 ctx_tokens，按普通轮次退避重试，短重试用完进故障等待。
            # 不拿着几十万 token 的上下文去续做——那一轮多半也会失败，成功了也是在烧钱。
            metrics.record(self.con, tid, "compact_failed", "稍后重试压缩：" + detail)
            delays = config.retry_delays()
            if t["retries"] < len(delays):
                self._schedule_retry(r, t, delays[t["retries"]], add_input=False)
                self.log(r.workdir, "会话压缩遇到临时故障，%.0fs 后重试压缩（不拿大上下文硬续做）" % delays[t["retries"]])
            else:
                self._outage(r, t, "网络或模型接口故障", detail, False, add_input=False)
            return
        core.touch(self.con, tid, ctx_tokens=0)
        states.move(self.con, tid, "finish")
        metrics.record(self.con, tid, "compact_failed", detail)
        self.log(r.workdir, "会话压缩没有成功（%s），照常续做" % detail)

    def _project_handoff(self, tid: str, mark: int) -> bool:
        """本轮报过 progress，且本轮里改归属留下了待投递的输入。"""
        q = ",".join("?" * len(core.PROJECT_INPUT_KINDS))
        return bool(self.con.execute(
            "SELECT 1 FROM reports WHERE ticket_id=? AND id>? AND status='progress' LIMIT 1", (tid, mark)).fetchone()
            and self.con.execute("SELECT 1 FROM inputs WHERE ticket_id=? AND status='pending' AND kind IN (%s) LIMIT 1"
                                 % q, (tid,) + core.PROJECT_INPUT_KINDS).fetchone())

    def _session_lost(self, r: Running, t) -> bool:
        """claude --resume 的会话不存在（T0140）：原来每一轮都 0 秒失败，用户的「执行」被吞掉、工单记失败。
        现在自动换新会话，这一轮的输入原样交给新会话（core.session_lost）。只认 Claude 的续做轮。"""
        if r.executor != "claude" or r.init_seen or not t["session_started"] or t["session_id"] != r.session_id:
            return False  # 会话起来过（有 init）就不是这个错：报错里引用了这句话的真实轮次不算
        if not worker.session_missing(r.result, _read_from(Path(r.workdir) / ".stderr.log", r.stderr_offset)):
            return False
        last_user = self.con.execute("SELECT MAX(id) FROM inputs WHERE ticket_id=? AND kind IN (%s)"
                                     % ",".join("?" * len(core.USER_INPUT_KINDS)),
                                     (r.ticket_id,) + core.USER_INPUT_KINDS).fetchone()[0] or 0
        if self.con.execute("SELECT 1 FROM inputs WHERE ticket_id=? AND kind='session_lost' AND id>? LIMIT 1",
                            (r.ticket_id, last_user)).fetchone():
            # 用户上次说话以来已经自动换过一次，新会话又找不到了：多半是本机 Claude Code 存不住会话，换多少次都一样
            if r.compact:
                core.touch(self.con, r.ticket_id, ctx_tokens=0)
            core.add_report(self.con, r.ticket_id, "failed", "会话又找不到了：自动换过一次新会话，还是存不住",
                            ask="多半是本机 Claude Code 存不住会话（~/.claude 写不进去、磁盘满了）。处理好后引用这条消息回复「继续」")
            states.move(self.con, r.ticket_id, "fail", pid=None, auto_halted=1)
            self.log(r.workdir, "会话 %s 找不到了，用户上次说话以来已自动换过一次会话，不再换：记失败" % r.session_id)
            return True
        r.session_switched = True
        core.session_lost(self.con, r.ticket_id, r.input_ids)
        if r.compact:
            core.touch(self.con, r.ticket_id, ctx_tokens=0)  # 新会话从头开始，用不着压缩
        metrics.record(self.con, r.ticket_id, "session_lost", r.session_id)
        self.log(r.workdir, "会话 %s 在 Claude Code 里找不到了：自动换新会话，这一轮的输入原样交给新会话" % r.session_id)
        return True

    def _missed_bg(self, r: Running, t) -> bool:
        """正常退出（有 result、退出码 0、不是模型接口报错）却没交汇报，而本轮里 worker 放到后台的任务已经结束：多半是完成
        通知夹在模型干活的中途、被漏看了，模型以为任务还在跑就结束了本轮（T0140：审查子代理 00:13 就交了结果，worker 定时
        醒来空等了 40 多分钟）。把这些任务的结果交给下一轮接着做，不直接记失败。用户上次说话以来只补一次：补的那一轮
        还不汇报就照常记失败（重试轮、停了再继续也算在这一次里）。"""
        if not r.bg_done or r.result is None or r.proc.returncode != 0 or worker.result_error_text(r.result):
            return False
        user_kinds = core.USER_INPUT_KINDS + ("session_lost",)  # 换了会话：新会话还没补过
        last_user = self.con.execute("SELECT MAX(id) FROM inputs WHERE ticket_id=? AND kind IN (%s)"
                                     % ",".join("?" * len(user_kinds)), (r.ticket_id,) + user_kinds).fetchone()[0] or 0
        if self.con.execute("SELECT 1 FROM inputs WHERE ticket_id=? AND kind='bg_missed' AND id>? LIMIT 1",
                            (r.ticket_id, last_user)).fetchone():
            return False
        # 子代理（有摘要的）优先，其次按完成先后；最多 6 条，免得把要救的那条结果挤掉
        done = sorted(r.bg_done.values(), key=lambda d: not d.get("summary"))[:6]
        lines = []
        for d in done:
            st = d.get("status") or ""
            label = BG_STATUS.get(st, st or "已结束")
            line = "### %s（%s）" % (d.get("desc") or "后台任务", label)
            if d.get("summary"):
                line += "\n交回的结果：\n%s" % d["summary"]
            if d.get("output_file"):
                line += "\n完整输出 / 对话记录：%s" % d["output_file"]
            lines.append(line)
        left = [desc for tid_, desc in r.bg_back.items() if tid_ not in r.bg_done]
        if left:
            lines.append("### 进程退出时还没结束、已被清理的后台任务（需要的话重跑）\n" + "\n".join("- " + x for x in left))
        with db.tx(self.con):
            core.add_input(self.con, r.ticket_id, "bg_missed", BG_MISSED_TEXT + "\n\n".join(lines))
            states.move(self.con, r.ticket_id, "finish", pid=None)
        metrics.record(self.con, r.ticket_id, "bg_missed", "、".join(d.get("desc") or "" for d in done))
        self.log(r.workdir, "未交汇报就结束了本轮，但本轮的 %d 个后台任务已经结束：交给下一轮接着做" % len(r.bg_done))
        return True

    def _close_round(self, tid: str, last_status: str, clean_report_id: Optional[int] = None) -> None:
        """交上终态汇报的一轮正常收尾（_settle 和重启恢复共用）。记「已恢复」和改状态在一个事务里，
        中间崩了不会留下半截（平台路线图 P0-7）。"""
        with db.tx(self.con):
            # 交上汇报了：模型接口是通的。之前在故障等待里的，记一条「已恢复」（控制台出错记录：持续多久、已恢复，T0109）
            metrics.end_outage(self.con, tid, "recovered")
            moved = states.move(self.con, tid, "fail" if last_status == "failed" else "finish",
                                pid=None, retries=0, retry_at=0, outage_since=None, bg_wait=None)
            if moved and clean_report_id is not None:
                core.approve_repeat_after_round(self.con, tid, clean_report_id)

    def _settle(self, r: Running) -> None:
        tid = r.ticket_id
        if r.compact:
            self._settle_compact(r)
            return
        self.con.execute("DELETE FROM locks WHERE ticket_id=?", (tid,))
        core.touch(self.con, tid, pid=None, bg_wait=None)  # 进程已退出；下面的状态迁移即使因停止/暂停而落空，pid 也要清掉
        t = core.get(self.con, tid)
        halt = _halted(r, t)  # 同一个时序也会让普通轮在「继续」之后被当成「未交汇报就退出」
        if halt != "stopped":
            self._ingest_round(r, t["workdir"])
        code = r.proc.returncode
        self.log(r.workdir, "进程退出 code=%s" % code)
        if halt:
            core.touch(self.con, tid, pid=None)
            if halt == "stopped":
                n = core.discard_spool(_spool_of(t["workdir"]))
                if n:
                    self.log(r.workdir, "被停掉的进程留下 %d 份没收的汇报，已作废" % n)
            return
        if r.stall_aborted:
            step = t["last_step"] or "当前步骤"
            core.add_report(self.con, tid, "blocked",
                            "卡在「%s」超过 %d 分钟没有进展，已中止这一轮" % (templates.short(step, 40),
                                                                   int(config.stall_abort() // 60)),
                            ask="多半是环境问题（网络盘、权限、外部服务）。处理好后引用这条回复「继续」，会用同一个会话接着做")
            states.move(self.con, tid, "finish", pid=None)
            return
        if r.timed_out:
            core.add_report(self.con, tid, "blocked",
                            "运行超过 %d 分钟已中止" % int(config.turn_timeout() // 60),
                            ask="是否继续？引用这条消息回复即可")
            states.move(self.con, tid, "finish", pid=None)
            return
        reports = self.con.execute("SELECT * FROM reports WHERE ticket_id=? AND id>? AND status<>'progress'"
                                   " ORDER BY id", (tid, r.report_mark)).fetchall()
        if not reports and self._session_lost(r, t):
            return
        if (not reports and code == 0 and not worker.result_error_text(r.result)
                and self._project_handoff(tid, r.report_mark)):
            # worker 改了归属、报 progress 结束本轮（prompts/worker.md）：正常结束，下一轮带上新项目的摘要。
            # 只认正常退出的：报完 progress 后崩了（接口出错、非零退出）走下面的重试 / 故障等待，留着的输入随重试一起送
            r.handoff = True
            metrics.end_outage(self.con, tid, "recovered")
            states.move(self.con, tid, "finish", pid=None, retries=0, retry_at=0, outage_since=None)
            return
        if reports:
            last = reports[-1]
            clean = last["status"] == "blocked" and code == 0 and not (r.result and r.result.get("is_error"))
            self._close_round(tid, last["status"], last["id"] if clean else None)
            return
        stderr_text = _read_from(Path(r.workdir) / ".stderr.log", r.stderr_offset)
        err = worker.result_error_text(r.result)
        acct = worker.account_error(err, r.last_text, stderr_text)
        transient = not acct and worker.is_transient(code, r.result, stderr_text)
        if acct or transient or err:  # 没交汇报就退出且看得出是模型接口的问题：记一条归类后的错误（匿名统计用）
            metrics.record(self.con, tid, "model_error", "", code=worker.error_code(
                err, r.last_text, stderr_text, result_event=r.result))
        delays = config.retry_delays()
        if transient and t["retries"] < len(delays):
            self._schedule_retry(r, t, delays[t["retries"]])
            self.log(r.workdir, "临时故障，%.0fs 后第 %d 次重试" % (delays[t["retries"]], t["retries"] + 1))
            return
        if acct or transient:
            # 余额不足、认证失败（重试不会马上好），或短重试用完还没恢复的网络/接口故障：进入故障等待，
            # 隔一段时间自动续跑，用户处理好或网络恢复后不用再说什么（原来直接记失败，要人发现后回「继续」，
            # 另一台机器上隔了 3 小时和 6.5 小时才被发现，issue #10）
            self._outage(r, t, "模型接口%s" % acct if acct else "网络或模型接口故障",
                         worker._short(err or r.last_text or stderr_text, 200), bool(acct))
            return
        if self._missed_bg(r, t):
            return
        summary = "worker 未交汇报就退出（code=%s）" % code
        if r.last_text:
            summary += "：" + worker._short(r.last_text, 200)
        ask = None
        if worker.is_client_error(err):
            # 不可恢复的 4xx（如网关不支持 PDF 类型的 tool_result）已经写进会话历史，续做多半还是同一个错误（issue #14）
            ask = "追问后还是同样的错误，就说「换新会话重来 %s」（工单目录和历次追问会带上）" % tid
        core.add_report(self.con, tid, "failed", summary, ask=ask)
        states.move(self.con, tid, "fail", pid=None)
