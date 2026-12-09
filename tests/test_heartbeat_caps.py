"""心跳能力协商（openspec heartbeat-caps，平台路线图 P1-3）：请求带 caps，控制台回 accepts，下一次只带控制台认识的可选部分。"""
from __future__ import annotations

import json

from test_console import err
from test_usage_report import UsageBase
from ticketd import console, metrics, update

HB = ("POST", "/api/v1/heartbeat")


def ok(accepts=None):
    body = {"ok": True, "next_in": 300}
    if accepts is not None:
        body["accepts"] = accepts
    return 200, body


class CapsTest(UsageBase):
    def setUp(self):
        super().setUp()
        self.enrolled_as("c3")

    def bodies(self):
        return self.fake.bodies("/api/v1/heartbeat")

    def accepts_kv(self):
        v = metrics.kv_get(self.con, console.ACCEPTS_KEY)
        return json.loads(v) if v else None

    def test_without_accepts_behaves_like_before(self):
        self.fake.routes[HB] = ok()
        self.assertTrue(console.send_heartbeat(self.con)["ok"])
        b = self.bodies()[0]
        self.assertNotIn("caps", b)
        self.assertIn("problems", b)
        self.assertIn("usage", b)
        self.assertIsNone(self.accepts_kv())

    def test_accepts_is_remembered_and_caps_sent_next_time(self):
        self.fake.routes[HB] = ok(["problems", "usage"])
        console.send_heartbeat(self.con)
        self.assertNotIn("caps", self.bodies()[0])
        self.assertEqual(self.accepts_kv(), ["problems", "usage"])
        console.send_heartbeat(self.con)
        b = self.bodies()[1]
        self.assertEqual(b["caps"], list(console.OPTIONAL_PARTS))
        self.assertIn("problems", b)
        self.assertIn("usage", b)

    def test_only_accepted_parts_are_sent_in_one_request(self):
        metrics.kv_set(self.con, console.ACCEPTS_KEY, json.dumps(["problems"]))
        self.fake.routes[HB] = ok(["problems"])
        self.assertTrue(console.send_heartbeat(self.con)["ok"])
        self.assertEqual(len(self.bodies()), 1)
        b = self.bodies()[0]
        self.assertIn("caps", b)
        self.assertIn("problems", b)
        self.assertNotIn("usage", b)

    def test_consent_still_limits_what_is_sent(self):
        self.enrolled_as("c1")
        metrics.kv_set(self.con, console.ACCEPTS_KEY, json.dumps(["problems", "usage"]))
        self.fake.routes[HB] = ok(["problems", "usage"])
        console.send_heartbeat(self.con)
        b = self.bodies()[0]
        self.assertNotIn("problems", b)
        self.assertNotIn("usage", b)

    def test_missing_accepts_clears_memory(self):
        metrics.kv_set(self.con, console.ACCEPTS_KEY, json.dumps(["problems", "usage"]))
        self.fake.routes[HB] = ok()
        console.send_heartbeat(self.con)
        self.assertIsNone(self.accepts_kv())

    def test_unknown_field_with_caps_drops_memory_and_retries_once(self):
        """控制台退回了不认识 caps 的旧版本：删掉记忆、去掉 caps 再发，之后和今天一样。"""
        metrics.kv_set(self.con, console.ACCEPTS_KEY, json.dumps(["problems", "usage"]))
        self.fake.routes[HB] = [err("UnknownField"), ok()]
        self.assertTrue(console.send_heartbeat(self.con)["ok"])
        b0, b1 = self.bodies()
        self.assertIn("caps", b0)
        self.assertNotIn("caps", b1)
        self.assertIn("usage", b1)
        self.assertIsNone(self.accepts_kv())

    def test_unknown_accepts_values_are_ignored(self):
        self.fake.routes[HB] = ok(["problems", "usage", "config", 42, None])
        console.send_heartbeat(self.con)
        self.assertEqual(self.accepts_kv(), ["problems", "usage"])

    def test_bad_accepts_shape_is_ignored(self):
        self.fake.routes[HB] = ok("problems")
        self.assertTrue(console.send_heartbeat(self.con)["ok"])
        self.assertIsNone(self.accepts_kv())

    def test_failed_heartbeat_keeps_memory(self):
        metrics.kv_set(self.con, console.ACCEPTS_KEY, json.dumps(["problems"]))
        self.fake.routes[HB] = err("TooFrequent", 429)
        console.send_heartbeat(self.con)
        self.assertEqual(self.accepts_kv(), ["problems"])


class OtherCodeTest(UsageBase):
    def test_other_is_a_known_code_the_client_never_reports(self):
        self.assertIn("other", update.CODES)
        self.enrolled_as("c3")
        import time
        self.con.execute("INSERT INTO events(ticket_id, kind, code, detail, created_at) VALUES('_ticketd',?,"
                         "'other','x',?)", (update.KIND, time.time()))
        part = console._update_part(self.con, time.time())
        self.assertIsNone(part["last_code"])  # other 只给控制台降级用：客户端记到了也不报


class StatusLineTest(UsageBase):
    def test_status_shows_negotiation(self):
        self.enrolled_as("c3")
        self.assertIn("还没和控制台协商过", "\n".join(console.status_lines(self.con)))
        metrics.kv_set(self.con, console.ACCEPTS_KEY, json.dumps(["problems"]))
        self.assertIn("控制台认识 problems", "\n".join(console.status_lines(self.con)))
