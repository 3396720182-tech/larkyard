"""直出（openspec direct-gen，用户调研 12-10）。

被管理员在控制台标记为「直出」的人，在飞书里发「/图 …」「/视频 …」「/配音 …」这类带指令的生成请求时，
不经主会话、不开工单、不经 worker 和导演优化器：提示词原样交给控制台网关，结果回在原消息下面。

- 谁：kv KV_ON 为 "1"（控制台心跳响应的 direct，console._remember_direct 写），网关令牌在，发送人是 TICKETD_OWNER。
- 什么消息：parse() 认句首的指令词 + 冒号 / 空白；参数只在提示词首尾认明确的写法，其余文字原样作为 prompt。
- 图、音频同步调网关；视频建任务后由守护进程的 VideoLane 轮询，请求键先落库，重启后接着查、不重复提交。
- 失败原样回给用户，不重试、不改写提示词。
"""
from __future__ import annotations

import base64
import json
import mimetypes
import re
import secrets
import time
from pathlib import Path
from typing import List, Optional

from . import config, db, metrics

KV_ON = "console.direct"
PROMPT_MAX = 2000
IMAGE_MAX_COUNT = 4
REF_MAX_BYTES = 10 * 1024 * 1024
RESPONSE_LIMIT = 1024 * 1024   # 网关只回 JSON（图片、视频是下载地址），1MB 足够
SUBMIT_TIMEOUT = 60   # 建视频任务最多等多久（网关等方舟也是 60 秒）
SUBMIT_GRACE = 90     # 守护进程续提交前至少等这么久：ticket direct 的那次提交这时一定已经结束（成功、失败或被杀）

IMAGE_MODEL, VIDEO_MODEL = "seedream-5.5", "seedance-2.5"   # 用户 12-10 定：视频默认 2.5 · 16:9 · 5 秒 · 480p
AUDIO_MODEL, AUDIO_ALIAS = "doubao-seed-audio-1-5-261128", "seed-audio-1.5"
DEFAULTS = {
    "image": {"model": IMAGE_MODEL, "ratio": "1:1", "count": 1},
    "video": {"model": VIDEO_MODEL, "ratio": "16:9", "duration": 5, "resolution": "480p"},
    "audio": {"model": AUDIO_ALIAS},
}
# 指令词（design D2）。「画」后面必须跟冒号：「画一只猫」太常见，不认
COMMANDS = (
    ("image", ("/生图", "/图", "生成图片", "生图")),
    ("video", ("/生视频", "/视频", "生成视频", "生视频")),
    ("audio", ("/配音", "/音频", "/音效", "/配乐", "生成音频", "配音")),
)
COLON_ONLY = {"image": ("画",)}
IMAGE_SIZES = {"1:1": "2048x2048", "16:9": "2560x1440", "9:16": "1440x2560", "4:3": "2304x1728",
               "3:4": "1728x2304", "21:9": "3024x1296"}
RATIOS = tuple(IMAGE_SIZES)
VIDEO_RES = ("480p", "720p", "1080p")
# 模型写法 → 网关别名（对照网关价目表；只认在架的）
MODELS = {
    "image": (("seedream5.5", "seedream-5.5"), ("seedream5.0pro", "seedream-5.0-pro"),
              ("seedream5.0flash", "seedream-5.0-flash"), ("seedream5.0", "seedream-5.0-lite"),
              ("seedream4.5", "seedream-4.5")),
    "video": (("seedance2.5flash", "seedance-2.5-flash"), ("seedance2.5", "seedance-2.5"),
              ("seedance2.0fast", "seedance-2.0-fast"), ("seedance2.0mini", "seedance-2.0-mini"),
              ("seedance2.0", "seedance-2.0")),
    "audio": (("seedaudio1.5", AUDIO_ALIAS),),
}
# 别名 → 方舟带日期的模型 ID。网关只收带日期的 ID（console/gateway/rules.py MODEL_RE；12-10 真机传别名被拒），
# 和控制台 console/skills/gen-image/lib/models.mjs、console/gateway/prices.py 的 SEED_MODELS 一致
ARK_IDS = {
    "seedream-5.5": "doubao-seedream-5-5-261028", "seedream-5.0-pro": "doubao-seedream-5-0-pro-260628",
    "seedream-5.0-flash": "doubao-seedream-5-0-flash-260915", "seedream-5.0-lite": "doubao-seedream-5-0-260128",
    "seedream-4.5": "doubao-seedream-4-5-251128",
    "seedance-2.5": "doubao-seedance-2-5-260628", "seedance-2.5-flash": "doubao-seedance-2-5-flash-261115",
    "seedance-2.0": "doubao-seedance-2-0-260128", "seedance-2.0-fast": "doubao-seedance-2-0-fast-260128",
    "seedance-2.0-mini": "doubao-seedance-2-0-mini-260615",
    AUDIO_ALIAS: AUDIO_MODEL,
}
LABELS = {"seedream-5.5": "Seedream 5.5", "seedream-5.0-pro": "Seedream 5.0 Pro", "seedream-5.0-flash": "Seedream 5.0 Flash",
          "seedream-5.0-lite": "Seedream 5.0", "seedream-4.5": "Seedream 4.5", "seedance-2.5": "Seedance 2.5",
          "seedance-2.5-flash": "Seedance 2.5 Flash", "seedance-2.0": "Seedance 2.0",
          "seedance-2.0-fast": "Seedance 2.0 Fast", "seedance-2.0-mini": "Seedance 2.0 Mini", AUDIO_ALIAS: "Seed-Audio 1.5"}
