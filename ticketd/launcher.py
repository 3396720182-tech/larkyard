"""受管安装的启动器：服务（launchd / systemd）每次拉起 ticketd 都先跑这个文件，再 exec 当前版本的 bin/ticketd。

它负责「新版本自检超时或反复崩溃就切回上一个版本」（openspec add-signed-self-update，对抗审查 B4），所以：
- 安装在所有版本目录之外：~/.ticketd/app/launcher.py（由 `ticket update adopt` 从版本包里拷过去，新版本确认后才替换）；
- 只用 Python 标准库，绝不导入 ticketd 包或任何版本目录里的代码：新版本的 bin/ticketd、ticketd/__init__.py
  有语法错误也不影响这里；
- 状态只放在 ~/.ticketd/app/update-state.json，不读数据库（免得依赖新版本的表结构）。

update-state.json（ticketd/update.py 写，这里读和改）：
  {"status": "probation", "from": "0.3.0", "to": "0.3.1", "deadline": <epoch>, "window": <秒>, "starts": 0, "token": "..."}
  每次启动 starts 加一（守护进程按停机信号正常退出时记 clean_exit，那次不算）。看门狗记了 timed_out、或 starts 到 MAX_STARTS，就把 current 改回 from，status 记成
  rolled_back，再 exec 旧版本。墙钟已过 deadline、不是看门狗动的手、而且中间重新开过机（试用期里关机了），
  重新给一个完整试用期，只给一次；没重启过就按超时切回；第二次再过期就按超时切回。新版本守护进程自检通过后把 status 改成 confirmed。
试用期内另起一个看门狗进程，按单调时钟（睡眠不计时）等到试用期满 + 宽限还没确认（守护进程活着但卡死、
自检一直不过），就记下 timed_out 并结束守护进程，服务管理器重新拉起时这里按超时切回。

原生 Windows（openspec windows-self-update）：没有 exec、fork、符号链接，计划任务只在登录时拉起一次，所以分两层——
- `launcher.py supervise --home <数据目录>`：计划任务跑的常驻外层，只做托管（单实例锁、停机请求、service.env、
  按每轮的退出码决定马上重来 / 等 10 秒 / 退出），刻意不放判断逻辑：它的代码要等下次登录才换；
- `launcher.py once [--fresh]`：每一轮用子进程重新读这个文件跑一次：补救 current → 试用期判断（和上面同一份）→
  起守护进程 → 试用期内起看门狗线程 → 以守护进程的退出码退出。新启动器下一轮就生效，出错只影响一轮。
current 在 Windows 上是目录联接点（普通用户就能建），切换分三步改名，切换和补救都在状态锁里。
"""
# 平台路线图 P2-2：其余代码的平台专有调用都收进了 host.py；启动器按设计不导入 ticketd 包，自己的 fcntl / msvcrt /
# fork / sys.platform 留在这里（tests/test_platform.py 放行这个文件）
import json
import os
import signal
import sys
import time

try:
    import fcntl
except ImportError:  # 原生 Windows：锁用 msvcrt（见 locked）
    fcntl = None

WINDOWS = sys.platform == "win32"
# 这份启动器支持 Windows 受管安装（联接点、两层托管）。Windows 上切换、回滚、安装都只落到带这个标记的版本：
# 更早的版本里的启动器用 os.symlink 和 exec /bin/sh，在 Windows 上跑不起来（设计 D0）
WINDOWS_MANAGED = 1

STATE = "update-state.json"
MAX_STARTS = 3          # 试用期内第 3 次被拉起（前两次都退出了）就切回
WATCHDOG_GRACE = 30.0   # 过了 deadline 再等这么久，给守护进程自己按超时退出的机会
WATCHDOG_POLL = 5.0
KILL_WAIT = 60.0        # SIGTERM 之后等这么久再 SIGKILL（守护进程的停机流程最长 45 秒）


def app_dir():
    return os.path.dirname(os.path.abspath(__file__))


