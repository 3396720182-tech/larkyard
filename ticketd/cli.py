from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from . import config, core, db, host, safefs, templates, usage

HEARTBEAT_STALE = 60


class LookupMiss(Exception):
    pass


def _text(args, name: str) -> str:
    value = getattr(args, name)
    path = getattr(args, name + "_file")
    if path:
        try:
            return Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise core.TicketError("读不了 %s：%s" % (path, e))
    if value is None:
        raise core.TicketError("缺少 --%s 或 --%s-file" % (name, name))
    return value


def add_migrate_args(ap) -> None:
    ap.add_argument("--dry-run", action="store_true", help="只列出要做的事，不改任何东西（在哪儿都能跑）")
    ap.add_argument("--undo", action="store_true", help="按备份退回迁移前的样子")
    ap.add_argument("--profile", default="", help="bridge 的 profile（默认取 ticketd 服务里的 LARK_CHANNEL_PROFILE）")
    ap.add_argument("--yes", action="store_true", help=argparse.SUPPRESS)  # install.sh 已经确认过
    ap.add_argument("--update-url", default="", help=argparse.SUPPRESS)
    ap.add_argument("--channel", default="", help=argparse.SUPPRESS)
    ap.add_argument("--installed-now", action="store_true", help=argparse.SUPPRESS)


