from __future__ import annotations

import unittest

from helpers import TicketdTestCase

from ticketd import config, executors, paradigms


class ParadigmsTest(TicketdTestCase):
    def _local(self, name, text):
        d = config.home() / "paradigms"
        d.mkdir(parents=True, exist_ok=True)
        (d / (name + ".md")).write_text(text, encoding="utf-8")

    def test_every_shipped_paradigm_has_name_and_when(self):
        items = paradigms.load()
        self.assertEqual(len(items), 10)
        for p in items:
            self.assertEqual(p.name, p.path.stem)
            self.assertTrue(p.when.strip(), p.name)

    def test_index_fits_budget(self):
        text = paradigms.index_text()
        self.assertLessEqual(len(text.encode("utf-8")), 1500)
        self.assertTrue(text.startswith("## 工作范式（索引；需要时用 Read 读正文，任务卡点名的先读）"))
        shipped = str(config.REPO / "prompts" / "paradigms")
        self.assertEqual(text.count(shipped), 1)  # 目录只写一次，条目只写名字：大小不随安装路径变长
        for p in paradigms.load():
            self.assertIn("- %s：%s" % (p.name, p.when), text)

    def test_index_size_does_not_grow_with_install_path(self):
        import shutil
        from unittest import mock
        deep = self.tmp / ("很长的安装目录" * 12) / "app" / "versions" / "9.9.9"
        shutil.copytree(config.REPO / "prompts" / "paradigms", deep / "prompts" / "paradigms")
        with mock.patch.object(config, "REPO", deep):
            text = paradigms.index_text()
            self.assertEqual(len(paradigms.load()), 10)
        self.assertLessEqual(len(text.encode("utf-8")), 1500)

    def test_local_override_wins(self):
        self._local("tdd", "---\nname: tdd\nwhen: 本机\n---\n正文\n")
        self._local("mine", "---\nname: mine\nwhen: 自己的\n---\n正文\n")
        by = {p.name: p for p in paradigms.load()}
        self.assertEqual(by["tdd"].when, "本机")
        self.assertEqual(by["tdd"].path, config.home() / "paradigms" / "tdd.md")
        self.assertEqual(paradigms.path_of("tdd"), by["tdd"].path)
        self.assertIn("mine", paradigms.index_text())
        self.assertIsNone(paradigms.path_of("nope"))

    def test_bad_frontmatter_is_skipped(self):
        self._local("bad", "没有 frontmatter\n")
        self.assertNotIn("bad", [p.name for p in paradigms.load()])

    def test_prompt_text_appends_index(self):
        for name in ("claude", "codex"):
            self.assertTrue(executors.prompt_text(name).endswith(paradigms.index_text()), name)

    def test_pick_code_frontend_app(self):
        self.assertEqual(paradigms.pick("code", "做个记账小工具", "要有网页界面"),
                         ["change-grading", "tdd", "review", "honest-delivery", "frontend-components", "fullstack-split"])

    def test_pick_non_code_is_empty(self):
        self.assertEqual(paradigms.pick("media", "海报", "做个网页风格的海报"), [])
        self.assertEqual(paradigms.pick(None, "x", "修 bug"), [])

    def test_pick_bug(self):
        self.assertIn("root-cause", paradigms.pick("code", "修 bug", "登录报错"))

    def test_pick_normalizes_width_and_case(self):
        self.assertIn("frontend-components", paradigms.pick("code", "x", "用 ＲＥＡＣＴ 写"))
        self.assertIn("privacy", paradigms.pick("code", "x", "推到 GitHub"))

    def test_pick_ascii_keywords_need_word_boundaries(self):
        got = paradigms.pick("code", "build the project", "improve the specific mapping, quick guide, apply it")
        for n in ("privacy", "frontend-components", "fullstack-split", "spec-first"):
            self.assertNotIn(n, got)
        got = paradigms.pick("code", "fix the UI", "open a PR")
        self.assertIn("frontend-components", got)
        self.assertIn("privacy", got)
        self.assertIn("fullstack-split", paradigms.pick("code", "x", "write an app, ok"))

    def test_card_section(self):
        self.assertEqual(paradigms.card_section([]), "")
        text = paradigms.card_section(["tdd"])
        self.assertTrue(text.startswith("## 本单建议先读的工作范式"))
        self.assertIn("- tdd：%s" % paradigms.path_of("tdd"), text)


if __name__ == "__main__":
    unittest.main()