ETA = {"image": "约 30 秒", "video": "约 3 分钟", "audio": "约 1 分钟"}

_SEP = r"[\s:：]"
_MODEL_TOKEN = re.compile(r"(?i)^(seed(?:ream|ance|[ -]?audio))[\s-]*(\d+(?:\.\d+)?)(?:[\s-]*(pro|flash|fast|mini|lite))?$")


class GatewayError(Exception):
    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code, self.text = code, text


_WHOLE_FENCE = re.compile(r"\A```[^\n`]*\n(.*?)\n?```\Z", re.S)


def _strip_mention(text: str) -> str:
    """去掉开头的 @；整条消息就是一个代码块时取里面的文字（飞书里粘贴成代码块的消息是 post 的 code_block，
    SDK 转成文字时包一层 ```<语言>\n…\n```，12-10 真机）。提示词中间的代码块不动。和 bridge 的 direct-gen.ts 一致。"""
    t = re.sub(r"^(?:@\S+\s*)+", "", text or "").strip()
    m = _WHOLE_FENCE.match(t)
    if m and "```" not in m.group(1):
        t = m.group(1).strip()
    return t


_ALL_COMMANDS = sorted(((w, kind) for kind, words in COMMANDS for w in words), key=lambda x: -len(x[0]))


def _command(text: str):
    for w, kind in _ALL_COMMANDS:   # 长的先比：「生成视频」不能被「生视频」抢先匹配
        if text.startswith(w):
            rest = text[len(w):]
            if rest and re.match(_SEP, rest):
                return kind, rest
    for kind, words in COLON_ONLY.items():
        for w in words:
            if text.startswith(w) and text[len(w):len(w) + 1] in (":", "："):
                return kind, text[len(w) + 1:]
    return None


def _model_of(kind: str, words: List[str]) -> Optional[tuple]:
    """words 开头的 1～3 个词能不能拼成一个模型名：返回 (别名, 用掉几个词)。"""
    for n in (3, 2, 1):
        if len(words) < n:
            continue
        joined = "".join(words[:n]).lower().replace("-", "").replace(" ", "")
        for spelled, alias in MODELS.get(kind, ()):
            if joined == spelled:
                return alias, n
    return None


def _param(kind: str, word: str):
    """一个词是不是参数：返回 (键, 值) 或 None。"""
    w = word.replace("：", ":")
    if w in RATIOS and kind in ("image", "video"):
        return "ratio", w
    m = re.fullmatch(r"(\d{1,2})\s*(?:秒|s|S)", w)
    if m and kind == "video":
        return "duration", int(m.group(1))
    if w.lower() in VIDEO_RES and kind == "video":
        return "resolution", w.lower()
    m = re.fullmatch(r"(?:[xX×](\d)|(\d)张)", w)
    if m and kind == "image":
        n = int(m.group(1) or m.group(2))
        if 1 <= n <= IMAGE_MAX_COUNT:
            return "count", n
    return None