def build_parser(command: str = "") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ticket", description="ticketd 工单命令")
    sub = p.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("new", help="派单（bridge 会话用）")
    n.add_argument("--chat", required=True)
    n.add_argument("--message", required=True)
    n.add_argument("--title", required=True)
    n.add_argument("--slug", required=True)
    n.add_argument("--request")
    n.add_argument("--request-file")
    n.add_argument("--ack", required=True)
    n.add_argument("--note")
    n.add_argument("--grant", action="append", default=[])
    n.add_argument("--sender")
    n.add_argument("--cat", help="大类（用量统计用，7 选 1：%s）；不给或认不出时本机按关键词判断" % " / ".join(
        "%s=%s" % (k, usage.CAT_TEXT[k]) for k in usage.CATS))
    n.add_argument("--project", help="归入哪个项目（项目名，或 none = 不归入；不给时按关键词和授权目录自动匹配）")
    n.add_argument("--executor", choices=core.EXECUTORS,
                   help="worker 用哪个 agent（默认 TICKETD_EXECUTOR，未设为 claude）")

    s = sub.add_parser("send", help="把用户追问转给工单")
    s.add_argument("ticket")
    s.add_argument("--message", required=True)
    s.add_argument("--text")
    s.add_argument("--text-file")

    lk = sub.add_parser("lookup", help="按消息 id 查工单")
    lk.add_argument("--message", required=True)

    reply = sub.add_parser("reply", help="按引用消息查单并转交追问（bridge 用，首行输出工单号）")
    reply.add_argument("--quote", required=True)
    reply.add_argument("--message", required=True)
    reply.add_argument("--text", required=True)

    # 高频命令已完整注册。总帮助、未知命令和其余入口仍构造整棵命令树。
    if command in sub.choices:
        return p

    dg = sub.add_parser("direct", help="直出（bridge 调）：被标记的人带指令的生成请求，原样交给网关（openspec direct-gen）")
    dg.add_argument("--message", required=True)
    dg.add_argument("--chat", required=True)
    dg.add_argument("--sender", required=True)
    dg.add_argument("--text")
    dg.add_argument("--text-file")
    dg.add_argument("--resource", action="append", default=[], help="消息附件在本机的路径（bridge 已下载）")

    r = sub.add_parser("report", help="worker 汇报")
    r.add_argument("--ticket", default=os.environ.get("TICKETD_TICKET"))
    r.add_argument("--status", required=True, choices=core.STATUSES)
    r.add_argument("--summary", required=True)
    r.add_argument("--artifact", action="append", default=[])
    r.add_argument("--ask")
    r.add_argument("--run", help="申请在沙箱外执行的脚本（工单目录里，≤8KB）；只能和 --status blocked 一起用")
    r.add_argument("--need-user-auth", metavar="报错原文",
                   help="lark-cli 报 need_user_authorization / missing_scope / user_unauthorized 时，"
                        "把报错原文原样传进来：ticketd 会私信授权链接，用户点完后这张单自动接着做。"
                        "只能和 --status blocked 一起用")

    for name in ("stop", "hold", "release", "restart", "approve", "show"):
        x = sub.add_parser(name)
        x.add_argument("ticket")
    g = sub.add_parser("grant")
    g.add_argument("ticket")
    g.add_argument("path", nargs="?", help="可写目录（绝对路径）")
    g.add_argument("--local-net", action="store_true", help="放开本机网络：连本机端口、在本机监听（只对 Claude 单生效）")
    g.add_argument("--socket", help="放开一个 unix socket 路径（如 /var/run/docker.sock；只对 Claude 单生效）")
    sub.add_parser("ls")
    bd = sub.add_parser("board", help="「我手上的单」：回复这条消息发一张总览卡（等你拍板 / 在跑 / 做完）")
    bd.add_argument("--message", required=True, help="回复哪条消息")
    bd.add_argument("--chat", help="群聊时给群的 chat_id：只列这个群里派的单；私聊不给，列全部")
    bd.add_argument("--all", action="store_true", help="每组最多 30 行（默认 8 行）")
    he = sub.add_parser("hello", help="报到卡：能做什么 + 点一下就开单的例句；不给 --message 时私信主人")
    he.add_argument("--message", help="回复哪条消息")
    ex = sub.add_parser("example", help="报到卡例句按钮的原话（bridge 点击时用）")
    ex.add_argument("key")
    pj = sub.add_parser("project", help="项目档案：new / ls / show / import / set")
    pjs = pj.add_subparsers(dest="action", required=True)
    pn = pjs.add_parser("new", help="登记一个项目")
    pn.add_argument("name")
    pn.add_argument("--keyword", action="append", default=[], help="匹配关键词（至少一个，每个 ≥ 2 个字符）")
    pn.add_argument("--dir", action="append", default=[], help="项目目录（绝对路径，可多个）")
    pjs.add_parser("ls", help="列出项目")
    ps = pjs.add_parser("show", help="打印档案全文")
    ps.add_argument("name")
    pt = pjs.add_parser("set", help="改一张单的归属：项目名，或 none = 移出项目")
    pt.add_argument("name")
    pt.add_argument("--ticket", default=os.environ.get("TICKETD_TICKET"))
    pi = pjs.add_parser("import", help="从文件导入档案")
    pi.add_argument("name")
    pi.add_argument("file")
    pi.add_argument("--replace", action="store_true", help="覆盖已有项目")
    dr = sub.add_parser("doctor", help="配置自检：当前环境和守护进程看到的配置是否一致、主用户、心跳")
    dr.add_argument("--dm", action="store_true", help="让守护进程按它自己的配置真的私信你一条，等它发完报结果")
    st = sub.add_parser("stats", help="最近几天的运行概况（成本、需要你的次数、失败、事件）")
    st.add_argument("--days", type=float, default=7)
    st.add_argument("--backfill", action="store_true", help="先从老工单的 .stream.jsonl 补成本（只补没有记录的单）")
    tm = sub.add_parser("telemetry", help="匿名使用统计（默认关闭）：status / show / on / off，见 docs/telemetry.md")
    tm.add_argument("action", nargs="?", default="status", choices=("status", "show", "on", "off"))
    tm.add_argument("--sent", action="store_true", help="和 show 一起用：看已经发过的报告")
    up = sub.add_parser("update", help="自动更新（默认关闭）：status / check / trust / hold / resume / rollback / adopt")
    up.add_argument("action", nargs="?", default="status",
                    choices=("status", "check", "trust", "hold", "resume", "rollback", "adopt"))
    up.add_argument("--main", help="trust：主公钥（文件或内容）")
    up.add_argument("--backup", help="trust：离线备份公钥（文件或内容）")
    up.add_argument("--fingerprint", help="trust：主公钥的 SHA256 指纹（发布者在更新源以外给你）")
    up.add_argument("--backup-fingerprint", help="trust：备份公钥的 SHA256 指纹")
    up.add_argument("--days", type=int, help="hold：暂停几天（1～7，默认 7）")
    up.add_argument("--undo", action="store_true", help="adopt：退回原来的就地运行")
    en = sub.add_parser("enroll", help="接入控制台（只由本人在终端执行）；--leave 退出。见 docs/spec.md §12")
    en.add_argument("url", nargs="?", help="控制台地址（https://）")
    en.add_argument("code", nargs="?", help="入网码（LY-XXXX-XXXX-XXXX，管理员给你）")
    en.add_argument("--release-key", help="主发版公钥的指纹 SHA256:…（管理员在控制台以外给你）")
    en.add_argument("--backup-key", help="备份发版公钥的指纹 SHA256:…")
    en.add_argument("--hostname", help="上报的主机名（默认本机主机名，只保留字母、数字和 . _ -）")
    en.add_argument("--leave", action="store_true", help="退出控制台：通知控制台并删除本机的设备令牌和控制台配置")
    cs = sub.add_parser("console", help="控制台接入：status / show（下一次心跳的完整内容）/ accept [c1|c2|c3]（换采集清单，"
                                        "只由本人在终端执行）")
    cs.add_argument("action", nargs="?", default="status", choices=("status", "show", "accept"))
    cs.add_argument("version", nargs="?", help="accept：要换成的采集清单版本（默认最新的 c3；c2 = 不报用量统计；"
                                               "c1 = 出错记录也不报）")
    dg = sub.add_parser("diag", help="诊断包：ticket diag [工单号] 生成并显示（不发送）；ticket diag send <文件> [--note 一句话] "
                                     "在本人看过、确认后发给控制台管理员")
    dg.add_argument("args", nargs="*", help="[工单号] 或 send <文件>")
    dg.add_argument("--note", default="", help="send：给管理员的一句话（≤500 字）")
    se = sub.add_parser("setup", help="安装向导（只由本人在终端执行）：飞书应用、工作区、服务、认主人、用户授权、自检")
    se.add_argument("--profile", default="", help="bridge 的 profile 名（默认 claude）")
    se.add_argument("--workspace", default="", help="工作区目录（默认 ~/larkyard-workspace；已有 profile 时用它的）")
    se.add_argument("--app-id", default="", help="用已有的飞书应用（App Secret 会在终端里不回显地问）")
    se.add_argument("--user-auth", action="store_true", help="只做用户身份授权（lark-cli auth login）")
    br = sub.add_parser("bridge", help="打包的 bridge：status / restart [--if-stale] / adopt [--dry-run | --undo]")
    br.add_argument("action", nargs="?", default="status", choices=("status", "restart", "adopt"))
    br.add_argument("--profile", default="", help="bridge 的 profile 名（默认按 ~/.lark-channel/active-profile）")
    br.add_argument("--if-stale", action="store_true", help="restart：在用的已是当前版本带的 bridge 就不重启")
    br.add_argument("--dry-run", action="store_true", help="adopt：只列出要改的文件")
    br.add_argument("--undo", action="store_true", help="adopt：按备份原样退回")
    mg = sub.add_parser("migrate", help="把已有的就地安装（早期版本、clone）转成受管安装 + 打包的 bridge：[--dry-run | --undo]")
    add_migrate_args(mg)
    return p


