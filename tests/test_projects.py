from __future__ import annotations

import os
from pathlib import Path
import unittest

import helpers  # noqa: F401  （把仓库根目录放进 sys.path）

from helpers import TicketdTestCase
from ticketd import config, core, projects

DAY = "2026-11-29"
RESULT = "/tmp/w/结果.md"


def _sections(decisions=(), overturn=(), bans=(), lift=(), status=None):
    return {"decisions": list(decisions), "overturn": list(overturn), "bans": list(bans),
            "lift": list(lift), "status": status}


def _merge(text, tid="T0001", outcome="ready", today=DAY, **kw):
    return projects.merge(text, tid=tid, title="测试", outcome=outcome, result_path=RESULT,
                          sections=_sections(**kw), today=today)


def _new():
    return projects.new_archive("控制台", ["控制台", "console"], [])


class ProjectsTest(unittest.TestCase):
    def test_roundtrip_canonical(self):
        text = _new()
        self.assertEqual(projects.render(projects.parse(text)), text)
        a = projects.parse(text)
        self.assertEqual(a["name"], "控制台")
        self.assertEqual(a["keywords"], ["控制台", "console"])
        self.assertEqual(a["dirs"], [])
        self.assertEqual(a["version"], 1)
        self.assertEqual(list(a["sections"]), list(projects.SECTIONS))
        # 合并过的档案也满足往返
        merged = _merge(text, decisions=[("用 SQLite", "零依赖")], bans=["不要引入 ORM"],
                        status="后端在 server/\n前端在 web/")
        merged = _merge(merged, tid="T0002", status="换了布局", overturn=[("D1", "换方案")])
        self.assertEqual(projects.render(projects.parse(merged)), merged)
        with_dirs = projects.new_archive("海报", ["海报"], ["/tmp/a", "/tmp/b"])
        self.assertIn("- 目录：/tmp/a、/tmp/b", with_dirs)
        self.assertEqual(projects.parse(with_dirs)["dirs"], ["/tmp/a", "/tmp/b"])

    def test_merge_appends_with_ids_and_bumps_version(self):
        text = _merge(_new(), decisions=[("用 SQLite", "零依赖"), ("接口走 JSON", "")],
                      bans=["不要引入 ORM"], status="后端在 server/\n前端在 web/")
        a = projects.parse(text)
        self.assertEqual(a["version"], 2)
        ds = projects.entries(a, "D")
        self.assertEqual([d["id"] for d in ds], ["D1", "D2"])
        self.assertEqual(ds[0]["text"], "用 SQLite —— 零依赖")
        self.assertEqual(ds[1]["text"], "接口走 JSON")
        xs = projects.entries(a, "X")
        self.assertEqual([x["id"] for x in xs], ["X1"])
        for e in ds + xs:
            self.assertEqual((e["src"], e["date"], e["retired"]), ("T0001", DAY, None))
        self.assertIn("- D1 用 SQLite —— 零依赖（T0001 2026-11-29）", text)
        self.assertEqual(a["sections"]["现状"],
                         ["<!-- 来源 T0001 2026-11-29 -->", "后端在 server/", "前端在 web/"])
        self.assertIn("- T0001 测试：ready（/tmp/w/结果.md）", a["sections"]["相关工单"])

    def test_merge_is_idempotent(self):
        kw = dict(decisions=[("用 SQLite", "零依赖")], bans=["不要引入 ORM"], status="现状 A")
        once = _merge(_new(), **kw)
        twice = _merge(once, **kw)
        a = projects.parse(twice)
        self.assertEqual(len(projects.entries(a, "D")), 1)
        self.assertEqual(len(projects.entries(a, "X")), 1)
        self.assertEqual(len(a["sections"]["相关工单"]), 1)
        self.assertEqual(a["sections"]["现状历史"], [])
        self.assertEqual(a["sections"]["现状"], projects.parse(once)["sections"]["现状"])
        # 别的工单写同样的文字不算重复
        other = projects.parse(_merge(twice, tid="T0002", decisions=[("用 SQLite", "零依赖")]))
        self.assertEqual([d["id"] for d in projects.entries(other, "D")], ["D1", "D2"])

    def test_overturn_and_lift(self):
        text = _merge(_new(), decisions=[("用 SQLite", "零依赖")], bans=["不要引入 ORM"])
        text = _merge(text, tid="T0002", overturn=[("D1", "换方案")], lift=[("X1", "已迁移")],
                      decisions=[("用 Postgres", "要并发")])
        a = projects.parse(text)
        d1 = projects.entries(a, "D")[0]
        self.assertEqual(d1["retired"], "已被 T0002 推翻：换方案")
        self.assertEqual(d1["text"], "用 SQLite —— 零依赖")
        self.assertEqual(projects.entries(a, "X")[0]["retired"], "已被 T0002 解除：已迁移")
        self.assertIn("- D1 ~~用 SQLite —— 零依赖~~（T0001 2026-11-29；已被 T0002 推翻：换方案）", text)
        self.assertIn("- X1 ~~不要引入 ORM~~（T0001 2026-11-29；已被 T0002 解除：已迁移）", text)
        b = projects.brief(text, "/tmp/项目/控制台/档案.md")
        self.assertNotIn("用 SQLite", b)
        self.assertNotIn("不要引入 ORM", b)
        self.assertIn("D2 用 Postgres —— 要并发", b)
        # 重复合并不会再追加一次推翻；不存在的编号被忽略
        again = _merge(text, tid="T0002", overturn=[("D1", "换方案"), ("D9", "没有")],
                       lift=[("X1", "已迁移")], decisions=[("用 Postgres", "要并发")])
        self.assertEqual(projects.parse(again)["sections"]["已定的决定"], a["sections"]["已定的决定"])

    def test_status_history_keeps_five(self):
        text = _new()
        for i in range(1, 8):
            text = _merge(text, tid="T%04d" % i, status="第 %d 版" % i)
        a = projects.parse(text)
        self.assertEqual(a["sections"]["现状"][0], "<!-- 来源 T0007 2026-11-29 -->")
        hist = a["sections"]["现状历史"]
        markers = [l for l in hist if l.startswith("<!-- 来源 ")]
        self.assertEqual(len(markers), projects.HISTORY_KEEP)
        self.assertEqual(markers, ["<!-- 来源 T%04d 2026-11-29 -->" % i for i in (6, 5, 4, 3, 2)])
        self.assertIn("第 6 版", hist)
        self.assertNotIn("第 1 版", hist)

    def test_revert_restores_previous_status_and_removes_entries(self):
        text = _merge(_new(), decisions=[("用 SQLite", "零依赖")], bans=["不要引入 ORM"],
                      status="T1 的现状")
        text = _merge(text, tid="T0002", decisions=[("用 Postgres", "要并发")], bans=["不要删表"],
                      overturn=[("D1", "换方案")], lift=[("X1", "已迁移")], status="T2 的现状")
        before = projects.parse(text)["version"]
        out = projects.revert(text, "T0002")
        a = projects.parse(out)
        self.assertEqual(a["version"], before + 1)
        ds, xs = projects.entries(a, "D"), projects.entries(a, "X")
        self.assertEqual([(d["id"], d["src"], d["retired"]) for d in ds], [("D1", "T0001", None)])
        self.assertEqual([(x["id"], x["src"], x["retired"]) for x in xs], [("X1", "T0001", None)])
        self.assertIn("- D1 用 SQLite —— 零依赖（T0001 2026-11-29）", out)
        self.assertEqual(a["sections"]["现状"], ["<!-- 来源 T0001 2026-11-29 -->", "T1 的现状"])
        self.assertEqual(a["sections"]["现状历史"], [])
        self.assertEqual(a["sections"]["相关工单"], ["- T0001 测试：ready（/tmp/w/结果.md）"])
        self.assertNotIn("T0002", out)
        # 唯一一版现状被撤回时，现状清空
        empty = projects.parse(projects.revert(out, "T0001"))
        self.assertEqual(empty["sections"]["现状"], [])
        self.assertEqual(projects.entries(empty, "D"), [])

    def test_manual_free_text_survives_merge(self):
        text = _merge(_new(), decisions=[("用 SQLite", "零依赖")])
        text = text.replace("- D1 用 SQLite —— 零依赖（T0001 2026-11-29）\n",
                            "- D1 用 SQLite —— 零依赖（T0001 2026-11-29）\n我手写的备注\n")
        text = text.replace("## 待办\n\n", "")
        self.assertNotIn("## 待办", text)
        out = _merge(text, tid="T0002", decisions=[("接口走 JSON", "前后端分离")])
        a = projects.parse(out)
        self.assertEqual(a["sections"]["已定的决定"], [
            "- D1 用 SQLite —— 零依赖（T0001 2026-11-29）",
            "我手写的备注",
            "- D2 接口走 JSON —— 前后端分离（T0002 2026-11-29）",
        ])
        self.assertEqual(list(a["sections"]), list(projects.SECTIONS))
        self.assertIn("## 已定的决定\n", out)
        self.assertLess(out.index("## 已定的决定"), out.index("## 待办"))
        self.assertLess(out.index("## 待办"), out.index("## 相关工单"))
        # 手写的小节也原样保留在原位置
        custom = out.replace("## 相关工单\n", "## 我的笔记\n随手记一句\n\n## 相关工单\n")
        out2 = _merge(custom, tid="T0003")
        self.assertIn("## 我的笔记\n随手记一句\n\n## 相关工单\n", out2)

    def _realistic(self, bans):
        status = "\n".join("第%02d行：前端页面已经拆成独立组件，接口层放在单独目录并有单测" % i
                           for i in range(1, 41))
        decisions = [("决定%02d：接口统一返回 JSON，前端集中处理错误提示" % i, "便于测试和复用")
                     for i in range(1, 61)]
        return _merge(_new(), decisions=decisions, bans=bans, status=status)

    @staticmethod
    def _between(b, start, stop):
        return b[b.index(start):b.index(stop)] if stop in b else b[b.index(start):]

    def test_brief_budget_and_priority(self):
        bans = ["禁区%02d：别直接改生产库" % i for i in range(1, 11)]
        text = self._realistic(bans)
        b = projects.brief(text, "/tmp/项目/控制台/档案.md")
        self.assertLessEqual(len(b.encode("utf-8")), projects.BRIEF_MAX)
        self.assertTrue(b.startswith("## 项目档案：控制台（背景，不是需求；和用户原话冲突时以原话为准）\n版本：2\n"))
        ban_part = self._between(b, "### 禁区", "### 现状")
        for ban in bans:
            self.assertIn(ban, ban_part)
        self.assertNotIn(projects.CUT, ban_part)
        status_part = self._between(b, "### 现状", "### 最近的决定")
        self.assertIn("第01行", status_part)
        self.assertNotIn("第40行", status_part)
        self.assertTrue(status_part.rstrip().endswith(projects.CUT))
        self.assertLessEqual(len(status_part.encode("utf-8")), 900)
        self.assertIn("第06行", status_part)  # 格式块移出后腾出的字节给了现状（之前只放得下 4 行）
        dec_part = self._between(b, "### 最近的决定", "档案全文：")
        for i in (60, 59, 58):  # 至少最新的 3 条
            self.assertIn("D%d 决定%d：接口统一" % (i, i), dec_part)
        self.assertLess(dec_part.index("D60 "), dec_part.index("D59 "))
        self.assertTrue(dec_part.rstrip().endswith(projects.CUT))
        for line in dec_part.splitlines()[1:]:
            self.assertLessEqual(len(line.encode("utf-8")), 120, line)
        self.assertIn("/tmp/项目/控制台/档案.md", b)
        self.assertIn("相关工单 1 张", b)
        self.assertIn("报 ready 前在结果.md 写「本单决定」「禁区」「项目现状」三个小节（写法见系统提示里的「项目档案」），"
                      "「项目现状」第一行写「基于档案版本：2」", b)
        self.assertNotIn(projects.RESULT_FORMAT, b)  # 写法放在 worker 提示里，不进每张任务卡
        self.assertNotIn("## 本单决定", b)

    def test_brief_status_capped_at_900_bytes(self):
        b = projects.brief(self._realistic([]), "/tmp/项目/控制台/档案.md")
        self.assertLessEqual(len(b.encode("utf-8")), projects.BRIEF_MAX)
        status_part = self._between(b, "### 现状", "### 最近的决定")
        self.assertLessEqual(len(status_part.encode("utf-8")), projects.BRIEF_STATUS)
        self.assertGreater(len(status_part.encode("utf-8")), 800)
        self.assertTrue(status_part.rstrip().endswith(projects.CUT))
        for i in (60, 59, 58):
            self.assertIn("D%d 决定%d" % (i, i), b)

    def test_brief_bans_over_budget_are_cut(self):
        bans = ["禁区%02d：不要在没有备份的情况下直接修改生产数据库的表结构" % i for i in range(1, 31)]
        b = projects.brief(self._realistic(bans), "/tmp/项目/控制台/档案.md")
        self.assertLessEqual(len(b.encode("utf-8")), projects.BRIEF_MAX)
        ban_part = self._between(b, "### 禁区", "### 现状")
        self.assertLessEqual(len(ban_part.encode("utf-8")), 600)
        self.assertIn(bans[0], ban_part)
        self.assertNotIn(bans[-1], ban_part)
        self.assertTrue(ban_part.rstrip().endswith(projects.CUT))
        self.assertIn("第01行", b)
        for i in (60, 59, 58):
            self.assertIn("D%d 决定%d" % (i, i), b)

    def test_brief_lists_hand_written_bans_without_id(self):
        text = _merge(_new(), bans=["不要引入 ORM"])
        text = text.replace("- X1 不要引入 ORM（T0001 2026-11-29）\n",
                            "- X1 不要引入 ORM（T0001 2026-11-29）\n- 不要碰 legacy/\n")
        b = projects.brief(text, "/tmp/a.md")
        self.assertIn("- 不要碰 legacy/", self._between(b, "### 禁区", "档案全文："))
        self.assertEqual([x["id"] for x in projects.entries(projects.parse(text), "X")], ["X1"])

    def test_ids_never_reused(self):
        text = _new()
        self.assertIn("- 版本：1\n- 已用编号：D0 X0\n", text)
        text = _merge(text, decisions=[("A", "")], bans=["甲"])
        text = _merge(text, tid="T0002", decisions=[("B", "")], bans=["乙"])
        text = projects.revert(text, "T0002")
        self.assertIn("- 已用编号：D2 X2", text)  # 撤回不降
        text = _merge(text, tid="T0003", decisions=[("C", "")], bans=["丙"])
        a = projects.parse(text)
        self.assertEqual([d["id"] for d in projects.entries(a, "D")], ["D1", "D3"])
        self.assertEqual([x["id"] for x in projects.entries(a, "X")], ["X1", "X3"])
        self.assertEqual(projects.render(a), text)
        # 手工删掉最大的编号也不复用
        text = text.replace("- D3 C（T0003 2026-11-29）\n", "")
        a = projects.parse(_merge(text, tid="T0004", decisions=[("D", "")]))
        self.assertEqual([d["id"] for d in projects.entries(a, "D")], ["D1", "D4"])

    def test_handmade_archive_without_used_line_merges(self):
        text = _new().replace("- 已用编号：D0 X0\n", "").replace(
            "## 已定的决定\n", "## 已定的决定\n- D5 手写的决定（T0001 2026-11-01）\n")
        self.assertNotIn("已用编号", text)
        out = _merge(text, tid="T0002", decisions=[("新的", "")])
        self.assertIn("- 版本：2\n- 已用编号：D6 X0\n", out)
        self.assertEqual([d["id"] for d in projects.entries(projects.parse(out), "D")], ["D5", "D6"])

    def test_remerge_older_ticket_does_not_duplicate_history(self):
        text = _merge(_new(), status="T1 第一版")
        text = _merge(text, tid="T0002", status="T2 的现状")
        text = _merge(text, status="T1 第二版")  # 旧单重新合并
        text = _merge(text, tid="T0002", status="T2 的现状")
        a = projects.parse(text)
        srcs = [l for l in a["sections"]["现状历史"] if l.startswith("<!-- 来源 ")]
        self.assertEqual(srcs, ["<!-- 来源 T0001 2026-11-29 -->"])
        self.assertIn("T1 第二版", a["sections"]["现状历史"])
        self.assertEqual(a["sections"]["现状"][0], "<!-- 来源 T0002 2026-11-29 -->")

    def test_non_ready_only_updates_ticket_line(self):
        base = _merge(_new(), decisions=[("用 SQLite", "零依赖")], status="现状 A")
        out = _merge(base, tid="T0002", outcome="failed", decisions=[("别的", "")],
                     bans=["别的禁区"], status="现状 B", overturn=[("D1", "x")])
        a, b = projects.parse(base), projects.parse(out)
        self.assertEqual(b["version"], a["version"])  # 非 ready 不动版本
        self.assertEqual(b["last_merge"], "T0001")
        for name in ("现状", "禁区", "已定的决定", "现状历史"):
            self.assertEqual(b["sections"][name], a["sections"][name], name)
        self.assertEqual(b["sections"]["相关工单"], [
            "- T0001 测试：ready（/tmp/w/结果.md）",
            "- T0002 测试：failed（/tmp/w/结果.md）",
        ])
        # 同一张单再报一次非 ready 的结果：已有行就不改（只在没有行时补），不重复
        c = projects.parse(_merge(out, tid="T0002", outcome="dropped"))
        self.assertEqual(c["sections"]["相关工单"][1], "- T0002 测试：failed（/tmp/w/结果.md）")
        self.assertEqual(len(c["sections"]["相关工单"]), 2)

    def test_last_merge_roundtrip(self):
        plain = _new()
        self.assertNotIn("最近合并", plain)
        self.assertIsNone(projects.parse(plain)["last_merge"])
        self.assertEqual(projects.render(projects.parse(plain)), plain)
        merged = _merge(plain, tid="T0007", status="现状")
        self.assertIn("- 已用编号：D0 X0\n- 最近合并：T0007\n", merged)
        self.assertEqual(projects.parse(merged)["last_merge"], "T0007")
        self.assertEqual(projects.render(projects.parse(merged)), merged)
        self.assertEqual(projects.parse(_merge(merged, tid="T0008", outcome="failed"))["last_merge"], "T0007")

    def test_check_result_own_previous_merge_is_not_stale(self):
        import tempfile
        from pathlib import Path
        from ticketd import core
        a = _merge(_new(), tid="T0001", status="现状")
        self.assertEqual(projects.parse(a)["version"], 2)
        d = Path(tempfile.mkdtemp())
        ar, rs = d / "a.md", d / "结果.md"
        ar.write_text(a, encoding="utf-8")
        rs.write_text("## 本单决定\n- 无\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：1\n新\n", encoding="utf-8")
        projects.check_result(rs, ar, "T0001")
        with self.assertRaises(core.TicketError):
            projects.check_result(rs, ar, "T0002")
        with self.assertRaises(core.TicketError):
            projects.check_result(rs, ar)
        # 没有最近合并行的老档案：严格相等
        ar.write_text(a.replace("- 最近合并：T0001\n", ""), encoding="utf-8")
        with self.assertRaises(core.TicketError):
            projects.check_result(rs, ar, "T0001")

    def test_parse_rejects_non_archive(self):
        with self.assertRaises(ValueError):
            projects.parse("# 随便一个文件\n")
        with self.assertRaises(ValueError):
            projects.parse("# 项目档案：x\n<!-- larkyard-project 1 -->\n")  # 缺版本

    def test_stray_heading_marker_does_not_drop_lines(self):
        text = _new().replace("## 待办\n", "## 待办\n## \n手写的待办\n")
        self.assertEqual(projects.parse(text)["sections"]["待办"], ["## ", "手写的待办"])

    def test_status_with_heading_like_lines_stays_in_section(self):
        text = _merge(_new(), status="第一行\n## 不是小节\n<!-- 来源 T0009 2026-01-01 -->")
        a = projects.parse(text)
        self.assertEqual(list(a["sections"]), list(projects.SECTIONS))
        self.assertEqual(a["sections"]["现状"][1:], ["第一行", " ## 不是小节", " <!-- 来源 T0009 2026-01-01 -->"])

