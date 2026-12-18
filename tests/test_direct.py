"""直出（openspec direct-gen，用户调研 12-10）：被管理员标记的人，带指令的生成请求不经主会话 / worker / 优化器，
提示词原样交给网关，结果回到聊天里。"""
from __future__ import annotations

import json
import os
import time
from unittest import mock

from helpers import TicketdTestCase

from ticketd import direct


def P(text):
    return direct.parse(text)


class ParseTest(TicketdTestCase):
    def test_commands(self):
        for text, kind in (("/图 一只猫", "image"), ("/生图：一只猫", "image"), ("生图 一只猫", "image"),
                           ("生成图片: 一只猫", "image"), ("画：一只猫", "image"),
                           ("/视频 雨夜街道", "video"), ("生视频：雨夜街道", "video"), ("生成视频 雨夜街道", "video"),
                           ("/配音 欢快的配乐", "audio"), ("生成音频：雨声", "audio"), ("/音效 雷声", "audio"),
                           ("/配乐 钢琴", "audio"), ("配音：旁白", "audio"), ("/音频 鸟叫", "audio")):
            r = P(text)
            self.assertIsNotNone(r, text)
            self.assertEqual(r["kind"], kind, text)

    def test_not_commands(self):
        for text in ("画一只猫", "帮我看看这张图哪里不对", "生图", "/图", "/图   ", "图：一只猫", "我想生图 一只猫",
                     "生图片 一只猫", "/视频没空格", "", "   "):
            self.assertIsNone(P(text), text)

    def test_whole_message_in_a_code_block(self):
        """飞书里粘贴成代码块的消息（post 的 code_block），SDK 转成文字时包一层 ```<语言>\n…\n```（12-10 真机）。"""
        raw = "```PLAIN_TEXT\n/图 一只橘猫趴在窗台上，逆光，35mm 胶片质感\n\n```"
        r = P(raw)
        self.assertIsNotNone(r)
        self.assertEqual((r["kind"], r["prompt"]), ("image", "一只橘猫趴在窗台上，逆光，35mm 胶片质感"))
        self.assertEqual(P("```\n/视频 雨夜霓虹街道，一个人撑伞走过\n```")["prompt"], "雨夜霓虹街道，一个人撑伞走过")
        self.assertEqual(P("\n```PLAIN_TEXT\n/配音 雨声\n```\n")["kind"], "audio")   # SDK 会在前后加换行
        self.assertEqual(P("@机器人 ```PLAIN_TEXT\n/图 猫\n```")["prompt"], "猫")

    def test_code_block_inside_prompt_is_kept(self):
        r = P("/图 一张海报，上面写着：\n```\nHELLO\n```")
        self.assertEqual(r["prompt"], "一张海报，上面写着：\n```\nHELLO\n```")

    def test_code_block_without_command_is_not_direct(self):
        self.assertIsNone(P("```python\nprint(1)\n```"))
        self.assertIsNone(P("```PLAIN_TEXT\n帮我看看这段\n```"))

    def test_natural_requests(self):
        """自然说法（用户 12-10：「帮我生成雨夜霓虹街道，一个人撑伞走过的视频」）：开头是请求动词、结尾是「的视频 / 的图」，
        中间原样当提示词。条件比句首指令严，拿不准的都不认，不干扰指令的判定。"""
        for text, kind, prompt in (
            ("帮我生成雨夜霓虹街道，一个人撑伞走过的视频", "video", "雨夜霓虹街道，一个人撑伞走过"),
            ("生成一个雨夜霓虹街道的视频", "video", "雨夜霓虹街道"),
            ("帮我生成一张橘猫趴在窗台上的图", "image", "橘猫趴在窗台上"),
            ("给我生成一只逆光橘猫的图片", "image", "一只逆光橘猫"),
            ("帮我生成一段雨声的音频", "audio", "雨声"),
            ("帮我做一个产品开箱的视频。", "video", "产品开箱"),
        ):
            r = P(text)
            self.assertIsNotNone(r, text)
            self.assertEqual((r["kind"], r["prompt"]), (kind, prompt), text)

    def test_natural_requests_that_are_not_direct(self):
        for text in (
            "帮我生成一份视频脚本",          # 要的是文字
            "帮我生成雨夜街道的视频脚本",
            "帮我生成一个视频的分镜",
            "帮我生成生图的提示词",
            "帮我生成一个视频方案",
            "怎么生成雨夜街道的视频",          # 提问
            "能不能帮我生成雨夜街道的视频？",
            "帮我生成雨夜街道的视频？",
            "帮我看看这个视频",              # 不是请求动词
            "雨夜街道的视频",                # 没有请求动词
            "帮我生成的视频",                # 中间没有内容
            "帮我生成视频",
            "我昨天帮他生成了一个视频",
        ):
            self.assertIsNone(P(text), text)

    def test_commands_unchanged_by_natural_path(self):
        self.assertEqual(P("/视频 帮我生成一份脚本的视频")["prompt"], "帮我生成一份脚本的视频")   # 指令优先，内容原样
        self.assertEqual(P("生成视频：雨夜")["prompt"], "雨夜")

    def test_separator_not_in_prompt(self):
        for t in ("/视频：雨夜", "/视频: 雨夜", "生成视频：雨夜", "生图: 雨夜", "/图\t雨夜", "画：雨夜"):
            self.assertEqual(P(t)["prompt"], "雨夜", t)

    def test_leading_mention_is_stripped(self):
        self.assertEqual(P("@机器人 /图 一只猫")["prompt"], "一只猫")

    def test_prompt_kept_verbatim(self):
        r = P("/图 一只橘猫，趴在窗台上，逆光，35mm 胶片质感")
        self.assertEqual(r["prompt"], "一只橘猫，趴在窗台上，逆光，35mm 胶片质感")

    def test_params_at_head_and_tail(self):
        r = P("/视频 seedance 2.0 9:16 8秒 1080p 雨夜霓虹街道，一个人撑伞走过")
        self.assertEqual((r["model"], r["ratio"], r["duration"], r["resolution"]),
                         ("seedance-2.0", "9:16", 8, "1080p"))
        self.assertEqual(r["prompt"], "雨夜霓虹街道，一个人撑伞走过")
        r = P("/视频 雨夜霓虹街道，一个人撑伞走过 16：9 5s")
        self.assertEqual((r["ratio"], r["duration"]), ("16:9", 5))
        self.assertEqual(r["prompt"], "雨夜霓虹街道，一个人撑伞走过")

    def test_params_in_the_middle_stay_in_prompt(self):
        r = P("/图 一张 16:9 的老电视机特写，屏幕上写着 5秒")
        self.assertEqual(r["ratio"], "1:1")
        self.assertEqual(r["prompt"], "一张 16:9 的老电视机特写，屏幕上写着 5秒")

    def test_defaults(self):
        self.assertEqual({k: P("/图 猫")[k] for k in ("model", "ratio", "count")},
                         {"model": "seedream-5.5", "ratio": "1:1", "count": 1})
        self.assertEqual({k: P("/视频 猫")[k] for k in ("model", "ratio", "duration", "resolution")},
                         {"model": "seedance-2.5", "ratio": "16:9", "duration": 5, "resolution": "480p"})
        self.assertEqual(P("/配音 猫")["model"], "seed-audio-1.5")

    def test_model_spellings(self):
        for text, model in (("/图 Seedream5.0 猫", "seedream-5.0-lite"), ("/图 seedream-5.5 猫", "seedream-5.5"),
                            ("/视频 Seedance 2.0 fast 猫", "seedance-2.0-fast"), ("/视频 SEEDANCE-2.5 猫", "seedance-2.5"),
                            ("/视频 seedance 2.5 flash 猫", "seedance-2.5-flash")):
            self.assertEqual(P(text)["model"], model, text)

    def test_image_count(self):
        self.assertEqual(P("/图 猫 x4")["count"], 4)
        self.assertEqual(P("/图 4张 猫")["count"], 4)
        self.assertEqual(P("/图 猫 x9")["count"], 1)   # 超过上限不认，留在提示词里
        self.assertEqual(P("/图 猫 x9")["prompt"], "猫 x9")

    def test_wrong_kind_params_stay(self):
        r = P("/图 猫 1080p")   # 图没有分辨率这个参数
        self.assertEqual(r["prompt"], "猫 1080p")

    def test_only_params_is_not_a_request(self):
        self.assertIsNone(P("/视频 16:9 5秒"))

    def test_summary_line(self):
        self.assertEqual(direct.summary(P("/视频 猫")), "Seedance 2.5 · 16:9 · 5 秒 · 480p")
        self.assertEqual(direct.summary(P("/图 猫 x2")), "Seedream 5.5 · 1:1 · 2 张")


