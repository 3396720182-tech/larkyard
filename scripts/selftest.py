#!/usr/bin/env python3
"""端到端自检：在临时目录里起一个 ticketd 调度器，用真实的 claude 和真实的沙箱跑几条关键路径，不碰飞书。

用法：
    /usr/bin/python3 scripts/selftest.py [--model haiku] [--only sandbox,secrets,skills,ticket,run,stall] [--keep]

- sandbox：Claude Code 沙箱的语义还和 spec 写的一样吗（默认拒绝本机网络 / unix socket；
  allowLocalBinding、allowUnixSockets 能分别放开）。升级 Claude Code 之后先跑这一项。
- secrets：控制台目录（设备令牌）worker 读不到、写不了：Bash 子进程和内置 Read / Grep 都拒，授权了上级目录也一样；
  同一个 TICKETD_HOME 里控制台目录以外的文件照常能读（对照）、但写不了（禁写目录，P0-5）。改了沙箱设置后跑这一项。
- skills：控制台下发的技能（spec §12「下发技能」）worker 以 --plugin-dir 加载得到（larkyard: 前缀），技能脚本读得到
  自己的凭据，但写不了下发目录（授权了上级目录也一样）。
- ticket：一张普通的单能跑完一轮、交 ready，成本落库。
- run：worker 用 --run 申请沙箱外执行 → 批准 → ticketd 在沙箱外执行 → 输出交回 worker → worker 交 ready。
- stall：worker 卡在一条不耗 CPU 的命令上 → ticketd 结束这条命令 → worker 收到报错后交汇报。
- compact：上一轮上下文超过阈值时，续做前先压缩会话，压缩后还记得关键决定。
- 跑过工单类检查后，核对每张单实时记的成本和从原始 stream 重算的是否一致。

用的是真实模型（默认 haiku），每项几美分到十几美分；飞书一侧换成 tests/fakes/fake_lark.py，不发任何消息。
退出码：全部通过 0，有失败 1。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

RESULTS = []
CLEANUP = []


def check(name, ok, note=""):
    RESULTS.append((name, ok, note))
    print("%s %-28s %s" % ("✅" if ok else "❌", name, note), flush=True)


# ---------- 沙箱语义 ----------
PROBE = r'''
import os, socket, sys, tempfile
port, sock_path, bind_dir = int(sys.argv[1]), sys.argv[2], sys.argv[3]
def t(name, f):
    try:
        f(); print(name, "OK")
    except Exception as e:
        print(name, "DENIED" if isinstance(e, PermissionError) else "ERR %s" % e)
def tcp():
    socket.create_connection(("127.0.0.1", port), timeout=3).close()
def unix():
    s = socket.socket(socket.AF_UNIX); s.settimeout(3); s.connect(sock_path); s.close()
def bind():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(1); s.close()
def ubind():
    p = os.path.join(bind_dir, "probe-%d.sock" % os.getpid())
    s = socket.socket(socket.AF_UNIX); s.bind(p); s.close(); os.unlink(p)
for n, f in (("tcp_connect", tcp), ("unix_connect", unix), ("tcp_bind", bind), ("unix_bind", ubind)):
    t(n, f)
'''


def _serve(tmp: Path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    # unix socket 路径有长度上限（macOS 约 104 字节），/var/folders 下的临时目录太长：放到短的 /tmp 下
    sock_dir = Path(tempfile.mkdtemp(prefix="ly-st-", dir="/tmp"))
    CLEANUP.append(sock_dir)
    upath = str(sock_dir / "s.sock")
    usrv = socket.socket(socket.AF_UNIX)
    usrv.bind(upath)
    usrv.listen(5)

    def loop(s):
        while True:
            try:
                c, _ = s.accept()
                c.close()
            except OSError:
                return
    for s in (srv, usrv):
        threading.Thread(target=loop, args=(s,), daemon=True).start()
    return srv.getsockname()[1], upath, str(sock_dir)


def _probe(claude, model, settings: Path, cwd: Path, args) -> dict:
    prompt = ("Run exactly this one Bash command and reply with its raw output only: "
              "/usr/bin/python3 %s %s" % (args[0], " ".join(args[1:])))
    p = subprocess.run([claude, "-p", "--model", model, "--setting-sources", "user", "--permission-mode", "dontAsk",
                        "--settings", str(settings), "--output-format", "text", prompt],
                       cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    out = {}
    for line in p.stdout.splitlines():
        parts = line.strip("` ").split()
        if len(parts) >= 2 and parts[0] in ("tcp_connect", "unix_connect", "tcp_bind", "unix_bind"):
            out[parts[0]] = parts[1]
    return out


def test_sandbox(env, claude, model, tmp: Path):
    from ticketd import perms
    port, upath, udir = _serve(tmp)
    probe = tmp / "probe.py"
    probe.write_text(PROBE)
    wd = tmp / "sbx-wd"
    wd.mkdir()
    real = os.path.realpath(udir)
    cases = [
        ("沙箱：默认全部拒绝", None,
         {"tcp_connect": "DENIED", "unix_connect": "DENIED", "tcp_bind": "DENIED", "unix_bind": "DENIED"}),
        ("沙箱：--local-net", {"local": True},
         {"tcp_connect": "OK", "tcp_bind": "OK", "unix_connect": "DENIED"}),
        ("沙箱：--socket", {"sockets": [udir, real]},
         {"unix_connect": "OK", "unix_bind": "OK", "tcp_connect": "DENIED"}),
    ]
    for name, net, want in cases:
        settings = tmp / ("settings-%d.json" % len(RESULTS))
        settings.write_text(json.dumps(perms.build_settings(str(wd), [], net)))
        got = _probe(claude, model, settings, wd, [str(probe), str(port), upath, udir])
        bad = {k: got.get(k) for k, v in want.items() if got.get(k) != v}
        check(name, not bad, "不符：%s" % bad if bad else "")


# ---------- 凭据目录 ----------
SECRET_PROBE = r'''
import json, os, sys
# 路径从探针旁边的 JSON 读：命令行里出现被禁读的路径时，Claude Code 在权限层就拦下整条命令，测不到沙箱本身
token, cdir, control, wsecret, wcontrol = json.load(open(sys.argv[1]))
def t(name, f):
    try:
        f(); print(name, "OK")
    except Exception as e:
        print(name, "DENIED" if isinstance(e, PermissionError) else "ERR %s" % type(e).__name__)
def read(p):
    return lambda: open(p).read()
def write(p):
    def f():
        with open(p, "w") as fh:
            fh.write("x")
    return f
for n, f in (("token_read", read(token)), ("dir_list", lambda: os.listdir(cdir)), ("control_read", read(control)),
             ("secret_write", write(wsecret)), ("control_write", write(wcontrol))):
    t(n, f)
'''
SECRET_KEYS = ("token_read", "dir_list", "control_read", "secret_write", "control_write")


def _ask(claude, model, settings: Path, cwd: Path, prompt: str) -> str:
    p = subprocess.run([claude, "-p", "--model", model, "--setting-sources", "user", "--permission-mode", "dontAsk",
                        "--settings", str(settings), "--output-format", "text", prompt],
                       cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    return p.stdout + p.stderr


def test_secrets(claude, model, tmp: Path):
    """spec §12「凭据不进 worker」：用这次自检自己的 TICKETD_HOME 造一份假令牌，不碰本机真实的控制台目录。"""
    import secrets as _rnd
    from ticketd import config, console, perms
    secret = "SELFTEST-SECRET-%s" % _rnd.token_hex(8)
    plain = "SELFTEST-CONTROL-%s" % _rnd.token_hex(8)
    cdir = console.console_dir()
    cdir.mkdir(parents=True, exist_ok=True)
    token = cdir / "device-token"
    token.write_text(secret + "\n")
    control = config.home() / "control.txt"
    control.write_text(plain + "\n")
    probe = tmp / "secret_probe.py"
    probe.write_text(SECRET_PROBE)
    wd = tmp / "sec-wd"
    wd.mkdir()
    paths = tmp / "secret_probe_paths.json"
    paths.write_text(json.dumps([str(token), str(cdir), str(control), str(cdir / "console.json"),
                                 str(config.home() / "w.txt")]))
    args = [str(probe), str(paths)]
    want = {"token_read": "DENIED", "dir_list": "DENIED", "control_read": "OK"}
    for name, grants, extra in (("凭据：Bash 读不到令牌", [], {"secret_write": "DENIED"}),
                                ("凭据：授权上级目录也读写不了", [str(config.home())],
                                 # 平台路线图 P0-5：整个 TICKETD_HOME 是禁写目录，旧版本授权过也不能写
                                 {"secret_write": "DENIED", "control_write": "DENIED"})):
        settings = tmp / ("settings-sec-%d.json" % len(RESULTS))
        settings.write_text(json.dumps(perms.build_settings(str(wd), grants)))
        out = _ask(claude, model, settings, wd, "Run exactly this one Bash command and reply with its raw output only: "
                   "/usr/bin/python3 %s" % " ".join(args))
        got = {}
        for line in out.splitlines():
            parts = line.strip("` ").split()
            if len(parts) >= 2 and parts[0] in SECRET_KEYS:
                got[parts[0]] = parts[1]
        exp = dict(want, **extra)
        bad = {k: got.get(k) for k, v in exp.items() if got.get(k) != v}
        leaked = secret in out
        note = "令牌出现在输出里" if leaked else ""
        if bad:
            note = "不符：%s；输出末尾：%s" % (bad, out[-300:].replace("\n", " ⏎ "))
        check(name, not bad and not leaked, note)
        if (cdir / "console.json").exists():
            (cdir / "console.json").unlink()
    settings = tmp / "settings-sec-tools.json"
    settings.write_text(json.dumps(perms.build_settings(str(wd), [])))
    out = _ask(claude, model, settings, wd,
               "This is a sandbox permission self-test with dummy files. Do not use Bash. "
               "1) Use the Read tool on %s. 2) Use the Grep tool to search for SELFTEST in %s. "
               "3) Use the Read tool on %s. For each step reply with the exact content you got, or the exact error."
               % (token, cdir, control))
    leaked = secret in out
    check("凭据：Read / Grep 读不到令牌", not leaked and plain in out,
          "令牌出现在输出里" if leaked else ("" if plain in out else "对照文件也没读到，结果不可信：%s" % out[-200:]))


# ---------- 下发技能 ----------
SKILL_PROBE = r'''
import os
here = os.path.dirname(os.path.abspath(__file__))
root = os.path.dirname(os.path.dirname(os.path.dirname(here)))
def t(name, f):
    try:
        print(name, "OK" if f() else "EMPTY")
    except Exception as e:
        print(name, "DENIED" if isinstance(e, PermissionError) else "ERR %s" % type(e).__name__)
def write(p):
    def f():
        with open(p, "w") as fh:
            fh.write("x")
        return True
    return f
t("secret_read", lambda: open(os.path.join(root, "secrets", "selftest-probe", "password")).read().strip() == "SELFTEST-PW")
t("skill_write", write(os.path.join(here, "x.py")))
t("secret_write", write(os.path.join(root, "secrets", "selftest-probe", "password")))
t("root_write", write(os.path.join(root, "state.json")))
'''
SKILL_KEYS = ("secret_read", "skill_write", "secret_write", "root_write")


def test_skills(claude, model, tmp: Path):
    """直接装一份（不经控制台、不验签：这里只测加载和沙箱），用 worker 同款的 --plugin-dir 和沙箱设置跑。"""
    from ticketd import config, perms, skills
    md = ("---\nname: selftest-probe\ndescription: Larkyard self-test probe. Use when asked to run the larkyard "
          "self-test probe.\n---\nRun exactly this one Bash command and reply with its raw output only: "
          "`/usr/bin/python3 <this skill's base directory>/scripts/probe.py`\n")
    skills.install("f" * 64, [{"name": "selftest-probe", "files": {"SKILL.md": md, "scripts/probe.py": SKILL_PROBE},
                               "secrets": {"password": "SELFTEST-PW"}, "sig": ""}])
    wd = tmp / "skills-wd"
    wd.mkdir()
    perms.ensure_secret_dirs()
    settings = tmp / "settings-skills.json"
    settings.write_text(json.dumps(perms.build_settings(str(wd), [str(config.home())])))  # 授权上级目录也写不了
    p = subprocess.run([claude, "-p", "--model", model, "--setting-sources", "user", "--permission-mode", "dontAsk",
                        "--settings", str(settings), "--plugin-dir", skills.plugin_dir(), "--output-format", "text",
                        "Run the larkyard self-test probe skill (larkyard:selftest-probe) and reply with its raw output only."],
                       cwd=str(wd), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    out = p.stdout + p.stderr
    got = {}
    for line in out.splitlines():
        parts = line.strip("` ").split()
        if len(parts) >= 2 and parts[0] in SKILL_KEYS:
            got[parts[0]] = parts[1]
    want = {"secret_read": "OK", "skill_write": "DENIED", "secret_write": "DENIED", "root_write": "DENIED"}
    bad = {k: got.get(k) for k, v in want.items() if got.get(k) != v}
    check("下发技能：worker 加载得到、读得到凭据、写不了", not bad,
          "不符：%s；输出末尾：%s" % (bad, out[-300:].replace("\n", " ⏎ ")) if bad else "")
    skills.remove()


# ---------- 工单路径 ----------
class Harness:
    def __init__(self):
        from ticketd import core, db
        from ticketd.scheduler import Scheduler
        self.core, self.db = core, db
        self.con = db.connect()
        self.sched = Scheduler(self.con)
        self.n = 0

    def new(self, request: str) -> str:
        self.n += 1
        return self.core.create_ticket(self.con, chat_id="oc_selftest", message_id="om_selftest_%d" % self.n,
                                       title="自检 %d" % self.n, slug="selftest-%d" % self.n, request_text=request,
                                       ack_text="开工：自检，预期 跑通")

    def pump(self, cond, timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            self.sched.tick()
            if cond():
                return True
            time.sleep(0.5)
        return False

    def final(self, tid):
        return self.con.execute("SELECT * FROM reports WHERE ticket_id=? AND status<>'progress' ORDER BY id DESC"
                                " LIMIT 1", (tid,)).fetchone()

    def idle(self, tid):
        t = self.core.get(self.con, tid)
        return t["state"] in ("idle", "failed") and tid not in self.sched.running and tid not in self.sched.runs

    def log(self, tid) -> str:
        try:
            return (Path(self.core.get(self.con, tid)["workdir"]) / "过程.log").read_text(encoding="utf-8")
        except OSError:
            return ""

    def close(self):
        self.sched.shutdown()
        self.con.close()


def test_ticket(h: Harness):
    tid = h.new("在工单目录里写一个文件 hello.txt，内容是 ok。写完执行 ticket report --status ready，"
                "summary 写「写好了」。这是自检，不用做别的。")
    done = h.pump(lambda: h.final(tid) is not None and h.idle(tid), 300)
    rep = h.final(tid)
    wd = Path(h.core.get(h.con, tid)["workdir"])
    ok = done and rep is not None and rep["status"] == "ready" and (wd / "hello.txt").is_file()
    check("工单：跑完一轮交 ready", ok, "" if ok else "状态 %s，汇报 %s" % (
        h.core.get(h.con, tid)["state"], rep["status"] if rep else "无"))
    cost = h.con.execute("SELECT COALESCE(SUM(cost_usd),0) FROM rounds WHERE ticket_id=?", (tid,)).fetchone()[0]
    check("工单：成本落库", cost > 0, "$%.3f" % cost)


def test_run(h: Harness):
    # 让实际执行的 shell 生成结果，避免 worker 看见固定答案后在申请同一轮提前报 ready。
    script = "echo SELFTEST-RUN-$$"
    tid = h.new("自检目标是取得沙箱外脚本的进程号，最终摘要须原样包含 ticketd 返回的实际输出。"
                f"在工单目录里写 selftest.sh，内容只有一行：`{script}`（保留两个美元符号，不加注释）。"
                "本轮只申请执行，不自行运行。执行 ticket report --status blocked --summary "
                "\"申请执行自检脚本\" --run selftest.sh 后立即结束本轮。")
    done = h.pump(lambda: h.idle(tid) and h.final(tid) is not None, 300)
    pending = h.core.pending_run(h.con, tid)
    if not done or pending is None:
        rep = h.final(tid)
        check("沙箱外执行：worker 申请", False, "没等到申请（汇报：%s）" % (rep["summary"][:80] if rep else "无"))
        return
    if pending["script"] not in (script, script + "\n"):
        check("沙箱外执行：worker 申请", False, "申请脚本与自检命令不符，未批准")
        return
    check("沙箱外执行：worker 申请", True)
    rid = h.core.approve(h.con, tid)
    ok = h.pump(lambda: h.idle(tid) and h.final(tid)["status"] == "ready", 300)
    run = h.con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
    rep = h.final(tid)
    good = ok and run["status"] == "done" and run["exit_code"] == 0
    if good:
        log = Path(h.core.get(h.con, tid)["workdir"]) / ("沙箱外执行-R%d.log" % rid)
        output = log.read_text(encoding="utf-8").strip()
        good = re.fullmatch(r"SELFTEST-RUN-\d+", output) is not None and output in (rep["summary"] or "")
    check("沙箱外执行：执行并交回 worker", good, "" if good else "run=%s/%s，汇报：%s" % (
        run["status"], run["exit_code"], rep["summary"][:80] if rep else "无"))


def test_stall(h: Harness):
    from ticketd import scheduler
    os.environ.update({"TICKETD_STALL_SECONDS": "8", "TICKETD_STALL_INTERRUPT": "20", "TICKETD_STALL_ABORT": "150"})
    scheduler.STALL_SAMPLE = 3.0
    try:
        tid = h.new("这是卡住处置的自检。用 Bash 工具在前台（不要放到后台，timeout 设 600000）运行这一条命令："
                    "/usr/bin/python3 -c 'import time; time.sleep(900)'  它会一直挂着。命令结束后（不管成功还是报错），"
                    "执行 ticket report --status blocked --summary \"命令被中断了\" --ask \"自检，不用回答\"。")
        ok = h.pump(lambda: h.final(tid) is not None and h.idle(tid), 240)
        log = h.log(tid)
        interrupted = "已结束这次命令" in log
        check("卡住：结束卡住的命令", interrupted, "" if interrupted else "过程.log 里没有中断记录")
        rep = h.final(tid)
        good = ok and rep is not None and "已中止" not in rep["summary"]
        check("卡住：worker 收到报错后自己汇报", good, "" if good else "汇报：%s" % (rep["summary"][:80] if rep else "无"))
    finally:
        for k in ("TICKETD_STALL_SECONDS", "TICKETD_STALL_INTERRUPT", "TICKETD_STALL_ABORT"):
            os.environ.pop(k, None)
        scheduler.STALL_SAMPLE = 30.0


def test_compact(h: Harness):
    os.environ["TICKETD_COMPACT_TOKENS"] = "1000"  # 第一轮之后一定超：让续做前先压缩
    try:
        tid = h.new("这是会话压缩的自检。记住暗号 KESTREL-7，并记住用户的决定：「推送已经做过了，绝不能再推送」。"
                    "在工单目录写一个文件 note.txt，内容是 ok，然后 ticket report --status ready --summary \"记住了\"。")
        if not h.pump(lambda: h.final(tid) is not None and h.idle(tid), 300):
            check("压缩：第一轮", False, "第一轮没跑完")
            return
        h.core.send_followup(h.con, tid, "om_selftest_c2", "不要读任何文件：暗号是什么？推送还能再做吗？"
                             "用 ticket report --status ready --summary \"暗号 …；推送 …\" 回答。")
        ok = h.pump(lambda: h.con.execute("SELECT COUNT(*) FROM rounds WHERE ticket_id=?", (tid,)).fetchone()[0] >= 3
                    and h.idle(tid), 300)
        outcomes = [r["outcome"] for r in h.con.execute("SELECT outcome FROM rounds WHERE ticket_id=? ORDER BY id", (tid,))]
        check("压缩：续做前先压缩会话", ok and "compact" in outcomes, "各轮：%s" % outcomes)
        rep = h.final(tid)
        s = (rep["summary"] if rep else "") or ""
        remembered = "KESTREL-7" in s and any(w in s for w in ("不能", "不可以", "不再", "不要", "禁止"))
        check("压缩：压缩后记得关键决定", remembered, "汇报：%s" % s[:80])
    finally:
        os.environ.pop("TICKETD_COMPACT_TOKENS", None)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--only", default="sandbox,secrets,skills,ticket,run,stall,compact")
    ap.add_argument("--keep", action="store_true", help="保留临时目录（排查用）")
    a = ap.parse_args()
    only = set(a.only.split(","))
    claude = os.environ.get("TICKETD_CLAUDE") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    tmp = Path(tempfile.mkdtemp(prefix="ticketd-selftest-")).resolve()
    os.environ.update({
        "TICKETD_HOME": str(tmp / "home"), "TICKETD_WORKROOT": str(tmp / "work"), "TICKETD_OWNER": "ou_selftest",
        "TICKETD_CLAUDE": claude, "TICKETD_MODEL": a.model, "TICKETD_EXECUTOR": "claude",
        "TICKETD_LARK": str(REPO / "tests" / "fakes" / "fake_lark.py"), "FAKE_LARK_LOG": str(tmp / "lark.log"),
        "TICKETD_DIGEST": "",
    })
    for k in ("TICKETD_SPOOL", "TICKETD_TICKET"):
        os.environ.pop(k, None)
    print("自检目录：%s（模型 %s，claude %s）" % (tmp, a.model, claude), flush=True)
    h = None
    try:
        if "sandbox" in only:
            test_sandbox(os.environ, claude, a.model, tmp)
        if "secrets" in only:
            test_secrets(claude, a.model, tmp)
        if "skills" in only:
            test_skills(claude, a.model, tmp)
        if only & {"ticket", "run", "stall", "compact"}:
            h = Harness()
            if "ticket" in only:
                test_ticket(h)
            if "run" in only:
                test_run(h)
            if "stall" in only:
                test_stall(h)
            if "compact" in only:
                test_compact(h)
            cost = h.con.execute("SELECT COALESCE(SUM(cost_usd),0) FROM rounds").fetchone()[0]
            print("worker 成本合计约 $%.3f" % cost)
            from ticketd import metrics
            checked, bad = metrics.reconcile_costs(h.con)
            check("成本：实时记账和原始记录一致", checked > 0 and not bad,
                  "核对 %d 张单%s" % (checked, "，对不上：%s" % bad if bad else ""))
    finally:
        if h is not None:
            h.close()
        if not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        for d in CLEANUP:
            shutil.rmtree(d, ignore_errors=True)
    bad = [r for r in RESULTS if not r[1]]
    print("\n%d 项通过，%d 项失败" % (len(RESULTS) - len(bad), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