RESULT_FULL = """# 结果

## 本单决定
- 用 SQLite —— 零依赖
- 不加缓存
- 推翻 D7：换方案了
- 无

## 禁区
- 不要引入 ORM
- 解除 X3：不再适用

## 项目现状
基于档案版本：3
后端在 server/
前端在 web/
"""


class ResultParseTest(unittest.TestCase):
    def test_parse_result_all_forms(self):
        r = projects.parse_result(RESULT_FULL)
        self.assertEqual(r["decisions"], [("用 SQLite", "零依赖"), ("不加缓存", "")])
        self.assertEqual(r["overturn"], [("D7", "换方案了")])
        self.assertEqual(r["bans"], ["不要引入 ORM"])
        self.assertEqual(r["lift"], [("X3", "不再适用")])
        self.assertEqual(r["status"], "后端在 server/\n前端在 web/")
        self.assertEqual(r["base_version"], 3)
        self.assertEqual(r["missing"], [])
        none = projects.parse_result("## 本单决定\n- 无\n\n## 禁区\n- 无\n\n## 项目现状\n基于档案版本：2\n")
        self.assertEqual((none["decisions"], none["overturn"], none["bans"], none["lift"], none["status"]),
                         ([], [], [], [], None))
        self.assertEqual(none["base_version"], 2)
        self.assertEqual(none["missing"], [])
        empty = projects.parse_result("## 本单决定\n\n## 禁区\n## 项目现状\n")  # 有标题没有条目也算在场
        self.assertEqual(empty["missing"], [])
        self.assertIsNone(empty["base_version"])

    def test_parse_result_missing_sections(self):
        r = projects.parse_result("## 本单决定\n- 无\n")
        self.assertEqual(r["missing"], ["禁区", "项目现状"])
        self.assertIsNone(r["status"])

    def test_check_result_messages(self):
        import tempfile
        from pathlib import Path
        from ticketd import core
        a = projects.merge(_new(), tid="T0001", title="t", outcome="ready", result_path=RESULT, today=DAY,
                           sections=_sections(decisions=[("决定一", "")], bans=["禁一"]))
        a = projects.merge(a, tid="T0002", title="t", outcome="ready", result_path=RESULT, today=DAY,
                           sections=_sections(status="现状"))
        a = projects.merge(a, tid="T0003", title="t", outcome="ready", result_path=RESULT, today=DAY,
                           sections=_sections())
        self.assertEqual(projects.parse(a)["version"], 4)
        d = Path(tempfile.mkdtemp())
        ar, rs = d / "控制台.md", d / "结果.md"
        ar.write_text(a, encoding="utf-8")

        def check(body):
            rs.write_text(body, encoding="utf-8")
            try:
                projects.check_result(rs, ar)
            except core.TicketError as e:
                return str(e)
            return None

        def full(version="4", status="新现状", dec="- 无", ban="- 无"):
            return "## 本单决定\n%s\n\n## 禁区\n%s\n\n## 项目现状\n基于档案版本：%s\n%s\n" % (dec, ban, version, status)

        self.assertIsNone(check(full()))
        self.assertIsNone(check(full(dec="- 推翻 D1：x", ban="- 解除 X1：y")))
        msg = check("## 本单决定\n- 无\n\n## 项目现状\n基于档案版本：4\n x\n")
        self.assertIn("缺：禁区", msg)
        self.assertIn("属于项目「控制台」", msg)
        self.assertIn("缺：本单决定、禁区、项目现状", check("随便写点"))
        self.assertIn("已更新到版本 4（你基于版本 3）", check(full(version="3")))
        self.assertIn(str(ar), check(full(version="3")))
        self.assertIn("第一行要写「基于档案版本：<n>」", check("## 本单决定\n- 无\n## 禁区\n- 无\n## 项目现状\n没写版本\n"))
        self.assertIn("超过 40 行", check(full(status="\n".join("行%d" % i for i in range(41)))))
        self.assertIsNone(check(full(status="\n".join("行%d" % i for i in range(40)))))
        self.assertIn("编号在档案里不存在：D9", check(full(dec="- 推翻 D9：x")))
        self.assertIn("X9", check(full(ban="- 解除 X9：x")))
        self.assertIn("「推翻 X1」", check(full(dec="- 推翻 X1：x")) or "")  # 种类不符：X1 不是决定
        # 顺序：缺小节优先于版本
        self.assertIn("缺：", check("## 本单决定\n- 推翻 D9：x\n"))