def _report_line(con, ticket_id: str) -> str:
    last = core.last_report(con, ticket_id)
    return ("%s %s" % (last["status"], last["summary"])) if last else "—"


def _liveness_warning() -> str:
    try:
        age = time.time() - config.heartbeat_path().stat().st_mtime
    except OSError:
        why = "无心跳"
    else:
        if age <= HEARTBEAT_STALE:
            return ""
        why = "心跳 %d 秒前" % age
    return "⚠️ ticketd 守护进程似乎没在运行（%s），工单已登记，恢复前不会执行。" % why


def _with_warning(out: str) -> str:
    warn = _liveness_warning()
    return out + "\n" + warn if warn else out


def cmd_new(con, a) -> str:
    from . import projects
    request = _text(a, "request")
    project, tied = projects.resolve(a.project, a.title, request, a.note, a.grant)
    tid = core.create_ticket(con, chat_id=a.chat, message_id=a.message, title=a.title, slug=a.slug,
                             request_text=request, ack_text=a.ack, note=a.note,
                             grant_paths=a.grant, sender=a.sender, executor=a.executor, cat=a.cat,
                             project=project)
    out = templates.ack_message(tid, a.title)
    if project:
        out += "\n归入项目：%s（不对就说「不是这个项目」或「归到 <别的项目>」）" % project
    elif tied:
        out += "\n可能属于项目 %s，没有归入（要归入就说「归到 <名>」）" % " / ".join(tied)
    return _with_warning(out)


def cmd_project(con, a) -> str:
    from . import projects
    if a.action == "new":
        path = projects.create(a.name, a.keyword, a.dir)
        return "已登记项目「%s」：%s" % (a.name, path)
    if a.action == "ls":
        return "\n".join("%s 版本 %s 关键词 %s" % (p["name"], p["version"], "、".join(p["keywords"]) or "无")
                         for p in projects.all_projects())
    if a.action == "show":
        try:
            return projects.archive_path(a.name).read_text(encoding="utf-8").rstrip("\n")
        except (OSError, UnicodeDecodeError):
            raise core.TicketError("没有项目「%s」" % a.name)
    if a.action == "set":
        if not a.ticket:
            raise core.TicketError("缺少 --ticket（或环境变量 TICKETD_TICKET）")
        return projects.reassign(con, a.ticket, None if a.name == "none" else a.name)
    path = projects.import_archive(con, a.name, a.file, a.replace)
    return "已导入项目「%s」：%s" % (a.name, path)


def cmd_send(con, a) -> str:
    return _send(con, a.ticket, a.message, _text(a, "text"))


def cmd_reply(con, a) -> str:
    ticket = _lookup(con, a.quote)
    print(ticket, flush=True)  # 命中后即使转交被拒，bridge 也能定位工单。
    return _send(con, ticket, a.message, a.text)


def _send(con, ticket: str, message: str, text: str) -> str:
    core.send_followup(con, ticket, message, text)
    if core.get(con, ticket)["state"] == "held":
        return _with_warning("已转给 %s（暂停中，放开后处理）" % ticket)
    return _with_warning("已转给 %s" % ticket)


def cmd_board(con, a) -> str:
    from . import board
    return board.send_board(con, a.message, a.chat, a.all)


def cmd_hello(con, a) -> str:
    from . import board
    return board.send_hello(con, a.message)


def cmd_example(con, a) -> str:
    from . import board
    say = board.example(a.key)
    if say is None:
        raise LookupMiss()
    return say


def cmd_lookup(con, a) -> str:
    return _lookup(con, a.message)


def _lookup(con, message: str) -> str:
    tid = core.lookup(con, message)
    if not tid:
        raise LookupMiss()
    return tid


def cmd_direct(con, a) -> str:
    """接下就跑（图、音频等结果；视频建好任务就返回，守护进程接着查），返回空串（回执已经排进发件箱）；
    不接退出码 1，什么都不写，bridge 照常交给主会话。"""
    from . import direct
    if os.environ.get("TICKETD_TICKET") or os.environ.get("TICKETD_SPOOL"):
        raise LookupMiss()   # worker 里不直出：会花主人的额度、绕开工单的记账
    text = _text(a, "text")
    job = direct.accept(con, message_id=a.message, chat_id=a.chat, sender=a.sender, text=text,
                        resources=a.resource)
    if not job:
        raise LookupMiss()
    direct.run(con, job)
    return ""


def cmd_report(con, a) -> str:
    if not a.ticket:
        raise core.TicketError("缺少 --ticket（或环境变量 TICKETD_TICKET）")
    run = core.read_run_script(core.get(con, a.ticket)["workdir"], a.run) if a.run else None
    core.add_report(con, a.ticket, a.status, a.summary, a.artifact, a.ask, run=run,
                    auth_error=a.need_user_auth)
    return "已记录 %s 的汇报：%s" % (a.ticket, a.status)


