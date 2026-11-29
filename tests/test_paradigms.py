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
        for p in paradigms.load():
            self.assertIn(p.name, text)
            self.assertIn(str(p.path), text)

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


if __name__ == "__main__":
    unittest.main()
