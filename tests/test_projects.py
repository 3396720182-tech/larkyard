from __future__ import annotations

import unittest

import helpers  # noqa: F401  （把仓库根目录放进 sys.path）

from ticketd import projects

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

    def test_brief_budget_and_priority(self):
        status = "\n".join("现状第 %d 行" % i for i in range(1, 41))
        text = _merge(_new(), decisions=[("决定 %d 的内容写得长一点" % i, "因为第 %d 个原因" % i)
                                         for i in range(1, 61)],
                      bans=["禁区 %d：不要这样做" % i for i in range(1, 11)], status=status)
        b = projects.brief(text, "/tmp/项目/控制台/档案.md")
        self.assertLessEqual(len(b.encode("utf-8")), projects.BRIEF_MAX)
        self.assertTrue(b.startswith("## 项目档案：控制台（背景，不是需求；和用户原话冲突时以原话为准）\n版本：2\n"))
        for i in range(1, 11):
            self.assertIn("禁区 %d：不要这样做" % i, b)
        self.assertIn("现状第 1 行", b)
        cut = b.index("…（全文见档案）")
        self.assertGreater(cut, b.index("D60 决定 60"))  # 新的在前，截断在决定部分
        self.assertNotIn("D1 决定 1 的", b)
        self.assertIn("/tmp/项目/控制台/档案.md", b)
        self.assertIn("相关工单 1 张", b)
        self.assertIn(projects.RESULT_FORMAT, b)
        self.assertIn("基于档案版本：2", b)
        # 预算再小的档案也不超：禁区本身就很长时同样截断
        huge = _merge(_new(), bans=["很长的禁区 %d " % i + "啊" * 80 for i in range(40)])
        self.assertLessEqual(len(projects.brief(huge, "/tmp/a.md").encode("utf-8")), projects.BRIEF_MAX)

    def test_non_ready_only_updates_ticket_line(self):
        base = _merge(_new(), decisions=[("用 SQLite", "零依赖")], status="现状 A")
        out = _merge(base, tid="T0002", outcome="failed", decisions=[("别的", "")],
                     bans=["别的禁区"], status="现状 B", overturn=[("D1", "x")])
        a, b = projects.parse(base), projects.parse(out)
        self.assertEqual(b["version"], a["version"] + 1)
        for name in ("现状", "禁区", "已定的决定", "现状历史"):
            self.assertEqual(b["sections"][name], a["sections"][name], name)
        self.assertEqual(b["sections"]["相关工单"], [
            "- T0001 测试：ready（/tmp/w/结果.md）",
            "- T0002 测试：failed（/tmp/w/结果.md）",
        ])
        # 同一张单再报一次结果：行被替换，不重复
        c = projects.parse(_merge(out, tid="T0002", outcome="dropped"))
        self.assertEqual(c["sections"]["相关工单"][1], "- T0002 测试：dropped（/tmp/w/结果.md）")
        self.assertEqual(len(c["sections"]["相关工单"]), 2)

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


if __name__ == "__main__":
    unittest.main()