# 网关只收带日期的模型 ID（console/gateway/rules.py 的 MODEL_RE；12-10 真机：传别名被拒「要写带日期的模型名」）
GATEWAY_MODEL_RE = r"^doubao-[a-z0-9]+(?:-[a-z0-9]+){0,8}-[0-9]{6}(?:[0-9]{2})?$"


class BodyTest(TicketdTestCase):
    def test_every_model_alias_maps_to_a_dated_id(self):
        aliases = {a for pairs in direct.MODELS.values() for _, a in pairs} | {v["model"] for v in direct.DEFAULTS.values()}
        for a in sorted(aliases):
            self.assertRegex(direct.ARK_IDS[a], GATEWAY_MODEL_RE, a)

    def test_bodies_use_dated_ids(self):
        self.assertRegex(direct.image_body(P("/图 猫"), refs=[])["model"], GATEWAY_MODEL_RE)
        self.assertRegex(direct.video_body(P("/视频 猫"), first_frame=None)["model"], GATEWAY_MODEL_RE)
        self.assertRegex(direct.audio_body(P("/配音 猫"), video=None)["model"], GATEWAY_MODEL_RE)
        self.assertEqual(direct.video_body(P("/视频 猫"), first_frame=None)["model"], "doubao-seedance-2-5-260628")

    def test_image_body(self):
        b = direct.image_body(P("/图 9:16 猫"), refs=[])
        self.assertEqual(b["model"], "doubao-seedream-5-5-261028")
        self.assertEqual(b["prompt"], "猫")
        self.assertEqual(b["size"], direct.IMAGE_SIZES["9:16"])
        self.assertNotIn("image", b)
        b = direct.image_body(P("/图 猫"), refs=["data:image/png;base64,AAAA", "data:image/png;base64,BBBB"])
        self.assertEqual(b["image"], ["data:image/png;base64,AAAA", "data:image/png;base64,BBBB"])

    def test_video_body_text_only(self):
        b = direct.video_body(P("/视频 猫"), first_frame=None)
        self.assertEqual(b["content"], [{"type": "text", "text": "猫"}])
        self.assertEqual((b["model"], b["ratio"], b["duration"], b["resolution"]),
                         ("doubao-seedance-2-5-260628", "16:9", 5, "480p"))
        self.assertIs(b["generate_audio"], False)   # Seedance 2.x 默认带声音，要显式关

    def test_video_body_first_frame_on_25_uses_adaptive(self):
        b = direct.video_body(P("/视频 猫"), first_frame="data:image/png;base64,AAAA")
        self.assertEqual(b["content"][1], {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"},
                                           "role": "first_frame"})
        self.assertEqual(b["ratio"], "adaptive")   # 2.5 带首帧只收 adaptive
        b = direct.video_body(P("/视频 seedance 2.0 猫"), first_frame="data:image/png;base64,AAAA")
        self.assertEqual(b["ratio"], "16:9")

    def test_audio_body(self):
        b = direct.audio_body(P("/配音 雨声"), video=None)
        self.assertEqual(b["content"], [{"type": "text", "text": "雨声"}])
        self.assertEqual(b["model"], direct.AUDIO_MODEL)
        b = direct.audio_body(P("/配音 旁白"), video="https://x/v.mp4")
        self.assertEqual(b["content"][1]["role"], "reference_video")