class RegistryTest(TicketdTestCase):
    def mk(self, name, kws, dirs=()):
        return projects.create(name, list(kws), list(dirs))

    def test_create_rejects_bad_names_and_short_keywords(self):
        for bad in ("../x", "a/b", ".h", "", "a\n"):
            with self.assertRaises(core.TicketError, msg=bad):
                projects.create(bad, ["控制台"], [])
        with self.assertRaises(core.TicketError):
            projects.create("甲", ["工"], [])
        with self.assertRaises(core.TicketError):
            projects.create("甲", [], [])
        with self.assertRaises(core.TicketError):
            projects.create("甲", ["控制台"], ["relative/dir"])
        with self.assertRaises(core.TicketError):
            projects.create("甲", ["控制台"], [str(self.tmp / "nope")])
        p = projects.create("甲", ["控制台"], [])
        self.assertTrue(p.is_file())
        with self.assertRaises(core.TicketError):
            projects.create("甲", ["控制台"], [])

    def test_all_projects_sorted_and_skips_broken(self):
        self.mk("乙", ["bbb"])
        self.mk("甲", ["aaa"])
        bad = config.projects_dir() / "坏" / "档案.md"
        bad.parent.mkdir(parents=True)
        bad.write_text("随便写的", encoding="utf-8")
        got = projects.all_projects()
        self.assertEqual([p["name"] for p in got], sorted(["乙", "甲"]))
        self.assertEqual(got[0]["keywords"], ["aaa"] if got[0]["name"] == "甲" else ["bbb"])
        self.assertEqual(got[0]["version"], 1)
        self.assertEqual(got[0]["path"], projects.archive_path(got[0]["name"]))

    def test_resolve_unique_tie_none_and_explicit(self):
        self.mk("控制台", ["控制台"])
        self.mk("A", ["alpha", "shared"])
        self.mk("B", ["beta", "shared"])
        self.assertEqual(projects.resolve(None, "改控制台", "按钮", None, []), ("控制台", []))
        self.assertEqual(projects.resolve(None, "shared 的事", "", None, []), (None, ["A", "B"]))
        self.assertEqual(projects.resolve(None, "无关", "无关", None, []), (None, []))
        self.assertEqual(projects.resolve("none", "控制台", "", None, []), (None, []))
        self.assertEqual(projects.resolve("A", "无关", "", None, []), ("A", []))
        with self.assertRaises(core.TicketError) as cm:
            projects.resolve("不存在", "x", "y", None, [])
        self.assertIn("没有项目「不存在」", str(cm.exception))

    def test_resolve_normalizes_case_and_width(self):
        self.mk("W", ["Console"])
        self.assertEqual(projects.resolve(None, "ＣＯＮＳＯＬＥ 改版", "", None, []), ("W", []))

    def test_resolve_grant_under_project_dir_wins(self):
        d = self.tmp / "repo"
        (d / "sub").mkdir(parents=True)
        other = self.tmp / "repo2"
        other.mkdir()
        self.mk("代码", ["zzzz"], [str(d)])
        self.mk("别的", ["别的词"])
        self.assertEqual(projects.resolve(None, "没命中", "", None, [str(d / "sub")]), ("代码", []))
        self.assertEqual(projects.resolve(None, "没命中", "", None, [str(d)]), ("代码", []))
        self.assertEqual(projects.resolve(None, "没命中", "", None, [str(other)]), (None, []))

    def test_write_archive_atomic_and_missing(self):
        self.mk("甲", ["aaa"])
        new = projects.write_archive(self.con, "甲", lambda t: t + "\n补一行\n")
        self.assertEqual(projects.archive_path("甲").read_text(encoding="utf-8"), new)
        self.assertIn("补一行", new)
        self.assertEqual(os.listdir(str(projects.archive_path("甲").parent)), ["档案.md"])

        def boom(t):
            raise ValueError("x")
        with self.assertRaises(ValueError):
            projects.write_archive(self.con, "甲", boom)
        self.assertEqual(projects.archive_path("甲").read_text(encoding="utf-8"), new)
        with self.assertRaises(core.TicketError):
            projects.write_archive(self.con, "无", lambda t: t)

    def test_archive_path_and_write_archive_reject_bad_names(self):
        for bad in ("../x", "a/b", "a\n", ""):
            with self.assertRaises(core.TicketError, msg=repr(bad)):
                projects.archive_path(bad)
            with self.assertRaises(core.TicketError, msg=repr(bad)):
                projects.write_archive(self.con, bad, lambda t: t)

    def test_title_dir_mismatch_not_listed_or_matched(self):
        d = config.projects_dir() / "甲"
        d.mkdir(parents=True)
        (d / "档案.md").write_text(projects.new_archive("乙", ["独特词"], []), encoding="utf-8")
        self.assertEqual(projects.all_projects(), [])
        self.assertEqual(projects.resolve(None, "独特词", "", None, []), (None, []))