# 自然说法（用户 12-10：「帮我生成雨夜霓虹街道，一个人撑伞走过的视频」）。整句必须是这个形状：
#   [帮我|给我|请]? (生成|做|画|来) [一个|一张|一段|一条|个|张|段|条]? <内容> 的 (视频|图|图片|照片|音频|配乐|音效)[。！!]?
# 只在句首指令没认出来时才看；结尾必须正好是「的视频」这类词（「视频脚本」「视频的分镜」不认）；问句、内容里带
# 「脚本 / 方案 / 分镜 / 提示词 / 文案」的都不认。和 bridge 的 direct-gen.ts 一致
_NATURAL = re.compile(
    r"^(?:帮我|给我|请)?(?:生成|做|画|来)(?:一个|一张|一段|一条|个|张|段|条)?(?P<body>.+?)的"
    r"(?P<what>视频|短片|图片|图|照片|海报|音频|配乐|音效)[。！!]?$")
_NATURAL_KIND = {"视频": "video", "短片": "video", "图片": "image", "图": "image", "照片": "image", "海报": "image",
                 "音频": "audio", "配乐": "audio", "音效": "audio"}
_NATURAL_NOT = re.compile(r"脚本|方案|分镜|提示词|文案|大纲|剧本|稿|[?？]")


def _natural(text: str) -> Optional[tuple]:
    if _NATURAL_NOT.search(text) or "\n" in text:
        return None
    m = _NATURAL.match(text)
    if not m:
        return None
    body = m.group("body").strip()
    if not body or body in ("个", "张", "段", "条"):
        return None
    return _NATURAL_KIND[m.group("what")], " " + body


def parse(text: str) -> Optional[dict]:
    """一条消息是不是直出请求：是就返回 {kind, prompt, model, ...参数}，不是返回 None。
    先认句首的指令（/图 /视频 …）；认不出时才看自然说法（「帮我生成……的视频」），自然说法的条件更严。"""
    t = _strip_mention(text)
    hit = _command(t) or _natural(t)
    if not hit:
        return None
    kind, rest = hit
    rest = re.sub(r"^[\s:：]+", "", rest)   # 指令后面的分隔符（空白 / 冒号）不进提示词
    out = dict(DEFAULTS[kind], kind=kind)
    words = rest.strip().split()
    # 开头：模型、参数
    while words:
        m = _model_of(kind, words)
        if m:
            out["model"] = m[0]
            words = words[m[1]:]
            continue
        p = _param(kind, words[0])
        if p:
            out[p[0]] = p[1]
            words = words[1:]
            continue
        break
    # 结尾：只认参数（模型名写在结尾的少，也容易和提示词混）
    while words:
        p = _param(kind, words[-1])
        if not p:
            break
        out[p[0]] = p[1]
        words = words[:-1]
    if not words:
        return None
    # 拿掉的只是首尾的参数词；中间原样（保留原来的空白）
    body = rest.strip()
    head = rest.strip().split()
    drop_head = len(head) - len(words) - _tail_count(head, words)
    for w in head[:drop_head]:
        body = body[len(w):].lstrip()
    for w in reversed(head[len(head) - _tail_count(head, words):]):
        body = body[:len(body) - len(w)].rstrip()
    if len(body) > PROMPT_MAX:
        return None
    out["prompt"] = body
    return out


def _tail_count(head: List[str], words: List[str]) -> int:
    for i in range(len(head) - len(words) + 1):
        if head[i:i + len(words)] == words:
            return len(head) - i - len(words)
    return 0


def summary(req: dict) -> str:
    parts = [LABELS.get(req["model"], req["model"])]
    if req["kind"] == "image":
        parts += [req["ratio"], "%d 张" % req["count"]]
    elif req["kind"] == "video":
        parts += [req["ratio"], "%d 秒" % req["duration"], req["resolution"]]
    return " · ".join(parts)


# ---------- 请求体（和 gen-image 的 raw / buildVideoBody / buildAudioBody 写法一致） ----------
def image_body(req: dict, refs: List[str]) -> dict:
    body = {"model": ARK_IDS[req["model"]], "prompt": req["prompt"], "size": IMAGE_SIZES[req["ratio"]],
            "response_format": "url", "watermark": False}
    if req["count"] > 1:
        body["sequential_image_generation"] = "auto"
        body["sequential_image_generation_options"] = {"max_images": req["count"]}
        body["max_images"] = req["count"]
    if refs:
        body["image"] = list(refs)
    return body