def read_state(app):
    try:
        with open(os.path.join(app, STATE), "r", encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


class locked:
    """update-state.json 的读改写都在这把锁里做（启动器、看门狗、守护进程的确认 / 安装各在不同进程里）。
    flock 按打开的文件计：同一进程里不要嵌套。"""

    def __init__(self, app):
        self.path = os.path.join(app, STATE + ".lock")

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        if fcntl is not None:
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        else:
            import msvcrt
            while True:
                try:
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        try:
            if fcntl is not None:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            else:
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(self.fd)


def boot_time():
    """这次开机的时刻（墙钟 − 含睡眠的开机时长）。拿不到返回 None。用来分辨「试用期里关机重启过」和
    「新版本自己退出了」：前者才值得再给一次试用期。"""
    if WINDOWS:
        try:
            import ctypes
            f = ctypes.windll.kernel32.GetTickCount64
            f.restype = ctypes.c_uint64
            return time.time() - f() / 1000.0
        except Exception:
            return None
    clk = getattr(time, "CLOCK_BOOTTIME", None) if sys.platform.startswith("linux") else \
        getattr(time, "CLOCK_MONOTONIC", None)  # macOS 的 CLOCK_MONOTONIC 含睡眠时间
    if clk is None:
        return None
    try:
        return time.time() - time.clock_gettime(clk)
    except OSError:
        return None


BOOT_SLACK = 120.0  # 两次算出的开机时刻差这么多以上才算重启过（墙钟校时会让它小幅漂移）


def rebooted(st):
    try:
        then, now = float(st.get("boot")), boot_time()
    except (TypeError, ValueError):
        return False
    return now is not None and abs(now - then) > BOOT_SLACK


def write_state(app, st):
    path = os.path.join(app, STATE)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    _replace(tmp, path)
    try:  # rename 本身也要落盘：断电后读到半个状态文件，坏版本就既不切回也没有看门狗
        dfd = os.open(app, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _replace(src, dst, tries=20, wait=0.1):
    """os.replace。Windows 上目标正被别的进程打开（守护进程每拍、看门狗不加锁读状态，杀毒软件扫新文件）时报
    PermissionError：等一会儿再试，最多约 2 秒（这里不能导入 ticketd.host）。"""
    if not WINDOWS:
        os.replace(src, dst)
        return
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait)


def version_dir(app, version):
    return os.path.join(app, "versions", version)


def windows_capable(vdir):
    """版本目录里的启动器带 WINDOWS_MANAGED 标记（不导入，读文件）。"""
    try:
        with open(os.path.join(vdir, "ticketd", "launcher.py"), "r", encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return False
    import re
    return re.search(r"^WINDOWS_MANAGED\s*=\s*[1-9]", text, re.M) is not None


def switch(app, version):
    """把 current 原子地指向 versions/<version>（相对链接，rename 一次完成）。
    Windows：联接点不能被 rename 覆盖，分三步（建 current.new-<pid> → current 改名为 current.old-<pid> →
    new 改名为 current → 删旧联接点本身）；调用方持有状态锁，中途被打断由 heal_current 补救。"""
    if not version or "/" in version or "\\" in version or version in (".", ".."):
        raise ValueError("bad version %r" % (version,))
    if not os.path.isdir(version_dir(app, version)):
        raise FileNotFoundError(version_dir(app, version))
    if not os.path.exists(os.path.join(version_dir(app, version), "bin", "ticketd")):
        raise FileNotFoundError(os.path.join(version_dir(app, version), "bin", "ticketd"))
    cur = os.path.join(app, "current")
    if WINDOWS:
        if not windows_capable(version_dir(app, version)):
            raise ValueError("%s 不支持 Windows 上的受管安装（早于 Windows 自动更新的版本）" % version)
        new, old = "%s.new-%d" % (cur, os.getpid()), "%s.old-%d" % (cur, os.getpid())
        for p in (new, old):
            if os.path.lexists(p):
                _rmlink(p)
        _mklink(app, version, new)
        moved = os.path.lexists(cur)
        if moved:
            os.rename(cur, old)
        try:
            os.rename(new, cur)
        except OSError:
            # 第 3 步失败（被占用等）：把旧的改回 current，不让 current 在下一轮启动器补救之前一直不在
            try:
                if moved and not os.path.lexists(cur):
                    os.rename(old, cur)
                _rmlink(new)
            except OSError:
                pass  # 还是不行：留给 heal_current
            raise
        try:
            _rmlink(old)
        except OSError:
            pass  # 删不掉（被占用）：留给下次 heal_current
        return
    tmp = "%s.tmp-%d" % (cur, os.getpid())
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    os.symlink(os.path.join("versions", version), tmp)
    os.replace(tmp, cur)


def _mklink(app, version, path):
    """Windows：目录联接点（绝对路径）；其他平台（测试走 Windows 分支时）：相对符号链接。"""
    if WINDOWS:
        import _winapi
        _winapi.CreateJunction(os.path.abspath(version_dir(app, version)), path)
    else:
        os.symlink(os.path.join("versions", version), path)


def _rmlink(path):
    """只删链接本身，绝不删链接指向的目录（不用 shutil.rmtree）。联接点用 rmdir 删。"""
    if os.path.islink(path):
        os.unlink(path)
    else:
        os.rmdir(path)


def heal_current(app, st=None):
    """Windows 三步切换中途被打断后的补救，只由持有状态锁的写路径和启动器调用。current 不在时：留下的
    current.new-* / current.old-* 里，指向状态里该跑的版本（试用期的 to，否则 version）的那个改回 current；
    都不是就优先 new（切换前状态已经写好）。多余的残留删掉。返回是否改动了什么。"""
    try:
        names = os.listdir(app)
    except OSError:
        return False
    cur = os.path.join(app, "current")
    left = sorted(n for n in names if n.startswith(("current.new-", "current.old-")))
    if not left:
        return False
    if not os.path.lexists(cur):
        st = read_state(app) if st is None else st
        want = st.get("to") if st.get("status") == "probation" else st.get("version")

        def points_to(n):
            try:
                return bool(want) and os.path.basename(os.path.realpath(os.path.join(app, n))) == want
            except OSError:
                return False
        pick = [n for n in left if points_to(n)] or [n for n in left if n.startswith("current.new-")] or left
        os.rename(os.path.join(app, pick[-1]), cur)
        left.remove(pick[-1])
    for n in left:
        try:
            _rmlink(os.path.join(app, n))
        except OSError:
            pass
    return True


def decide(app, now=None, fresh=False):
    """读状态、计启动次数，需要时切回。返回（可能已更新的）状态。启动器里任何异常都不能挡住启动当前版本。
    fresh（Windows：外层托管这次登录后起的第一轮）当作重启过：快速启动的「关机」是休眠，开机时刻认不出来。"""
    with locked(app):
        if WINDOWS:
            try:
                heal_current(app)
            except OSError as e:
                print("launcher: 补救 current 失败：%r" % (e,), file=sys.stderr, flush=True)
        return _decide(app, now, fresh)


def _decide(app, now=None, fresh=False):
    now = time.time() if now is None else now
    st = read_state(app)
    if st.get("status") != "probation":
        return st
    if st.pop("clean_exit", None):
        pass  # 上次是守护进程收到停机信号后正常退出的（用户重启服务、关机）：不算一次崩溃
    else:
        try:
            st["starts"] = int(st.get("starts") or 0) + 1
        except (TypeError, ValueError):
            st["starts"] = MAX_STARTS
    why = None
    try:
        deadline = float(st.get("deadline") or 0)
        window = float(st.get("window") or 0)
    except (TypeError, ValueError):
        deadline, window = 0.0, 0.0
    if st.get("timed_out"):
        why = "timeout"  # 看门狗在试用期满时结束的：新版本活着但没通过自检
    elif st["starts"] >= MAX_STARTS:
        why = "crash"
    elif now > deadline:
        if window > 0 and not st.get("extended") and (fresh or rebooted(st)):
            # 过了 deadline、看门狗没动手，而且中间重新开过机：试用期里关机了，不算新版本的错，
            # 重新给一个完整的试用期，只给一次。没重启过（新版本在 deadline 和看门狗之间自己退出）照常按超时切回
            st.update(deadline=now + window, extended=True, boot=boot_time())
        else:
            why = "timeout"
    if why:
        frm = st.get("from")
        try:
            switch(app, frm)
            st.update(status="rolled_back", reason=why, rolled_at=now, notified=False)
        except (OSError, ValueError) as e:
            # 上一个版本不在了：切不回去，只能接着跑新版本，由守护进程私信说明
            st.update(status="rollback_failed", reason=why, error=repr(e)[:200], rolled_at=now, notified=False)
    write_state(app, st)
    return st


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def watch(app, pid, token, remaining, clock=time.monotonic, sleep=time.sleep, kill=os.kill,
          alive=None, stop=None, force=None):
    """看门狗主体：再过 remaining + 宽限秒（单调时钟：电脑睡眠时不走，合盖不会误判超时）还在同一个试用期，
    就记下 timed_out、结束守护进程。返回是否动了手。
    alive / stop / force 默认按 pid 发信号；Windows 上传进程对象的 poll / 写停机请求 / kill（那里 os.kill 就是结束进程）。"""
    alive = alive or (lambda: _alive(pid))
    stop = stop or (lambda: kill(pid, signal.SIGTERM))
    force = force or (lambda: kill(pid, signal.SIGKILL))
    end_at = clock() + max(0.0, remaining) + WATCHDOG_GRACE
    while True:
        st = read_state(app)
        if st.get("status") != "probation" or st.get("token") != token:
            return False
        if not alive():
            return False
        if clock() >= end_at:
            break
        sleep(WATCHDOG_POLL)
    with locked(app):
        st = read_state(app)  # 锁里重读：守护进程可能刚刚确认了
        if st.get("status") != "probation" or st.get("token") != token:
            return False
        st["timed_out"] = True
        try:
            write_state(app, st)
        except OSError:
            pass
    try:
        stop()
    except OSError:
        return False
    end = clock() + KILL_WAIT
    while clock() < end:
        if not alive():
            return True
        sleep(1.0)
    try:
        force()
    except OSError:
        pass
    return True


def spawn_watchdog(app, st):
    """两次 fork：看门狗被系统收养，不留僵尸给守护进程；仍在服务的进程组 / cgroup 里，服务重启时一起结束。"""
    target = os.getpid()  # exec 之后就是守护进程
    try:
        remaining = float(st.get("deadline") or 0) - time.time()
    except (TypeError, ValueError):
        return
    try:
        pid = os.fork()
    except OSError:
        return
    if pid:
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
        return
    try:
        if os.fork():
            os._exit(0)
        try:
            # 不占着服务的标准输入输出（日志文件或管道）：守护进程退出后，读这些管道的一方不会被看门狗拖住
            devnull = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(devnull, fd)
        except OSError:
            pass
        watch(app, target, st.get("token"), remaining)
    except BaseException:
        pass
    os._exit(0)


# ---------- 原生 Windows：常驻外层（supervise）+ 每轮子进程（once） ----------
EXIT_RESTART = 75          # 和 update.EXIT_RESTART 一致：守护进程装了更新，马上下一轮
RESTART_DELAY = 10.0       # 其他退出：等这么久再起（对应 launchd ThrottleInterval / systemd RestartSec）
QUICK_ROUND = 30.0         # 一轮不到这么久就非正常结束算「很快失败」
QUICK_LIMIT = 3            # 连续这么多次很快失败：外层改用 launcher.prev.py 跑（新启动器自己坏了也不会停服务）
STOP_FILE = "daemon.stop"  # 和 daemon.stop_request_path()、winsvc.stop_path() 一致
WATCHDOG_MARK = "watchdog"
CREATE_NO_WINDOW = 0x08000000
DAEMON_CODE = ("import sys; sys.path.insert(0, sys.argv.pop(1)); from ticketd.daemon import main; "
               "sys.exit(main())")


def unbiased_clock():
    """Windows：不含睡眠和休眠的秒数（QueryUnbiasedInterruptTime；time.monotonic 在 Windows 上含睡眠，合盖过夜
    会被当成试用期超时）。拿不到退回 time.monotonic。"""
    try:
        import ctypes
        v = ctypes.c_ulonglong(0)
        if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(v)):
            return v.value / 1e7
    except Exception:
        pass
    return time.monotonic()


def python_exe():
    """守护进程和每一轮用 python.exe（要有标准输出可重定向）：外层是 pythonw.exe 时换成旁边的 python.exe。"""
    exe = os.environ.get("TICKETD_PYTHON") or sys.executable
    d, n = os.path.split(exe)
    if n.lower() == "pythonw.exe" and os.path.isfile(os.path.join(d, "python.exe")):
        return os.path.join(d, "python.exe")
    return exe


def load_env_file(path):
    """service.env（KEY=VALUE 一行一个，wininstall 写）。和 winsvc.load_service_env 同样的规则。"""
    out = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def request_stop(home):
    """看门狗的停机请求：O_EXCL 写带标记的 daemon.stop。用户的停机请求已经在就不覆盖（按用户的来：外层退出，
    下次登录时 decide 按 timed_out 切回）。返回是否写了。"""
    path = os.path.join(home, "db", STOP_FILE)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(WATCHDOG_MARK + "\n")
    return True


def _note(err, text):
    try:
        err.write(("%s launcher: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text)).encode("utf-8"))
        err.flush()
    except (OSError, ValueError):
        pass


def _open_logs(home):
    d = os.path.join(home, "logs")
    os.makedirs(d, exist_ok=True)
    return open(os.path.join(d, "daemon.out.log"), "ab"), open(os.path.join(d, "daemon.err.log"), "ab")


def once(app, home, fresh=False, popen=None, clock=None):
    """Windows 的一轮：补救 current、试用期判断、按真实版本目录起守护进程、试用期内看门狗线程，返回守护进程的退出码。"""
    import subprocess
    import threading
    popen = popen or subprocess.Popen
    try:
        st = decide(app, fresh=fresh)
    except Exception as e:  # 状态文件写不了等：照常启动当前版本
        print("launcher: %r" % (e,), file=sys.stderr, flush=True)
        st = {}
    if st.get("status") == "rolled_back" and not st.get("notified"):
        print("launcher: %s 自检不过（%s），已切回 %s" % (st.get("to"), st.get("reason"), st.get("from")),
              file=sys.stderr, flush=True)
    # 按真实版本目录运行：切换发生在这一轮里时，守护进程晚导入的模块也还是自己这个版本的
    root = os.path.realpath(os.path.join(app, "current"))
    if not os.path.isfile(os.path.join(root, "ticketd", "daemon.py")):
        print("launcher: 找不到 %s" % os.path.join(app, "current", "ticketd", "daemon.py"), file=sys.stderr, flush=True)
        return 1
    out, err = _open_logs(home)
    try:
        proc = popen([python_exe(), "-c", DAEMON_CODE, root], stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                     cwd=home, creationflags=CREATE_NO_WINDOW if WINDOWS else 0)
        if st.get("status") == "probation":
            try:
                remaining = float(st.get("deadline") or 0) - time.time()
            except (TypeError, ValueError):
                remaining = 0.0
            t = threading.Thread(target=watch, name="launcher-watchdog", daemon=True, args=(
                app, proc.pid, st.get("token"), remaining), kwargs={
                "clock": clock or unbiased_clock, "alive": lambda: proc.poll() is None,
                "stop": lambda: request_stop(home), "force": proc.kill})
            t.start()
        return proc.wait()
    finally:
        out.close()
        err.close()


def _lock_nb(fd):
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    import msvcrt
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)


def supervise(app, home, popen=None, sleep=time.sleep, clock=time.monotonic, max_rounds=0):
    """Windows 计划任务跑的常驻外层：只做托管，判断都在每一轮里（这段代码要等下次登录才换，接口只增不改）。
    max_rounds（测试用）> 0 时跑这么多轮后返回。"""
    import subprocess
    popen = popen or subprocess.Popen
    db = os.path.join(home, "db")
    os.makedirs(db, exist_ok=True)
    lock = open(os.path.join(db, "winsvc.lock"), "a+")  # 和克隆装法的托管进程（winsvc run）互斥
    for i in range(6):  # 安装程序探测锁时会短暂拿一下：稍等再试
        try:
            _lock_nb(lock.fileno())
            break
        except OSError:
            if i < 5:
                sleep(0.5)
    else:
        if sys.stderr is not None:  # pythonw 下没有标准错误
            print("launcher: supervisor already running", file=sys.stderr)
        lock.close()
        return 1
    stop = os.path.join(db, STOP_FILE)
    pidf = os.path.join(db, "winsvc.pid")
    try:
        os.unlink(stop)  # 上次留下的停机请求
    except OSError:
        pass
    with open(pidf, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    env = dict(os.environ)
    env.update(load_env_file(os.path.join(home, "service.env")))
    env["TICKETD_HOME"] = home
    env["TICKETD_SUPERVISOR_PID"] = str(os.getpid())  # 守护进程把作业句柄复制给这个常驻进程，见 winapi.keep_name_alive
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    _, err = _open_logs(home)
    _.close()
    rounds = quick = 0
    first = True
    try:
        while True:
            rounds += 1
            script = os.path.join(app, "launcher.py")
            prev = os.path.join(app, "launcher.prev.py")
            if quick >= QUICK_LIMIT and os.path.isfile(prev):
                script = prev
                if quick == QUICK_LIMIT:
                    _note(err, "连续 %d 轮很快失败，改用上一份启动器 %s" % (quick, prev))
            argv = [python_exe(), script, "once", "--home", home] + (["--fresh"] if first else [])
            first = False
            t0 = clock()
            try:
                code = popen(argv, stdin=subprocess.DEVNULL, stdout=err, stderr=err, env=env, cwd=app,
                             creationflags=CREATE_NO_WINDOW if WINDOWS else 0).wait()
            except OSError as e:
                _note(err, "这一轮起不来：%r" % (e,))
                code = -1
            quick = quick + 1 if code not in (0, EXIT_RESTART) and clock() - t0 < QUICK_ROUND else 0
            if os.path.exists(stop):
                try:
                    with open(stop, "r", encoding="utf-8") as f:
                        mark = f.read().strip()
                except OSError:
                    mark = ""
                try:
                    os.unlink(stop)
                except OSError:
                    pass
                if mark == WATCHDOG_MARK:
                    _note(err, "看门狗按试用期超时停了守护进程，马上下一轮（会切回上一个版本）")
                    continue
                _note(err, "已按停机请求退出")
                return 0
            if max_rounds and rounds >= max_rounds:
                return code
            if code != EXIT_RESTART:
                _note(err, "这一轮退出（%s），%d 秒后重新开始" % (code, RESTART_DELAY))
                sleep(RESTART_DELAY)
    finally:
        err.close()
        try:
            os.unlink(pidf)
        except OSError:
            pass
        lock.close()


def win_main(argv):
    """launcher.py supervise|once [--home <数据目录>] [--fresh]。计划任务没有环境变量可设：数据目录从参数带进来。"""
    app = app_dir()
    home = os.path.dirname(app)
    if "--home" in argv:
        i = argv.index("--home")
        if i + 1 < len(argv):
            home = argv[i + 1]
            os.environ["TICKETD_HOME"] = home
        del argv[i:i + 2]
    cmd = argv[0] if argv else "supervise"
    if cmd == "supervise":
        return supervise(app, home)
    if cmd == "once":
        return once(app, home, fresh="--fresh" in argv)
    print("用法：launcher.py supervise|once [--home <数据目录>] [--fresh]", file=sys.stderr)
    return 2



def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if WINDOWS:
        return win_main(argv)
    app = app_dir()
    try:
        st = decide(app)
    except Exception as e:  # 状态文件写不了等：照常启动当前版本
        print("launcher: %r" % (e,), file=sys.stderr, flush=True)
        st = {}
    if st.get("status") == "rolled_back" and not st.get("notified"):
        print("launcher: %s 自检不过（%s），已切回 %s" % (st.get("to"), st.get("reason"), st.get("from")),
              file=sys.stderr, flush=True)
    entry = os.path.join(app, "current", "bin", "ticketd")
    if not os.path.exists(entry):
        print("launcher: 找不到 %s" % entry, file=sys.stderr, flush=True)
        return 1
    if st.get("status") == "probation":
        spawn_watchdog(app, st)
    os.execv("/bin/sh", ["/bin/sh", entry] + argv)
    return 1  # 到不了


if __name__ == "__main__":
    sys.exit(main())