class AcceptTest(TicketdTestCase):
    """接不接：直出开着、令牌在、发送人是主人、是指令。"""

    def setUp(self):
        super().setUp()
        os.environ["TICKETD_OWNER"] = "ou_owner"
        from ticketd import metrics
        metrics.kv_set(self.con, direct.KV_ON, "1")
        p = mock.patch.object(direct, "_gateway", lambda: ("https://gw.example/api/v3", "lyg_" + "a" * 30))
        p.start()
        self.addCleanup(p.stop)

    def accept(self, text="/图 猫", sender="ou_owner", message="om_1"):
        return direct.accept(self.con, message_id=message, chat_id="oc_1", sender=sender, text=text)

    def test_accepts(self):
        self.assertIsNotNone(self.accept())

    def test_refuses(self):
        from ticketd import metrics
        self.assertIsNone(self.accept(sender="ou_other"))
        self.assertIsNone(self.accept(text="帮我看看"))
        metrics.kv_set(self.con, direct.KV_ON, "0")
        self.assertIsNone(self.accept())

    def test_no_gateway(self):
        with mock.patch.object(direct, "_gateway", lambda: None):
            self.assertIsNone(self.accept())

    def test_same_message_once(self):
        self.assertIsNotNone(self.accept(message="om_9"))
        self.assertIsNone(self.accept(message="om_9"))