def video_body(req: dict, first_frame: Optional[str]) -> dict:
    content = [{"type": "text", "text": req["prompt"]}]
    ratio = req["ratio"]
    if first_frame:
        content.append({"type": "image_url", "image_url": {"url": first_frame}, "role": "first_frame"})
        if req["model"].startswith("seedance-2.5"):
            ratio = "adaptive"   # 2.5 系列带首帧只收 adaptive（画幅跟首帧）
    return {"model": ARK_IDS[req["model"]], "content": content, "resolution": req["resolution"], "ratio": ratio,
            "duration": req["duration"], "generate_audio": False, "watermark": False,
            "return_last_frame": True}   # 尾帧当视频消息的封面（飞书的视频消息必须带封面）


def audio_body(req: dict, video: Optional[str]) -> dict:
    content = [{"type": "text", "text": req["prompt"]}]
    if video:
        content.append({"type": "video_url", "video_url": {"url": video}, "role": "reference_video"})
    return {"model": AUDIO_MODEL, "content": content, "output_format": "mp3", "watermark": False}


# ---------- 网关 ----------
def _gateway() -> Optional[tuple]:
    """(网关地址, 网关令牌)；没入网、没领到返回 None。令牌在控制台目录里，worker 读不到。"""
    from . import gateway
    try:
        have = gateway.load()
    except OSError:
        return None
    if not have:
        return None
    return have["base_url"].rstrip("/"), have["gateway_token"]


def _request(method: str, url: str, token: str, body=None, idem: Optional[str] = None, timeout: float = 180) -> dict:
    from . import console
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if idem:
        headers["Idempotency-Key"] = idem
    try:
        status, _, raw = console._transport(method, url, headers, data, timeout, RESPONSE_LIMIT)
    except console.ConsoleError as e:
        raise GatewayError(e.code, e.text())
    try:
        out = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        raise GatewayError("BadResponse", "网关返回的不是 JSON（HTTP %d）" % status)
    if status >= 400:
        err = out.get("error") if isinstance(out, dict) else None
        if isinstance(err, dict):
            raise GatewayError(str(err.get("code") or status), str(err.get("message") or "HTTP %d" % status))
        raise GatewayError(str(status), "网关返回 HTTP %d" % status)
    return out if isinstance(out, dict) else {}


def _download(url: str, dest: Path) -> Path:
    import urllib.request
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=120) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    return dest


def _data_uri(path: str) -> Optional[str]:
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size > REF_MAX_BYTES:
            return None
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        return "data:%s;base64,%s" % (mime, base64.b64encode(p.read_bytes()).decode("ascii"))
    except OSError:
        return None


def workdir() -> Path:
    return config.home() / "direct"


def _safe(message_id: str) -> str:
    """消息号当目录名：只留字母数字和 _-（飞书的 om_… 本来就是），别的字符去掉，免得拼出 ../。"""
    return re.sub(r"[^A-Za-z0-9_-]", "", message_id)[:80] or "msg"


# ---------- 接 / 跑 ----------
def accept(con, *, message_id: str, chat_id: str, sender: str, text: str, resources: List[str] = ()) -> Optional[dict]:
    """接不接这条消息：接就落一行 direct_jobs 并返回它（dict），不接返回 None（什么都不写）。"""
    if metrics.kv_get(con, KV_ON) != "1":
        return None
    owner = config.owner()
    if not owner or sender != owner:
        return None
    req = parse(text)
    if req is None or _gateway() is None:
        return None
    images = [r for r in resources if (mimetypes.guess_type(r)[0] or "").startswith("image/")]
    videos = [r for r in resources if (mimetypes.guess_type(r)[0] or "").startswith("video/")]
    req["refs"] = images[:4]
    req["video_ref"] = videos[0] if videos else None
    with db.tx(con):   # BEGIN IMMEDIATE：查和写之间别的进程插不进来（迁移规则不许 UNIQUE，见 db.STEPS）
        if con.execute("SELECT 1 FROM direct_jobs WHERE message_id=?", (message_id,)).fetchone():
            return None   # 同一条消息只直出一次
        con.execute("INSERT INTO direct_jobs(message_id, chat_id, kind, model, params_json, prompt, status, created_at)"
                    " VALUES(?,?,?,?,?,?,'new',?)",
                    (message_id, chat_id, req["kind"], req["model"], json.dumps(req, ensure_ascii=False),
                     req["prompt"], db.now()))
    return _job(con, message_id)