class ReassignTest(TicketdTestCase):
    RESULT_MD = "## 本单决定\n- 用蓝色 —— 好看\n\n## 禁区\n- 无\n\n## 项目现状\n蓝色版完成\n"

    def setUp(self):
        super().setUp()
        projects.create("A", ["甲甲"], [])
        projects.create("B", ["乙乙"], [])
        self.tid = self.new_ticket(project="A")
        wd = self.con.execute("SELECT workdir FROM tickets WHERE id=?", (self.tid,)).fetchone()[0]
        os.makedirs(wd, exist_ok=True)
        with open(os.path.join(wd, "结果.md"), "w", encoding="utf-8") as f:
            f.write(self.RESULT_MD)
        core.add_report(self.con, self.tid, "ready", "做完了")

    def text(self, name):
        return projects.archive_path(name).read_text(encoding="utf-8")

    def proj(self):
        return self.con.execute("SELECT project FROM tickets WHERE id=?", (self.tid,)).fetchone()[0]

    def test_reassign_reverts_old_and_merges_new(self):
        self.assertIn("用蓝色", self.text("A"))
        self.assertIn(self.tid, self.text("A"))
        msg = projects.reassign(self.con, self.tid, "B")
        self.assertEqual(msg, "已把 %s 从「A」改到「B」" % self.tid)
        self.assertNotIn("用蓝色", self.text("A"))
        self.assertNotIn(self.tid, self.text("A"))
        self.assertIn("用蓝色", self.text("B"))
        self.assertIn(self.tid, self.text("B"))
        self.assertEqual(self.proj(), "B")
        ev = self.con.execute("SELECT detail FROM events WHERE kind='project_set'").fetchone()[0]
        self.assertEqual(ev, "A → B")

    def test_reassign_to_none(self):
        msg = projects.reassign(self.con, self.tid, None)
        self.assertEqual(msg, "已把 %s 移出项目「A」" % self.tid)
        self.assertIsNone(self.proj())
        self.assertNotIn(self.tid, self.text("A"))
        self.assertNotIn("用蓝色", self.text("A"))

    def test_reassign_same_project_changes_nothing(self):
        before = self.text("A")
        msg = projects.reassign(self.con, self.tid, "A")
        self.assertEqual(msg, "%s 已经在项目「A」里" % self.tid)
        self.assertEqual(self.text("A"), before)

    def test_reassign_unknown_project_raises_and_keeps_old(self):
        with self.assertRaises(core.TicketError):
            projects.reassign(self.con, self.tid, "没有的")
        self.assertEqual(self.proj(), "A")
        self.assertIn(self.tid, self.text("A"))

    def test_reassign_not_ready_ticket_does_not_merge(self):
        t2 = self.new_ticket(message="om_2", slug="s2", project="A")
        projects.reassign(self.con, t2, "B")
        self.assertNotIn(t2, self.text("B"))
        self.assertEqual(self.con.execute("SELECT project FROM tickets WHERE id=?", (t2,)).fetchone()[0], "B")

    def test_reassign_old_archive_gone_still_moves(self):
        projects.archive_path("A").unlink()
        projects.reassign(self.con, self.tid, "B")
        self.assertEqual(self.proj(), "B")
        self.assertIn(self.tid, self.text("B"))

    def test_reassign_from_none_merges_ready_ticket(self):
        t2 = self.new_ticket(message="om_2", slug="s2")
        core.add_report(self.con, t2, "ready", "好了")
        msg = projects.reassign(self.con, t2, "B")
        self.assertEqual(msg, "已把 %s 从「无」改到「B」" % t2)
        self.assertIn(t2, self.text("B"))

    def test_failed_merge_after_update_reports_and_heals(self):
        real = projects.write_archive
        calls = []

        def flaky(con, name, fn):
            calls.append(name)
            if len(calls) == 2:
                raise core.TicketError("磁盘满了")
            return real(con, name, fn)
        projects.write_archive = flaky
        try:
            msg = projects.reassign(self.con, self.tid, "B")
        finally:
            projects.write_archive = real
        self.assertEqual(msg, "已把 %s 改到「B」，但档案没写进去（磁盘满了）；再执行一次同样的命令会补上" % self.tid)
        self.assertEqual(self.proj(), "B")
        self.assertNotIn(self.tid, self.text("B"))
        n = self.con.execute("SELECT COUNT(*) FROM events WHERE kind='project_merge_failed' AND detail LIKE '%磁盘满了%'").fetchone()[0]
        self.assertEqual(n, 1)
        msg = projects.reassign(self.con, self.tid, "B")
        self.assertEqual(msg, "已补写进项目「B」的档案")
        self.assertIn(self.tid, self.text("B"))
        self.assertIn("用蓝色", self.text("B"))

    def test_noop_on_merged_ticket_keeps_version(self):
        projects.reassign(self.con, self.tid, "B")
        before = self.text("B")
        self.assertEqual(projects.reassign(self.con, self.tid, "B"), "%s 已经在项目「B」里" % self.tid)
        self.assertEqual(self.text("B"), before)