class HeartbeatFlagTest(TicketdTestCase):
    def test_flag_from_response(self):
        from ticketd import console, metrics
        console._remember_direct(self.con, {"ok": True, "direct": True})
        self.assertEqual(metrics.kv_get(self.con, direct.KV_ON), "1")
        console._remember_direct(self.con, {"ok": True, "direct": False})
        self.assertEqual(metrics.kv_get(self.con, direct.KV_ON), "0")
        console._remember_direct(self.con, {"ok": True})   # 旧控制台
        self.assertEqual(metrics.kv_get(self.con, direct.KV_ON), "0")
        console._remember_direct(self.con, {"ok": True, "direct": "yes"})   # 形状不对
        self.assertEqual(metrics.kv_get(self.con, direct.KV_ON), "0")


class FakeGateway:
    """假网关：记下收到的请求，按路径给结果。"""

    def __init__(self):
        self.calls = []
        self.video_polls = 0
        self.fail = None

    def __call__(self, method, url, token, body=None, idem=None, timeout=None):
        self.calls.append({"method": method, "url": url, "body": body, "idem": idem})
        if self.fail:
            raise direct.GatewayError(self.fail[0], self.fail[1])
        import re as _re
        if isinstance(body, dict) and "model" in body and not _re.fullmatch(GATEWAY_MODEL_RE, body["model"]):
            raise direct.GatewayError("GatewayRequestRejected", "model：要写带日期的模型名（不收 ep- 接入点）")
        if url.endswith("/images/generations"):
            n = body.get("max_images", 1) if body.get("sequential_image_generation") == "auto" else 1
            return {"data": [{"url": "https://cdn/x%d.png" % i} for i in range(n)]}
        if url.endswith("/contents/generations/tasks"):
            return {"id": "cgt-1"}
        if "/contents/generations/tasks/" in url:
            self.video_polls += 1
            if self.video_polls < 2:
                return {"id": "cgt-1", "status": "running"}
            return {"id": "cgt-1", "status": "succeeded", "content": {"video_url": "https://cdn/v.mp4",
                                                                      "last_frame_url": "https://cdn/v-last.jpeg"}}
        if url.endswith("/contents/generations"):
            return {"content": {"audios": [{"url": "https://cdn/a.mp3"}]}}
        raise AssertionError(url)


class RunTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        os.environ["TICKETD_OWNER"] = "ou_owner"
        from ticketd import metrics
        metrics.kv_set(self.con, direct.KV_ON, "1")
        self.gw = FakeGateway()
        for p in (mock.patch.object(direct, "_gateway", lambda: ("https://gw.example/api/v3", "lyg_" + "a" * 30)),
                  mock.patch.object(direct, "_request", self.gw),
                  mock.patch.object(direct, "_download", lambda url, dest: dest.write_bytes(b"x") or dest)):
            p.start()
            self.addCleanup(p.stop)

    def outbox(self):
        return self.con.execute("SELECT text, media_json AS media, reply_to FROM outbox ORDER BY id").fetchall()

    def job(self, mid):
        return self.con.execute("SELECT * FROM direct_jobs WHERE message_id=?", (mid,)).fetchone()

    def test_image_round_trip(self):
        j = direct.accept(self.con, message_id="om_1", chat_id="oc_1", sender="ou_owner", text="/图 猫 x2")
        direct.run(self.con, j)
        rows = self.outbox()
        self.assertIn("Seedream 5.5 · 1:1 · 2 张", rows[0]["text"])
        self.assertEqual(sum(1 for r in rows if r["media"] and "image" in r["media"]), 2)
        self.assertTrue(all(r["reply_to"] == "om_1" for r in rows))
        self.assertEqual(self.job("om_1")["status"], "done")
        self.assertEqual(self.gw.calls[0]["body"]["prompt"], "猫")

    def test_video_submit_then_poll(self):
        j = direct.accept(self.con, message_id="om_2", chat_id="oc_1", sender="ou_owner", text="/视频 雨夜街道")
        direct.run(self.con, j)
        self.assertEqual(self.job("om_2")["status"], "running")
        self.assertIn("约 3 分钟", self.outbox()[0]["text"])
        idem = self.gw.calls[0]["idem"]
        self.assertRegex(idem, r"^[A-Za-z0-9-]{16,64}$")
        now = [10 ** 9]
        lane = direct.VideoLane(clock=lambda: now[0])
        lane.tick(self.con)
        self.assertEqual(self.job("om_2")["status"], "running")
        lane.tick(self.con)   # 退避间隔没到：不去查
        self.assertEqual(self.gw.video_polls, 1)
        now[0] += 11
        lane.tick(self.con)
        self.assertEqual(self.job("om_2")["status"], "done")
        self.assertTrue(any(r["media"] and "video" in r["media"] for r in self.outbox()))
        self.assertEqual(sum(1 for c in self.gw.calls if c["url"].endswith("/tasks")), 1)   # 只提交一次
        self.assertIs(self.gw.calls[0]["body"]["return_last_frame"], True)
        self.assertTrue((direct.workdir() / "om_2" / "视频.jpeg").exists())   # 尾帧当封面，和视频同名

    def test_video_resumes_after_restart(self):
        j = direct.accept(self.con, message_id="om_3", chat_id="oc_1", sender="ou_owner", text="/视频 雨夜街道")
        direct.run(self.con, j)
        for _ in range(3):
            direct.VideoLane(clock=lambda: 10 ** 9).tick(self.con)   # 每次都是新起的守护进程
        self.assertEqual(self.job("om_3")["status"], "done")
        self.assertEqual(sum(1 for c in self.gw.calls if c["url"].endswith("/tasks")), 1)

    def submitting(self, mid):
        """ticket direct 已把请求键落库、还没拿到任务号（正在提交，或者提交途中被杀）。"""
        j = direct.accept(self.con, message_id=mid, chat_id="oc_1", sender="ou_owner", text="/视频 雨夜街道")
        self.con.execute("UPDATE direct_jobs SET status='submitting', idem='direct-aaaaaaaaaaaaaaaaaaaaaaaa' WHERE id=?",
                         (j["id"],))
        return j

    def test_lane_leaves_a_fresh_submit_alone(self):
        # 12-11 真机：守护进程在 ticket direct 提交途中又用同一个键提交，网关回 409，用户收到假的「直出失败」
        j = self.submitting("om_6")
        direct.VideoLane(clock=lambda: j["created_at"] + 5).tick(self.con)
        self.assertEqual(self.gw.calls, [])
        self.assertEqual(self.job("om_6")["status"], "submitting")
        self.assertEqual(self.outbox(), [])

    def test_lane_resumes_an_abandoned_submit(self):
        j = self.submitting("om_7")
        direct.VideoLane(clock=lambda: j["created_at"] + direct.SUBMIT_GRACE + 1).tick(self.con)
        self.assertEqual(self.gw.calls[0]["idem"], "direct-aaaaaaaaaaaaaaaaaaaaaaaa")   # 同一个键续提交
        self.assertEqual(self.job("om_7")["status"], "running")

    def test_late_task_id_does_not_revive_a_failed_job(self):
        j = self.submitting("om_8")
        direct._fail(self.con, j, direct.GatewayError("GatewayConflict", "x"))
        with self.con:
            direct._set_running(self.con, j, "cgt-late")
        self.assertEqual(self.job("om_8")["status"], "failed")
        direct._fail(self.con, j, direct.GatewayError("Other", "y"))   # 第二次失败不再发一句
        self.assertEqual(sum(1 for r in self.outbox() if r["text"].startswith("直出失败")), 1)

    def test_audio(self):
        j = direct.accept(self.con, message_id="om_4", chat_id="oc_1", sender="ou_owner", text="/配音 雨声")
        direct.run(self.con, j)
        self.assertEqual(self.job("om_4")["status"], "done")
        self.assertTrue(any(r["media"] for r in self.outbox()))

    def test_gateway_error_is_reported_verbatim_without_retry(self):
        self.gw.fail = ("GatewayQuotaExceeded", "本月积分已用完（剩 0 / 2000）")
        j = direct.accept(self.con, message_id="om_5", chat_id="oc_1", sender="ou_owner", text="/图 猫")
        direct.run(self.con, j)
        self.assertEqual(len(self.gw.calls), 1)
        self.assertIn("本月积分已用完（剩 0 / 2000）", self.outbox()[-1]["text"])
        self.assertEqual(self.job("om_5")["status"], "failed")