def _job(con, message_id: str) -> dict:
    r = con.execute("SELECT * FROM direct_jobs WHERE message_id=?", (message_id,)).fetchone()
    return dict(r) if r else {}


def _say(con, job: dict, text: str, media: Optional[dict] = None) -> None:
    con.execute("INSERT INTO outbox(ticket_id, reply_to, text, media_json, created_at) VALUES(?,?,?,?,?)",
                (metrics.SYSTEM_TICKET, job["message_id"], text,
                 json.dumps(media, ensure_ascii=False) if media else None, db.now()))


def _finish(con, job: dict, status: str, error: Optional[str] = None) -> bool:
    """收尾；已经收过尾（done / failed）的不再改，返回 False。bridge 调起的 ticket direct 和守护进程的 VideoLane
    可能同时碰同一行（12-11 真机：一边判了失败、另一边又拿到任务号），以先收尾的为准。"""
    cur = con.execute("UPDATE direct_jobs SET status=?, error=?, finished_at=? WHERE id=? AND status NOT IN ('done','failed')",
                      (status, error, db.now(), job["id"]))
    if not cur.rowcount:
        return False
    metrics.record(con, metrics.SYSTEM_TICKET, "direct", "%s %s" % (job["kind"], status), code=job["kind"],
                   seconds=db.now() - job["created_at"])
    return True


def _fail(con, job: dict, e: Exception) -> None:
    text = e.text if isinstance(e, GatewayError) else str(e)
    with db.tx(con):
        if _finish(con, job, "failed", text[:500]):
            _say(con, job, "直出失败：%s" % text)


def _set_running(con, job: dict, task_id: str) -> None:
    """拿到任务号：只从 submitting 改成 running（已经收尾的不动）。"""
    con.execute("UPDATE direct_jobs SET status='running', task_id=? WHERE id=? AND status='submitting'",
                (task_id, job["id"]))


def run(con, job: dict) -> None:
    """跑一个刚接下的直出请求。图、音频同步等结果；视频建好任务就返回，由 VideoLane 接着查。"""
    req = json.loads(job["params_json"])
    gw = _gateway()
    if gw is None:
        _fail(con, job, GatewayError("NoGateway", "这台电脑还没领到网关令牌，稍后再试"))
        return
    base, token = gw
    head = "%s 直出：%s，%s" % ({"image": "🎨", "video": "🎬", "audio": "🎵"}[req["kind"]], summary(req), ETA[req["kind"]])
    with db.tx(con):
        _say(con, job, head)
    out_dir = workdir() / _safe(job["message_id"])
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        if req["kind"] == "image":
            refs = [u for u in (_data_uri(p) for p in req.get("refs") or []) if u]
            data = _request("POST", base + "/images/generations", token, image_body(req, refs))
            urls = [d.get("url") for d in data.get("data") or [] if isinstance(d, dict) and d.get("url")]
            if not urls:
                raise GatewayError("NoResult", "网关成功返回但没有图片")
            files = [_download(u, out_dir / ("图-%d.png" % (i + 1))) for i, u in enumerate(urls)]
            with db.tx(con):
                for f in files:
                    _say(con, job, "", {"image": str(f)})
                _finish(con, job, "done")
        elif req["kind"] == "audio":
            video = req.get("video_ref")
            data = _request("POST", base + "/contents/generations", token,
                            audio_body(req, _data_uri(video) if video else None))
            audios = ((data.get("content") or {}).get("audios") or []) if isinstance(data, dict) else []
            urls = [a.get("url") for a in audios if isinstance(a, dict) and a.get("url")]
            if not urls:
                raise GatewayError("NoResult", "网关成功返回但没有音频")
            files = [_download(u, out_dir / ("音频-%d.mp3" % (i + 1))) for i, u in enumerate(urls)]
            with db.tx(con):
                for f in files:
                    _say(con, job, "", {"file": str(f)})
                _finish(con, job, "done")
        else:
            refs = req.get("refs") or []
            first = _data_uri(refs[0]) if refs else None
            idem = "direct-" + secrets.token_hex(12)
            with db.tx(con):   # 请求键先落库：提交途中守护进程被杀，下次用同一个键续提交，网关不重复记账
                con.execute("UPDATE direct_jobs SET status='submitting', idem=? WHERE id=?", (idem, job["id"]))
            data = _request("POST", base + "/contents/generations/tasks", token, video_body(req, first), idem=idem,
                            timeout=SUBMIT_TIMEOUT)
            if not data.get("id"):
                raise GatewayError("NoResult", "网关成功返回但没有任务号")
            with db.tx(con):
                _set_running(con, job, data["id"])
    except Exception as e:  # noqa: BLE001  任何失败都原样告诉用户，不重试
        _fail(con, job, e)