def _check_msg(archive_text, result_text, tid=None):
    import tempfile
    from pathlib import Path
    d = Path(tempfile.mkdtemp())
    ar, rs = d / "档案.md", d / "结果.md"
    ar.write_text(archive_text, encoding="utf-8")
    rs.write_text(result_text, encoding="utf-8")
    try:
        projects.check_result(rs, ar, tid)
    except core.TicketError as e:
        return str(e)
    return None


def _result(version, dec="- 无", ban="- 无", status="新现状"):
    return "## 本单决定\n%s\n\n## 禁区\n%s\n\n## 项目现状\n基于档案版本：%s\n%s\n" % (dec, ban, version, status)


class FinalFixPureTest(unittest.TestCase):
    # I2：晚到的 dropped / failed 不覆盖之前的 ready 行
    def test_dropped_after_ready_keeps_ready_line(self):
        a = _merge(_new(), tid="T0001", status="现状 A")
        b = projects.parse(_merge(a, tid="T0001", outcome="dropped"))
        self.assertEqual(b["sections"]["相关工单"], ["- T0001 测试：ready（/tmp/w/结果.md）"])
        c = projects.parse(_merge(a, tid="T0001", outcome="failed"))
        self.assertEqual(c["sections"]["相关工单"], ["- T0001 测试：ready（/tmp/w/结果.md）"])

    def test_failed_without_prior_line_adds_line(self):
        b = projects.parse(_merge(_new(), tid="T0003", outcome="failed"))
        self.assertEqual(b["sections"]["相关工单"], ["- T0003 测试：failed（/tmp/w/结果.md）"])

    # S1：推翻 / 解除按编号前缀分流，不看写在哪个小节
    def test_parse_result_routes_acts_by_id_prefix(self):
        r = projects.parse_result("## 本单决定\n- 解除 X1：y\n\n## 禁区\n- 推翻 D2：x\n\n## 项目现状\n基于档案版本：1\n")
        self.assertEqual(r["overturn"], [("D2", "x")])
        self.assertEqual(r["lift"], [("X1", "y")])
        self.assertEqual((r["decisions"], r["bans"]), ([], []))
        self.assertEqual(r["bad_acts"], [])
        bad = projects.parse_result("## 本单决定\n- 推翻 X1：x\n\n## 禁区\n- 解除 D1：y\n\n## 项目现状\n- 无\n")
        self.assertEqual((bad["decisions"], bad["bans"], bad["overturn"], bad["lift"]), ([], [], [], []))
        self.assertEqual(bad["bad_acts"], ["推翻 X1", "解除 D1"])

    def test_check_result_rejects_verb_prefix_mismatch(self):
        a = _merge(_new(), tid="T0001", decisions=[("决定一", "")], bans=["禁一"])
        self.assertIsNone(_check_msg(a, _result(2, dec="- 解除 X1：y", ban="- 推翻 D1：x")))
        msg = _check_msg(a, _result(2, dec="- 推翻 X1：x"))
        self.assertIn("「推翻 X1」", msg)
        self.assertIn("解除 X1", msg)
        msg = _check_msg(a, _result(2, ban="- 解除 D1：x"))
        self.assertIn("「解除 D1」", msg)
        self.assertIn("推翻 D1", msg)

    # S2：手写、没有出处的条目不能按编号推翻 / 解除
    def test_check_result_rejects_hand_written_targets(self):
        a = projects.parse(_new())
        a["sections"]["已定的决定"] = ["- D1 手写的决定"]
        a["sections"]["禁区"] = ["- X1 手写的禁区"]
        text = projects.render(a)
        self.assertEqual(_check_msg(text, _result(1, dec="- 推翻 D1：x")),
                         "D1 是手写条目，不能用编号推翻/解除；请用户直接改档案")
        self.assertIn("X1 是手写条目", _check_msg(text, _result(1, ban="- 解除 X1：x")))


