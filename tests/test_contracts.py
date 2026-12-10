"""共享契约（contracts/，openspec add-shared-contracts，平台路线图 P1-1）：ticketd 的常量和契约文件逐项一致。

运行时不读契约文件。改了常量没改契约（或者反过来），这里报；bridge 那边由 bridge/tests/unit/contracts/ 对照。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from helpers import REPO, TicketdTestCase


def _load(name):
    return json.loads((REPO / "contracts" / (name + ".json")).read_text(encoding="utf-8"))


def _pairs(xs):
    return {tuple(x) for x in xs}


class ContractFilesTest(TicketdTestCase):
    def test_files_parse_and_have_version(self):
        for name in ("bridge-log", "heartbeat"):
            d = _load(name)
            self.assertIsInstance(d.get("version"), int, name)
            self.assertGreaterEqual(d["version"], 1, name)

    def test_readme_lists_every_contract(self):
        text = (REPO / "contracts" / "README.md").read_text(encoding="utf-8")
        for name in ("bridge-log.json", "heartbeat.json", "ticketd/telemetry_schema.json"):
            self.assertIn(name, text)


class BridgeLogContractTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        self.c = _load("bridge-log")

    def test_constants_match(self):
        from ticketd import bridge
        self.assertEqual(_pairs(bridge.ONLINE_EVENTS), _pairs(self.c["online"]))
        self.assertEqual(tuple(bridge.STARTED_EVENT), tuple(self.c["started"]))
        self.assertEqual(set(bridge.ACTIVITY_PHASES), set(self.c["activity_phases"]))
        self.assertEqual(set(bridge.ACTIVITY_NOISE), _pairs(self.c["noise"]))
        self.assertIn(self.c["pool"]["phase"], bridge.ACTIVITY_PHASES)

    def _logs(self):
        home = Path(os.environ["LARK_CHANNEL_HOME"])
        logs = home / "profiles" / "p1" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (home / "config.json").write_text(json.dumps({"activeProfile": "p1"}))
        return logs / ("bridge-%s.jsonl" % time.strftime("%Y%m%d"))

    def _write(self, lines):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 60))
        self._logs().write_text("\n".join(json.dumps(dict({"ts": ts, "level": "info"}, **d)) for d in lines) + "\n",
                                encoding="utf-8")

    def test_fast_path_message_id(self):
        """快速通道按消息 id 去重：顶层 msgId（trace 上下文）优先，没有就取 _msgId（调用处传的，被保留键改名）。"""
        from ticketd import metrics
        fp = self.c["fast_path"]
        self.assertEqual(fp["message_id"], ["msgId", "_msgId"])
        ph, (fast_ev, main_ev) = fp["phase"], fp["events"]
        self._write([
            {"phase": ph, "event": fast_ev, "msgId": "om_1", "_msgId": "om_1"},
            {"phase": ph, "event": fast_ev, "_msgId": "om_2", "n": 1},
            {"phase": ph, "event": fast_ev, "_msgId": "om_2", "n": 2},  # 同一条消息记了两行（内容不同）只算一次
            {"phase": ph, "event": main_ev, "msgId": "om_3"},
        ])
        self.assertEqual(metrics.fast_path_counts(time.time() - 3600), (2, 1))

    def test_session_cost_reads_contract_events_only(self):
        from ticketd import metrics
        sc = self.c["session_cost"]
        (ep, ee), (up, ue) = sc["enter"], sc["usage"]
        self._write([
            {"phase": ep, "event": ee, "chatId": "oc_a", "chatType": "p2p"},
            {"phase": up, "event": ue, "chatId": "oc_a", "costUsd": 2.5},
            {"phase": ep, "event": ee, "chatId": "oc_b", "chatType": "group"},
            # 文档评论也记 enter：不能把这个群当成私聊
            {"phase": "comment", "event": "enter", "chatId": "oc_b", "chatType": "p2p", "sender": "ou_x"},
            {"phase": up, "event": ue, "chatId": "oc_b", "costUsd": 0.5},
            {"event": "usage", "chatId": "oc_c", "costUsd": 9.0},  # 没有 phase：不认
        ])
        self.assertEqual(metrics.bridge_costs(time.time() - 3600), [("私聊", 2.5), ("群聊 1", 0.5)])

    def test_owner_claim_reads_contract_event_only(self):
        from ticketd import setup
        oc = self.c["owner_claim"]
        ph, ev = oc["event"]
        self.assertGreaterEqual(oc["preview_max"], len("认主人 123456"))
        log = Path(os.environ["LARK_CHANNEL_HOME"]) / "profiles" / "claude" / "logs"
        log.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 1))
        p = log / ("bridge-%s.jsonl" % time.strftime("%Y%m%d"))
        p.write_text(json.dumps({"ts": ts, "phase": "comment", "event": "enter", "sender": "ou_doc",
                                 "preview": "认主人 1234"}) + "\n", encoding="utf-8")
        self.assertIsNone(setup.sender_with_code("claude", "1234", time.time() - 10))
        p.write_text(json.dumps({"ts": ts, "phase": ph, "event": ev, "chatType": "p2p", "sender": "ou_me",
                                 "preview": "认主人 1234"}) + "\n", encoding="utf-8")
        self.assertEqual(setup.sender_with_code("claude", "1234", time.time() - 10), "ou_me")


class HeartbeatContractTest(TicketdTestCase):
    def setUp(self):
        super().setUp()
        self.c = _load("heartbeat")

    def test_enums_match(self):
        from ticketd import console, update, usage
        self.assertEqual(list(update.CODES), self.c["update_codes"])
        self.assertEqual(list(console.PROBLEM_STEPS), self.c["problem_steps"])
        self.assertEqual(console.PROBLEM_CODE_RE.pattern, "^%s$" % self.c["problem_code_re"])
        self.assertEqual(console.TICKET_ID_RE.pattern, "^%s$" % self.c["ticket_re"])
        self.assertEqual(list(usage.CATS), self.c["usage_cats"])

    def test_consent_versions_match(self):
        from ticketd import console
        cc = self.c["consent"]
        self.assertEqual(sorted(console.CONSENTS, key=console._vnum), cc["versions"])
        self.assertEqual(console.CONSENT_VERSION, cc["latest"])
        self.assertEqual(console.PROBLEMS_FROM, cc["problems_from"])
        self.assertEqual(console.USAGE_FROM, cc["usage_from"])

    def test_versions_compare_as_integers(self):
        from ticketd import console
        from unittest import mock
        with mock.patch.dict(console.CONSENTS, {"c9": "x", "c10": "y"}):
            self.assertGreater(console._vnum("c10"), console._vnum("c9"))
            self.assertTrue(console.reports_problems("c10"))
            self.assertTrue(console.reports_usage("c10"))

    def test_negotiation_v2(self):
        from ticketd import console
        self.assertGreaterEqual(self.c["version"], 2)
        self.assertEqual(list(console.OPTIONAL_PARTS), self.c["optional_parts"])
        ue = self.c["unknown_enum"]
        self.assertEqual(ue["value"], "other")
        self.assertIn("other", self.c["update_codes"])
        self.assertIn("other", self.c["problem_steps"])
        self.assertIn("other", self.c["usage_cats"])
        self.assertEqual(ue["format"], self.c["problem_code_re"])

    def test_response_fields(self):
        """客户端读的响应字段都写在契约里（新加一个字段要先在契约里登记）。"""
        import inspect
        from ticketd import console
        src = inspect.getsource(console.send_heartbeat) + inspect.getsource(console._remember_accepts) \
            + inspect.getsource(console._remember_direct)
        read = set(re.findall(r"resp\.get\(\"([a-z_]+)\"\)", src))
        self.assertLessEqual(read, set(self.c["response"]["fields"]), read - set(self.c["response"]["fields"]))

    def test_model_ids(self):
        """直出发给网关的带日期模型 ID 和契约一致（控制台的价目表也对照这一份）。"""
        from ticketd import direct
        self.assertEqual(direct.ARK_IDS, self.c["model_ids"]["ids"])

    def test_heartbeat_schema_version(self):
        from ticketd import console
        self.assertEqual(console.build_heartbeat(self.con)["schema"], self.c["heartbeat_schema"])