class VideoLane:
    """守护进程主循环里查直出的视频任务：10 秒起，每次 ×1.3、最多 30 秒（和 gen-image 一样）。"""
    FIRST, CAP = 10.0, 30.0
    TIMEOUT = 2 * 3600   # 网关给视频任务的执行上限

    def __init__(self, clock=time.time):
        self.clock = clock
        self.next_at: dict = {}
        self.gap: dict = {}

    def tick(self, con) -> None:
        rows = con.execute("SELECT * FROM direct_jobs WHERE kind='video' AND status IN ('running','submitting')"
                           " ORDER BY id").fetchall()
        if not rows:
            return
        gw = _gateway()
        if gw is None:
            return
        base, token = gw
        now = self.clock()
        for r in rows:
            job = dict(r)
            if now < self.next_at.get(job["id"], 0):
                continue
            g = self.gap.get(job["id"], self.FIRST)
            self.gap[job["id"]] = min(self.CAP, g * 1.3)
            self.next_at[job["id"]] = now + g
            try:
                self._one(con, base, token, job)
            except Exception as e:  # noqa: BLE001
                _fail(con, job, e)

    def _one(self, con, base, token, job) -> None:
        if job["status"] == "submitting":
            # 续提交只接手「提交方已经没了」的行：ticket direct 自己的提交最多等 SUBMIT_TIMEOUT 秒，没到就别碰——
            # 网关对同一个键的并发提交回 409「还在提交中」，12-11 真机就是这样给用户发了一句假的「直出失败」
            if self.clock() - job["created_at"] < SUBMIT_GRACE:
                return
            req = json.loads(job["params_json"])
            refs = req.get("refs") or []
            data = _request("POST", base + "/contents/generations/tasks", token,
                            video_body(req, _data_uri(refs[0]) if refs else None), idem=job["idem"],
                            timeout=SUBMIT_TIMEOUT)
            if not data.get("id"):
                raise GatewayError("NoResult", "网关成功返回但没有任务号")
            with db.tx(con):
                _set_running(con, job, data["id"])
            return
        data = _request("GET", base + "/contents/generations/tasks/" + job["task_id"], token, timeout=30)
        st = data.get("status")
        if st == "succeeded":
            url = (data.get("content") or {}).get("video_url")
            if not url:
                raise GatewayError("NoResult", "任务成功但没有视频地址")
            out = workdir() / _safe(job["message_id"])
            out.mkdir(parents=True, exist_ok=True)
            f = _download(url, out / "视频.mp4")
            cover = (data.get("content") or {}).get("last_frame_url")
            if cover:
                try:   # 封面：和视频同名的图（outbox.find_cover 认这个），下载失败只是退成文件消息
                    _download(cover, out / "视频.jpeg")
                except Exception:  # noqa: BLE001
                    pass
            with db.tx(con):
                _say(con, job, "🎬 视频好了（%s）" % summary(json.loads(job["params_json"])), {"video": str(f), "direct": 1})
                _finish(con, job, "done")
        elif st in ("failed", "expired", "cancelled"):
            err = data.get("error") or {}
            raise GatewayError(str(err.get("code") or st), str(err.get("message") or "视频任务%s" % st))
        elif self.clock() - job["created_at"] > self.TIMEOUT:
            raise GatewayError("Timeout", "视频任务超过 2 小时还没生成完")