MAX_LISTED = 6


def _new_files(workdir: str, since: float) -> list:
    """本轮（since 之后）工单目录里新写的文件，相对路径，按修改时间倒序。跳过隐藏文件、ticketd 内部文件，不跟随链接。"""
    found = []
    try:
        for root, dirs, files in os.walk(workdir, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            if root.count(os.sep) - workdir.rstrip(os.sep).count(os.sep) > 3:
                dirs[:] = []
            for f in files:
                if f.startswith(".") or f == "过程.log":
                    continue
                p = os.path.join(root, f)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if st.st_mtime >= since:
                    found.append((st.st_mtime, os.path.relpath(p, workdir)))
            if len(found) > 500:
                break
    except OSError:
        return []
    return [rel for _, rel in sorted(found, reverse=True)]


def _stop_summary(con, t, verb: str) -> str:
    """停止 / 暂停时的交代（issue #17）：停在哪一步、这一轮写了哪些文件、怎么接着做。
    主会话把这段原样回复给用户；信息都是 ticketd 自己有的，不问 worker。"""
    now = time.time()
    lines = ["%s %s" % (verb, t["id"])]
    if t["state"] == "running":
        since = t["started_at"] or 0
        prog = core.last_progress(con, t["id"], since)
        where = []
        if prog:
            where.append("阶段「%s」" % templates.short(prog["summary"], 30))
        if t["last_step"]:
            ago = templates.ago(now - t["last_action_at"]) if t["last_action_at"] else ""
            where.append("最近：%s%s" % (templates.short(t["last_step"], 40), "（%s）" % ago if ago else ""))
        if where:
            lines.append("停在：" + " · ".join(where))
        files = _new_files(t["workdir"], since)
        if files:
            shown = "、".join(templates.short(f, 40) for f in files[:MAX_LISTED])
            more = " 等 %d 个" % len(files) if len(files) > MAX_LISTED else ""
            lines.append("这一轮写了：%s%s（目录 %s）" % (shown, more, templates.nice_path(t["workdir"])))
    if verb.startswith("⏹️"):
        lines.append("想接着做：说「恢复 %s」，会用同一个会话继续" % t["id"])
    else:
        lines.append("你放开前不会继续；放开时说「继续 %s」" % t["id"])
    from . import executors, worker
    lines.append("终端接管：%s" % executors.get(worker.executor_of(t)).takeover_hint(t))
    return "\n".join(lines)


def cmd_stop(con, a) -> str:
    t = core.get(con, a.ticket)
    core.stop(con, a.ticket)
    return _stop_summary(con, t, "⏹️ 已停止")


def cmd_hold(con, a) -> str:
    t = core.get(con, a.ticket)
    core.hold(con, a.ticket)
    return _stop_summary(con, t, "⏸️ 已暂停")


def cmd_release(con, a) -> str:
    was = core.release(con, a.ticket)
    if was == "stopped":
        return "▶️ 已恢复 %s，用同一个会话接着做" % a.ticket
    return "▶️ 已放开 %s" % a.ticket


def cmd_approve(con, a) -> str:
    rid = core.approve(con, a.ticket)
    return "▶️ 已批准 %s 的沙箱外执行（R%d），马上开始，结果会交给 worker 接着做" % (a.ticket, rid)


def cmd_restart(con, a) -> str:
    core.restart(con, a.ticket)
    return "🔄 %s 换了新会话重新接着做（原话和历次追问已带上，工单目录不变）" % a.ticket


def cmd_grant(con, a) -> str:
    n = sum(bool(x) for x in (a.path, a.local_net, a.socket))
    if n != 1:
        raise core.TicketError("grant 一次只授权一样：目录、--local-net 或 --socket <路径>")
    if a.path:
        p = core.grant(con, a.ticket, a.path)
        return "已授权 %s 可写：%s" % (a.ticket, p)
    what = core.grant_net(con, a.ticket, local=a.local_net, socket=a.socket)
    out = "已授权 %s 使用%s" % (a.ticket, what)
    from . import worker
    if worker.executor_of(core.get(con, a.ticket)) != "claude":
        out += "\n⚠️ 这是 Codex 单，Codex 的沙箱没有这个开关，授权不会生效"
    return out


def cmd_ls(con, a) -> str:
    from . import card
    rows = core.list_tickets(con)
    if not rows:
        return "（没有工单）"
    lines = []
    now = time.time()
    for t in rows:
        v = card.view(con, t, now)
        extra = ""
        if t["state"] == "running":
            extra = "  阶段：%s" % (v["phase"] or "—")
            if v["elapsed"] is not None:
                extra += "  用时 %s" % templates.dur(v["elapsed"])
        if t["cost_usd"]:
            extra += "  $%.2f" % t["cost_usd"]
        lines.append("%s  %-7s  %s  %s%s  可写：%s  最近：%s" % (
            t["id"], t["state"], t["title"], v["label"], extra,
            templates.scope_text(core.grants(con, t["id"])), _report_line(con, t["id"])))
    return "\n".join(lines)


LOG_TAIL_BYTES = 64 * 1024


def _log_tail(log: Path) -> list:
    try:
        fd = safefs.open_read(log)
        if fd is None:
            return ["（还没有过程日志）"]
        try:
            size = os.fstat(fd).st_size
            data = safefs.read_at(fd, max(0, size - LOG_TAIL_BYTES), LOG_TAIL_BYTES)
        finally:
            os.close(fd)
    except OSError:
        return ["（过程日志不可读）"]
    return data.decode("utf-8", errors="replace").splitlines()[-20:]


def _status_lines(con, t) -> list:
    """和状态卡同一套口径：显示状态、阶段（worker 自述）、最近一步和最后动作（ticketd 观测）。"""
    from . import card
    now = time.time()
    v = card.view(con, t, now)
    line = "%s  %s  状态：%s（%s）" % (t["id"], t["title"], t["state"], v["label"])
    if v["elapsed"] is not None:
        line += "  用时 %s" % templates.dur(v["elapsed"])
    out = [line]
    if t["state"] == "running":
        out.append("阶段：%s" % (templates.trail(v["phases"], done=False) if v["phases"] else "worker 还没报告阶段"))
        if v["last_action_at"]:
            out.append("最后动作：%s（%s）  最近一步：%s" % (
                templates.hm(v["last_action_at"]), templates.ago(now - v["last_action_at"]), v["last_step"] or "—"))
        if v["bg_wait"]:
            out.append("本轮已结束，等后台任务：%s（结束后 worker 会自动接着做）" % v["bg_wait"])
    run = con.execute("SELECT * FROM runs WHERE ticket_id=? AND status IN ('pending','approved','running')"
                      " ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
    if run is not None:
        what = {"pending": "待批准（用户明确同意后执行 `ticket approve %s`）" % t["id"],
                "approved": "已批准，马上执行", "running": "执行中"}[run["status"]]
        out.append("沙箱外执行 R%d（%s）：%s" % (run["id"], run["path"], what))
    return out


# ticket doctor 每一项的稳定英文 id（控制台心跳的 doctor.failed 用它，改名要同步控制台；格式 ^[a-z0-9_.-]{1,40}$）
DOCTOR_IDS = ("config", "config.unknown", "workspace", "costs", "owner", "daemon", "dm", "update", "telemetry",
              "console", "bridge", "user_auth")


def doctor_checks(con, dm: bool = False, costs: bool = True) -> list:
    """守护进程由 launchd / systemd 启动，只读 config.env；ticket 命令在 Claude Code 会话里跑，会先读环境变量
    （如 ~/.claude/settings.json 的 env）。两边不一致时，派单正常但守护进程的私信、执行会用错的值（2026-11-09 实例：
    TICKETD_OWNER 在 config.env 里是迁移带来的旧 open_id，周报私信报 open_id cross app）。
    返回 [(检查项 id, 给人看的一行)]；一行以 ❌ 开头算不通过。ticket doctor 和控制台心跳共用。"""
    lines = []
    names = sorted(set(k for k in os.environ if k.startswith("TICKETD_")) | set(
        k for k in config._file_values() if k.startswith("TICKETD_")))
    for k in names:
        env, file = os.environ.get(k), config.file_value(k)
        if k.startswith("TICKETD_CONSOLE"):
            # 控制台地址只能由 ticket enroll 写进 ~/.ticketd/console/，没有对应的配置项
            lines.append(("config.unknown", "⚠️ %s：没有这个配置项，不起作用（控制台只能用 ticket enroll 接入）" % k))
        elif env is not None and file is not None and env != file:
            lines.append(("config", "❌ %s：当前环境和 config.env 不一致（守护进程用 config.env 里的）" % k))
        elif env is not None and file is None and k not in ("TICKETD_HOME", "TICKETD_SPOOL", "TICKETD_TICKET",
                                                              "TICKETD_RUN", "TICKETD_PYTHON"):
            lines.append(("config", "⚠️ %s：只在当前环境里有，config.env 没有，守护进程看不到" % k))
    lines += [("workspace", x) for x in _workspace_drift()]
    from . import metrics
    checked, mismatched = metrics.reconcile_costs(con) if costs else (0, [])
    if mismatched:
        lines.append(("costs", "❌ 成本账目有 %d 张单和原始记录对不上：%s" % (len(mismatched), "，".join(
            "%s 库里 $%.2f / 重算 $%.2f" % m for m in mismatched[:5]))))
    elif checked:
        lines.append(("costs", "✅ 成本账目和原始记录一致（核对了 %d 张单）" % checked))
    owner = config.file_value("TICKETD_OWNER") or ""
    if not owner.startswith("ou_"):
        lines.append(("owner", "❌ config.env 里没有有效的 TICKETD_OWNER（ou_ 开头）：只为主用户派单、私信告警都会失败"))
    try:
        age = time.time() - config.heartbeat_path().stat().st_mtime
        if age > 60:
            lines.append(("daemon", "❌ 守护进程心跳 %d 秒前，可能没在运行" % age))
        else:
            lines.append(("daemon", "✅ 守护进程在运行（心跳 %d 秒前）" % age))
    except OSError:
        lines.append(("daemon", "❌ 没有守护进程心跳文件，服务可能没装或没启动"))
    if dm:
        ok, note = _doctor_dm(con)
        lines.append(("dm", ("✅ " if ok else "❌ ") + note))
    try:
        from . import update
        lines.append(("update", update.doctor_line(con)))
    except Exception as e:
        lines.append(("update", "⚠️ 自动更新状态读不出来：%r" % (e,)))
    try:
        from . import telemetry
        lines.append(("telemetry", "ℹ️ " + telemetry.status_lines(con)[0]))
    except Exception as e:
        lines.append(("telemetry", "⚠️ 匿名统计状态读不出来：%r" % (e,)))
    try:
        from . import console
        lines.append(("console", console.doctor_line(con)))
    except Exception as e:
        lines.append(("console", "⚠️ 控制台状态读不出来：%r" % (e,)))
    try:
        from . import bridge
        lines.append(("bridge", bridge.doctor_line()))
    except Exception as e:
        lines.append(("bridge", "⚠️ bridge 状态读不出来：%r" % (e,)))
    try:
        from . import userauth  # 只读守护进程记下的结论（心跳每 5 分钟调一次，不在这里跑 lark-cli）
        lines.append(("user_auth", userauth.doctor_line(con)))
    except Exception as e:
        lines.append(("user_auth", "⚠️ 飞书用户身份状态读不出来：%r" % (e,)))
    return lines


def cmd_doctor(con, a) -> str:
    if not (os.environ.get("TICKETD_TICKET") or os.environ.get("TICKETD_SPOOL")):
        try:
            from . import userauth
            userauth.refresh(con)  # 终端里现查一次（worker 里读不了钥匙串，lark-cli 会报成「没有 token」，不查）
        except Exception:  # noqa: BLE001
            pass
    lines = [line for _, line in doctor_checks(con, dm=getattr(a, "dm", False))]
    bad = sum(1 for line in lines if line.startswith("❌"))
    lines.insert(0, "配置自检：%s" % ("没有发现问题" if not bad else "%d 个问题" % bad))
    lines.append(db.version_line(con))  # 不进 doctor_checks：控制台心跳读那里的检查项 id
    return "\n".join(lines)


def _bridge_workspace() -> str:
    from . import workspace
    return workspace.bridge_workspace()


def _workspace_drift() -> list:
    """主会话约定（工作目录的 CLAUDE.md）是不是本仓库模板渲染出来的最新版（2026-11-08 发现线上那份停在 11-01）。"""
    from . import workspace
    try:
        st, live = workspace.state(_bridge_workspace())
    except (OSError, UnicodeDecodeError) as e:
        return ["❌ 读不了主会话约定或模板（%s）：%s" % (Path(_bridge_workspace()) / "CLAUDE.md", e)]
    if st == "nows":
        return ["⚠️ 找不到 bridge 的工作目录，没检查主会话约定（可以在 config.env 里写 TICKETD_WORKSPACE=<目录>）"]
    if st == "missing":
        return ["❌ 读不了主会话约定（%s）：文件不存在" % live]
    if st == "same":
        return ["✅ 主会话约定和本仓库的模板一致"]
    if st == "old":
        if workspace.auto_sync():
            return ["⚠️ 主会话约定（%s）是没改过的旧版模板：守护进程下次启动时自动换成新版（先备份）" % live]
        return ["⚠️ 主会话约定（%s）是没改过的旧版模板：执行 %s 换成新版（会先备份）"
                % (live, _sync_workspace_cmd(live.parent))]
    return ["❌ 主会话约定（%s）和本仓库的模板不一致，可能落后了：确认没有手改的内容后，执行 "
            "%s 同步（会先备份）" % (live, _sync_workspace_cmd(live.parent))]


def _sync_workspace_cmd(ws: Path) -> str:
    """重新生成主会话约定的命令。原生 Windows 上要能在 PowerShell 里直接粘贴执行：经 Git Bash 跑脚本。"""
    from . import workspace
    script = "%s/scripts/setup-workspace.sh" % workspace.root()
    if host.is_windows():
        bash = host.git_bash() or r"C:\Program Files\Git\bin\bash.exe"
        return "& '%s' '%s' '%s' --force（在 PowerShell 里）" % (bash, script, Path(ws).as_posix())
    return "%s %s --force" % ("scripts/setup-workspace.sh", ws)


def _doctor_dm(con, timeout: float = 45.0):
    """守护进程视角的私信测试：只放一行占位收件人的消息，收件人和发送都由守护进程自己决定。"""
    from . import metrics
    rid = metrics.send_owner(con, "🔧 ticket doctor 测试私信：守护进程按它自己的配置发出。收到即可，不用回复。")
    end = time.time() + timeout
    while time.time() < end:
        row = con.execute("SELECT status, last_error FROM outbox WHERE id=?", (rid,)).fetchone()
        if row["status"] == "sent":
            return True, "守护进程发出了测试私信（去飞书私聊里确认收到）"
        if row["status"] == "dead":
            return False, "测试私信没发出：%s" % (row["last_error"] or "")[:200]
        time.sleep(1)
    return False, "%d 秒内守护进程没有发出测试私信（服务没在运行，或发送在重试：看 ~/.ticketd/logs/alerts.log）" % timeout


def cmd_telemetry(con, a) -> str:
    from . import telemetry
    try:
        return telemetry.command(con, a.action, sent=a.sent)
    except PermissionError as e:
        raise core.TicketError(str(e))


def cmd_update(con, a) -> str:
    from . import update
    try:
        return update.command(con, a, workspace=_bridge_workspace())
    except (PermissionError, update.UpdateError) as e:
        raise core.TicketError(str(e))


def cmd_enroll(con, a) -> str:
    from . import console
    try:
        if a.leave:
            if a.url or a.code or a.release_key or a.backup_key or a.hostname:
                raise core.TicketError("--leave 不带其他参数")
            return "\n".join(console.leave(con))
        lines = console.enroll(con, a.url, a.code, a.release_key, a.backup_key, hostname=a.hostname)
        return "\n".join(lines + _windows_adopt_after_enroll(con, lines))
    except (PermissionError, ValueError, console.ConsoleError) as e:
        raise core.TicketError(e.text() if isinstance(e, console.ConsoleError) else str(e))
    except (KeyboardInterrupt, EOFError):
        raise core.TicketError("已取消")


def _windows_adopt_after_enroll(con, lines: list) -> list:
    """原生 Windows 的克隆装法入网成功后，接着切到受管安装（openspec windows-self-update D8）：控制台给的「先装、
    再入网」两行也能切过去。切不了只说明原因，入网本身已经成功。"""
    from . import update
    if not host.is_windows() or not lines or not str(lines[0]).startswith("✅") or update.is_managed() \
            or os.environ.get("LARKYARD_NO_ADOPT") == "1":
        return []
    from . import winadopt
    try:
        return ["", "切到自动更新："] + winadopt.adopt(con)
    except winadopt.AdoptError as e:
        return ["", "⚠️ 还没切到自动更新：%s。处理完重跑一次安装命令即可" % e]


def cmd_console(con, a) -> str:
    from . import console
    if a.version and a.action != "accept":
        raise core.TicketError("只有 accept 带清单版本")
    try:
        return console.command_console(con, a.action, a.version)
    except (PermissionError, ValueError, console.ConsoleError) as e:
        raise core.TicketError(e.text() if isinstance(e, console.ConsoleError) else str(e))
    except (KeyboardInterrupt, EOFError):
        raise core.TicketError("已取消")


def cmd_diag(con, a) -> str:
    from . import diag
    try:
        return diag.command(con, a.args, a.note)
    except (PermissionError, ValueError) as e:
        raise core.TicketError(str(e))


def cmd_setup(con, a) -> str:
    from . import bridge, setup
    try:
        code = setup.run(a.profile, a.workspace, a.app_id, user_auth_only=a.user_auth)
    except (setup.SetupError, bridge.BridgeError) as e:
        raise core.TicketError(str(e))
    except (KeyboardInterrupt, EOFError):
        raise core.TicketError("已取消（重新执行 ticket setup 会从没做完的那一步接着做）")
    if code:
        raise core.TicketError("向导没有完成")
    return ""


def _confirm_yes(text: str) -> bool:
    from . import setup
    t = setup.Term()
    if not t.interactive:
        raise core.TicketError("要在终端里确认：不能在管道或脚本里执行")
    t.say(text)
    return t.ask("输入 yes 继续：") == "yes"


def cmd_bridge(con, a) -> str:
    from . import bridge, metrics
    try:
        if a.action == "status":
            return "\n".join(bridge.status_lines(a.profile))
        if a.action == "restart":
            return "\n".join(bridge.restart(a.profile, if_stale=a.if_stale,
                                             notify=lambda text: metrics.send_owner(con, text)))
        if a.undo:
            return "\n".join(bridge.undo_adopt())
        if a.dry_run:
            return "\n".join(bridge.adopt_plan_lines(bridge.adopt_plan(a.profile)) + ["（--dry-run：没有改任何东西）"])
        return "\n".join(bridge.adopt(a.profile, confirm=_confirm_yes))
    except bridge.BridgeError as e:
        raise core.TicketError(str(e))
    except (KeyboardInterrupt, EOFError):
        raise core.TicketError("已取消")


def cmd_stats(con, a) -> str:
    from . import metrics
    out = []
    if a.backfill:
        out.append("补了 %d 张老工单的成本" % metrics.backfill_costs(con))
    out.append(metrics.stats(con, a.days))
    keep = config.retention_days()
    if keep and a.days > keep:
        out.append("注：过程记录（事件、进度汇报、已发出的消息）只保留最近 %d 天（TICKETD_RETENTION_DAYS），"
                   "更早的不在上面的统计里" % keep)
    return "\n".join(out)


def _cost_text(t) -> str:
    try:
        cost, sess = t["cost_usd"] or 0, t["session_cost"] or 0
    except (KeyError, IndexError):
        return ""
    if not cost:
        return ""
    return "本单约 $%.2f（当前会话累计 $%.2f）" % (cost, sess)


def _ctx_text(con, t) -> str:
    n = con.execute("SELECT COUNT(*) ok, SUM(outcome='compact_failed') bad FROM rounds WHERE ticket_id=?"
                    " AND outcome IN ('compact','compact_failed')", (t["id"],)).fetchone()
    size = "上一轮约 %d 万 token" % (t["ctx_tokens"] // 10000) if t["ctx_tokens"] else "—"
    if n["ok"]:
        size += "；压缩过 %d 次%s" % (n["ok"], "（失败 %d 次）" % n["bad"] if n["bad"] else "")
    return size


def cmd_show(con, a) -> str:
    from . import executors, worker
    t = core.get(con, a.ticket)
    log = Path(t["workdir"]) / "过程.log"
    tail = _log_tail(log)
    info = _status_lines(con, t) + [
        "目录：%s" % t["workdir"],
        "执行器：%s" % worker.executor_of(t),
        "成本：%s" % (_cost_text(t) or "—"),
        "上下文：%s" % _ctx_text(con, t),
        "worker PATH：%s" % worker.worker_env(t).get("PATH", ""),
        "终端接管：%s" % executors.get(worker.executor_of(t)).takeover_hint(t),
        "可写：%s" % templates.scope_text(core.grants(con, t["id"])),
        "最近汇报：%s" % _report_line(con, t["id"]),
        "过程（最后 20 行）：",
    ]
    return "\n".join(info + tail)


COMMANDS = {
    "new": cmd_new, "send": cmd_send, "lookup": cmd_lookup, "reply": cmd_reply,
    "direct": cmd_direct, "report": cmd_report,
    "stop": cmd_stop, "hold": cmd_hold, "release": cmd_release, "restart": cmd_restart, "approve": cmd_approve, "grant": cmd_grant,
    "project": cmd_project, "ls": cmd_ls, "board": cmd_board, "hello": cmd_hello, "example": cmd_example, "show": cmd_show, "stats": cmd_stats, "doctor": cmd_doctor,
    "telemetry": cmd_telemetry, "update": cmd_update, "enroll": cmd_enroll, "console": cmd_console, "diag": cmd_diag,
    "setup": cmd_setup, "bridge": cmd_bridge,
}


# 原生 Windows：受管安装和自动更新已支持（openspec windows-self-update，ticket update 放开）；早期私有版的迁移和
# 打包的 bridge 还没做
_WIN_UPDATE = "（原生 Windows 暂不支持：重跑一行安装命令（README「安装 → Windows」）就会切到自动更新）"
WINDOWS_UNSUPPORTED = {
    "migrate": "ticket migrate" + _WIN_UPDATE,
    "setup": "ticket setup（原生 Windows 用安装向导：在仓库目录里执行 py -3 -m ticketd.winsetup，或重跑一行安装命令）",
    "bridge": "ticket bridge（原生 Windows 暂不支持：bridge 自己管服务，用 lark-channel-bridge status / start；"
              "换了 PATH 要用 start，restart 不会更新启动脚本里的 PATH）",
}


def _check_project_result(workdir: str, archive: str) -> None:
    """属于项目的工单报 ready 前检查结果.md；档案读不了时只提示、不拦。"""
    from . import projects
    try:
        projects.parse(Path(archive).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("提示：读不了项目档案 %s，跳过检查" % archive, file=sys.stderr)
        return
    projects.check_result(Path(workdir) / "结果.md", Path(archive), os.environ.get("TICKETD_TICKET"))


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser(argv[0] if argv else "").parse_args(argv)
    con = None
    spool = os.environ.get("TICKETD_SPOOL")
    try:
        if args.cmd == "report" and spool:
            # worker 沙箱内：只写工单目录下的待收件，绝不打开数据库
            workdir = os.path.dirname(spool.rstrip("/"))
            if args.status != "progress":
                core.check_media_artifacts(workdir, args.artifact)
            archive = os.environ.get("TICKETD_PROJECT_ARCHIVE")
            if args.status == "ready" and archive:
                _check_project_result(workdir, archive)
            run = core.read_run_script(workdir, args.run) if args.run else None
            core.write_spool(spool, args.status, args.summary, args.artifact, args.ask, run,
                             auth_error=args.need_user_auth)
            print("已记录汇报：%s" % args.status)
            if args.need_user_auth:
                print("缺飞书用户授权的情况已登记：ticketd 会私信用户授权链接，用户点完后这张单会自动接着做，"
                      "你现在结束本轮即可，不用让用户回复。")
            if run:
                print("沙箱外执行的申请已登记（%s）。现在结束本轮：用户批准后 ticketd 会执行它，"
                      "退出码和输出会作为下一轮的输入交给你。" % run["path"])
            return 0
        if args.cmd in WINDOWS_UNSUPPORTED and host.is_windows():
            raise core.TicketError(WINDOWS_UNSUPPORTED[args.cmd])
        if args.cmd == "project" and args.action == "set" and spool:
            # worker 沙箱内：只登记申请，不开库；ticketd 收件时执行。项目目录沙箱里读得到：先查档案在不在，免得静默失败
            if args.name != "none":
                from . import projects
                if not projects.archive_path(args.name).is_file():
                    raise core.TicketError("没有项目「%s」：先请用户建项目" % args.name)
            core.write_spool_project(spool, args.name)
            print("已登记改归属，ticketd 收件后生效")
            return 0
        if args.cmd == "migrate":
            # 在打开数据库之前：--dry-run 不能改库，旧守护进程可能还在跑
            from . import bridge, migrate, update
            try:
                out = migrate.run(args)
            except (migrate.MigrateError, bridge.BridgeError, update.UpdateError) as e:
                raise core.TicketError(str(e))
            except (KeyboardInterrupt, EOFError):
                raise core.TicketError("已取消")
            if out:
                print(out)
            return 0
        con = db.connect()
        out = COMMANDS[args.cmd](con, args)
    except LookupMiss:
        return 1
    except core.TicketError as e:
        print("错误：%s" % e, file=sys.stderr)
        return 2
    except Exception as e:
        print("错误：内部错误：%r" % (e,), file=sys.stderr)
        return 2
    finally:
        if con is not None:
            con.close()
    if out:
        print(out)
    return 0
