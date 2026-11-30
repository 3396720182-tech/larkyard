"""发版包里的文件格式，客户端（update.copy_tracked）和发版工具（scripts/release.py）共用（openspec windows-self-update D7）。

- 一个包给所有平台：.gitattributes 里 eol=crlf 的（*.cmd、*.ps1）在包里是 CRLF。git 对象里存的是 LF，从对象打包时要换，
  不然 Windows 上 cmd.exe 读 LF 的批处理会错行（goto 找不到标签）。macOS / Linux 不执行这两类文件。
- Windows 上建不出来的路径（保留名、非法字符、以点或空格结尾、大小写不同的重名、太长）：发版前查出来。只用标准库。
"""
from __future__ import annotations

import fnmatch
import re

CRLF_GLOBS = ("*.cmd", "*.ps1")  # 和 .gitattributes 的 eol=crlf 一致（tests/test_release.py 核对）
MAX_REL_PATH = 150               # 包内相对路径上限：加上 C:\Users\<名>\.ticketd\app\versions\<版本>\ 仍在 260 以内
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f\\]')


def wants_crlf(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(name, g) for g in CRLF_GLOBS)


def to_crlf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def for_package(path: str, data: bytes) -> bytes:
    """git 对象里的内容 → 包里（和受管安装里）的内容。"""
    return to_crlf(data) if wants_crlf(path) else data


def windows_problems(paths) -> list:
    """[(路径, 问题)]：Windows 上建不出来或会和别的文件撞上的路径（只看相对路径，正斜杠分隔）。"""
    out, seen = [], {}
    for path in paths:
        why = ""
        for part in path.split("/"):
            if _BAD_CHARS.search(part):
                why = '含 Windows 不允许的字符（< > : " | ? * \\ 或控制字符）'
            elif part.endswith((".", " ")):
                why = "以点或空格结尾"
            elif part.split(".")[0].strip().upper() in _RESERVED:
                why = "用了 CON、NUL、COM1 这类设备名"
            if why:
                break
        if not why and len(path) > MAX_REL_PATH:
            why = "路径超过 %d 个字符" % MAX_REL_PATH
        if not why:
            parts = path.split("/")
            for i in range(1, len(parts) + 1):  # 目录名只差大小写也会撞到一起
                pre = "/".join(parts[:i])
                other = seen.setdefault(pre.lower(), pre)
                if other != pre:
                    why = "和 %s 只差大小写" % other
                    break
        if why:
            out.append((path, why))
    return out