class FinalFixRegistryTest(TicketdTestCase):
    # M3：import --replace 版本和已用编号只增不减
    def test_import_replace_keeps_version_and_ids_monotonic(self):
        projects.create("控制台", ["控制台"], [])
        for tid in ("T0001", "T0002"):
            projects.write_archive(self.con, "控制台", lambda t, tid=tid: _merge(
                t, tid=tid, decisions=[("决定" + tid, "")]))
        old = projects.parse(projects.archive_path("控制台").read_text(encoding="utf-8"))
        self.assertEqual((old["version"], old["used"]), (3, {"D": 2, "X": 0}))
        draft = projects.parse(_new())
        draft["used"] = {"D": 0, "X": 5}
        draft["sections"]["已定的决定"] = ["- D1 整理后的决定（T0001 2026-11-29）"]
        src = self.tmp / "draft.md"
        src.write_text(projects.render(draft), encoding="utf-8")
        projects.import_archive(self.con, "控制台", str(src), replace=True)
        new = projects.parse(projects.archive_path("控制台").read_text(encoding="utf-8"))
        self.assertEqual(new["version"], 4)
        self.assertEqual(new["used"], {"D": 2, "X": 5})
        self.assertIn("整理后的决定", new["sections"]["已定的决定"][0])
        draft["version"] = 9
        src.write_text(projects.render(draft), encoding="utf-8")
        projects.import_archive(self.con, "控制台", str(src), replace=True)
        self.assertEqual(projects.parse(projects.archive_path("控制台").read_text(encoding="utf-8"))["version"], 10)

    # M4：纯 ASCII 关键词按单词边界匹配，中文仍是子串
    def test_ascii_keywords_match_on_word_boundaries(self):
        projects.create("界面", ["ui"], [])
        self.assertEqual(projects.resolve(None, "build it", "", None, []), (None, []))
        self.assertEqual(projects.resolve(None, "fix the UI", "", None, []), ("界面", []))
        projects.create("控制台", ["控制台"], [])
        self.assertEqual(projects.resolve(None, "改控制台按钮", "", None, []), ("控制台", []))