class SendTest(TicketdTestCase):
    """直出结果经真的发件箱 + 假 lark-cli 发出（12-11 真机：5.3MB 的图被 lark-cli 的 5MB 限制拒，行直接 dead、用户只看到回执）。"""

    def setUp(self):
        super().setUp()
        from ticketd import metrics, outbox
        self.outbox, self.metrics = outbox, metrics
        self.dir = direct.workdir() / "om_1"
        self.dir.mkdir(parents=True)

    def sent(self):
        p = self.tmp / "lark.log"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def enqueue(self, media):
        self.con.execute("INSERT INTO outbox(ticket_id, reply_to, text, media_json, created_at) VALUES(?,?,?,?,?)",
                         (self.metrics.SYSTEM_TICKET, "om_1", "", json.dumps(media, ensure_ascii=False), time.time()))

    def row(self):
        return self.con.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT 1").fetchone()

    def png(self, size):
        f = self.dir / "图-1.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * (size - 8))
        return f

    def test_image_over_5mb_goes_through_image_key(self):
        self.enqueue({"image": str(self.png(int(5.5 * 1024 * 1024)))})
        for _ in range(3):
            self.outbox.flush(self.con)
        self.assertEqual(self.row()["status"], "sent")
        calls = self.sent()
        self.assertEqual(calls[0][:3], ["im", "images", "create"])
        reply = calls[1]
        self.assertEqual(reply[reply.index("--image") + 1], "img_fake_1")

    def test_permanent_failure_tells_the_user(self):
        f = self.png(11 * 1024 * 1024)   # 超过飞书 im/v1/images 的 10MB：发送前的检查就不过，永久失败
        self.enqueue({"image": str(f)})
        for _ in range(3):
            self.outbox.flush(self.con)
        r = self.row()
        self.assertEqual(r["status"], "sent")
        text = self.sent()[-1]
        body = text[text.index("--text") + 1]
        self.assertIn("直出的图没能发到飞书", body)
        self.assertIn(str(f), body)

    def test_video_goes_as_video_with_last_frame_cover(self):
        v = self.dir / "视频.mp4"
        v.write_bytes(b"\0\0\0\x18ftypmp42" + b"\0" * 64)
        (self.dir / "视频.jpeg").write_bytes(b"\xff\xd8\xff" + b"\0" * 64)
        self.enqueue({"video": str(v), "direct": 1})
        for _ in range(3):
            self.outbox.flush(self.con)
        self.assertEqual(self.row()["status"], "sent")
        call = self.sent()[-1]
        self.assertEqual(call[call.index("--video") + 1], "./video.mp4")
        self.assertEqual(call[call.index("--video-cover") + 1], "./cover.jpeg")
        self.assertNotIn("--file", call)

    def test_image_falls_back_to_file_when_upload_is_down(self):
        # 12-18 真机：im/v1/images 对任何图都回 40009，按文件消息发不受影响
        os.environ["FAKE_LARK_IMAGE_FAIL"] = json.dumps(
            {"type": "api", "code": 40009, "message": "internal server error"})
        self.enqueue({"image": str(self.png(1024))})
        for _ in range(3):
            self.outbox.flush(self.con)
        self.assertEqual(self.row()["status"], "sent")
        call = self.sent()[-1]
        self.assertTrue(call[call.index("--file") + 1].endswith(".png"))
        self.assertNotIn("--image", call)

    def test_image_upload_rejection_is_not_retried_as_file(self):
        os.environ["FAKE_LARK_IMAGE_FAIL"] = json.dumps(
            {"type": "validation", "code": 234001, "message": "image type not supported"})
        self.enqueue({"image": str(self.png(1024))})
        self.outbox.flush(self.con)
        self.assertEqual(self.row()["status"], "sent")
        text = self.sent()[-1]
        self.assertIn("直出的图没能发到飞书", text[text.index("--text") + 1])   # 图本身被拒：不改发文件，走文字兜底
        self.assertNotIn("--file", self.sent()[-1])   # 图本身被拒：不改发文件，走文字兜底


class CliTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        os.environ["TICKETD_OWNER"] = "ou_owner"

    def run_cli(self, *args):
        from ticketd import cli
        return cli.main(["direct", "--message", "om_c", "--chat", "oc_1", "--sender", "ou_owner"] + list(args))

    def test_refused_exits_1_without_writing(self):
        self.assertEqual(self.run_cli("--text", "/图 猫"), 1)   # 直出没开
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM direct_jobs").fetchone()[0], 0)

    def test_refused_inside_worker(self):
        from ticketd import metrics
        metrics.kv_set(self.con, direct.KV_ON, "1")
        os.environ["TICKETD_TICKET"] = "T0001"
        with mock.patch.object(direct, "_gateway", lambda: ("https://gw.example/api/v3", "lyg_" + "a" * 30)):
            self.assertEqual(self.run_cli("--text", "/图 猫"), 1)