class ReassignFlowTest(TicketdTestCase):
    """I1：改归属后下一轮拿到新项目的摘要；改归属合并和过期的 ready 不覆盖新项目的现状。"""

    def setUp(self):
        super().setUp()
        projects.create("A", ["甲甲"], [])
        projects.create("B", ["乙乙"], [])
        # B 已有别的单写的现状（版本 2，最近合并 T0099）
        projects.write_archive(self.con, "B", lambda t: _merge(t, tid="T0099", status="乙的现状"))

    def ticket(self, project="A", message="om_1", slug="s1", result=None):
        tid = self.new_ticket(project=project, message=message, slug=slug)
        wd = self.con.execute("SELECT workdir FROM tickets WHERE id=?", (tid,)).fetchone()[0]
        os.makedirs(wd, exist_ok=True)
        if result is not None:
            with open(os.path.join(wd, "结果.md"), "w", encoding="utf-8") as f:
                f.write(result)
        return tid, wd

    def text(self, name):
        return projects.archive_path(name).read_text(encoding="utf-8")

    def status(self, name):
        return [l for l in projects.parse(self.text(name))["sections"]["现状"] if not l.startswith("<!--")]

    def events(self, tid, kind):
        return [r[0] for r in self.con.execute("SELECT detail FROM events WHERE ticket_id=? AND kind=?", (tid, kind))]

    def pending(self, tid):
        return self.con.execute("SELECT * FROM inputs WHERE ticket_id=? AND status='pending' AND kind<>'assignment'"
                                " ORDER BY id", (tid,)).fetchall()

    def test_reassign_queues_brief_for_next_followup_card(self):
        from ticketd import worker
        tid, _ = self.ticket()
        projects.reassign(self.con, tid, "B")
        inputs = self.pending(tid)
        self.assertEqual([i["kind"] for i in inputs], ["project_brief"])
        t = core.get(self.con, tid)
        card = worker.compose_card(t, [], inputs, include_assignment=False, con=self.con)
        self.assertIn("改到项目「B」", card)
        self.assertIn("## 项目档案：B（背景，不是需求", card)
        self.assertIn("乙的现状", card)
        self.assertNotIn("## 项目档案：A", card)
        self.assertEqual(worker.worker_env(t)["TICKETD_PROJECT_ARCHIVE"], str(projects.archive_path("B")))
        # 第一轮（任务卡已经带了摘要）不重复
        first = worker.compose_card(t, [], inputs, include_assignment=True, con=self.con)
        self.assertEqual(first.count("## 项目档案：B"), 1)

    def test_reassign_to_none_queues_notice(self):
        from ticketd import worker
        tid, _ = self.ticket()
        projects.reassign(self.con, tid, None)
        inputs = self.pending(tid)
        self.assertEqual([i["kind"] for i in inputs], ["project_brief"])
        self.assertIn("不再属于任何项目", inputs[0]["text"])
        t = core.get(self.con, tid)
        card = worker.compose_card(t, [], inputs, include_assignment=False, con=self.con)
        self.assertIn("不再属于任何项目", card)
        self.assertNotIn("## 项目档案", card)
        self.assertNotIn("TICKETD_PROJECT_ARCHIVE", worker.worker_env(t))

    def test_reassign_merge_never_replaces_status(self):
        tid, _ = self.ticket(result=_result(1, dec="- 用蓝色 —— 好看", status="蓝色版完成"))
        core.add_report(self.con, tid, "ready", "做完了")
        self.assertEqual(self.status("A"), ["蓝色版完成"])
        projects.reassign(self.con, tid, "B")
        self.assertEqual(self.status("B"), ["乙的现状"])
        self.assertIn("用蓝色", self.text("B"))
        self.assertTrue(any(l.startswith("- %s " % tid) for l in projects.parse(self.text("B"))["sections"]["相关工单"]))
        self.assertEqual(len(self.events(tid, "project_status_skipped")), 1)

    def test_reassign_merge_does_not_make_ticket_last_merger(self):
        # 改归属合并的结果.md 是对着 A 写的：不能让它成为 B 的「最近合并」，否则之后不改结果.md 再报 ready 会绕过版本检查
        tid, wd = self.ticket(result=_result(1, dec="- 用蓝色 —— 好看", status="蓝色版完成"))
        core.add_report(self.con, tid, "ready", "做完了")
        projects.reassign(self.con, tid, "B")
        self.assertEqual(projects.parse(self.text("B"))["last_merge"], "T0099")
        self.con.execute("UPDATE inputs SET status='delivered' WHERE ticket_id=?", (tid,))  # 新摘要已送达
        with self.assertRaises(core.TicketError):
            projects.check_result(Path(wd) / "结果.md", projects.archive_path("B"), tid)
        core.add_report(self.con, tid, "ready", "又做完了")  # 绕过 worker 侧检查直接报
        self.assertEqual(self.status("B"), ["乙的现状"])

    def test_same_round_reassign_then_ready_keeps_new_status(self):
        # 结果.md 是对着 A 写的；版本号碰巧和 B 当前版本相同（2），也不能覆盖 B 的现状
        projects.write_archive(self.con, "A", lambda t: _merge(t, tid="T0098"))
        tid, wd = self.ticket(result=_result(2, dec="- 用红色 —— 醒目", status="A 的新现状"))
        spool = os.path.join(wd, ".reports")
        core.write_spool_project(spool, "B")
        core.write_spool(spool, "ready", "做完了")
        self.assertEqual(core.ingest_spool(self.con, tid, spool), 2)
        self.assertEqual(self.con.execute("SELECT project FROM tickets WHERE id=?", (tid,)).fetchone()[0], "B")
        self.assertEqual(self.status("B"), ["乙的现状"])
        self.assertIn("用红色", self.text("B"))
        self.assertEqual(len(self.events(tid, "project_status_skipped")), 1)
        self.assertNotIn("用红色", self.text("A"))

    def test_stale_base_ready_does_not_replace_status(self):
        tid, _ = self.ticket(project="B", result=_result(1, dec="- 决定甲", status="过期的现状"))
        core.add_report(self.con, tid, "ready", "做完了")
        self.assertEqual(self.status("B"), ["乙的现状"])
        self.assertIn("决定甲", self.text("B"))
        self.assertEqual(self.events(tid, "project_status_skipped"), ["基于版本 1，档案当前版本 2"])

    def test_current_base_or_own_merge_replaces_status(self):
        tid, wd = self.ticket(project="B", result=_result(2, status="新现状一"))
        core.add_report(self.con, tid, "ready", "做完了")
        self.assertEqual(self.status("B"), ["新现状一"])
        # 追问轮：版本是自己上一次 ready 抬高的，照旧替换
        with open(os.path.join(wd, "结果.md"), "w", encoding="utf-8") as f:
            f.write(_result(2, status="新现状二"))
        core.add_report(self.con, tid, "ready", "改好了")
        self.assertEqual(self.status("B"), ["新现状二"])
        self.assertEqual(self.events(tid, "project_status_skipped"), [])


if __name__ == "__main__":
    unittest.main()
