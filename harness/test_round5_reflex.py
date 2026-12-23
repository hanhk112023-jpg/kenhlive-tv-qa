#!/usr/bin/env python3
"""Offline mock unit tests for round 5 deterministic reflexes & gates:
- MISSION_IPTV_MINI_GUIDE (happy path, fallback, OSD hides midway, never opens,
  BACK fails to close, AI cloud bypass)
- MISSION_PHIM_EPISODE_PICKER_AND_FAVORITE (multi-episode card search, grid
  scroll, dialogServersRow/dialogEpisodesGrid detection via all_ids, BACK close
  verification, never opens, AI cloud bypass)
- AndroidTVDevice.dump_ui_state() collects all_ids including non-focusable
  RecyclerView nodes.
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

HARNESS_DIR = os.path.dirname(os.path.abspath(__file__))
if HARNESS_DIR not in sys.path:
    sys.path.insert(0, HARNESS_DIR)

import autonomous_ai_qa as qa


def _make_suite():
    tmp = tempfile.mkdtemp(prefix="kl_r5_test_")
    try:
        suite = qa.AutonomousQASuite(out_dir=tmp, serial="mock")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return suite


def _make_mission(suite, name):
    for m in suite.missions:
        if m.name == name:
            return m
    raise AssertionError(f"Mission not found: {name}")


def _state_player_hidden():
    return {
        "activity": "com.kenhlive.tv/.PlayerActivity",
        "focused_sig": "playerView#[0,0][1920,1080]",
        "focused_text": "",
        "focusable_nodes": [{"id": "playerView", "text": "", "bounds": "[0,0][1920,1080]", "focused": True}],
        "all_visible_texts": [],
        "all_ids": ["playerview"],
        "ui_summary": "[FOCUSED] playerView ('') [0,0][1920,1080]",
        "has_dialog": False,
        "video_motion_playing": True,
    }


def _state_player_osd(focused_id="qualityBtn", focused_text="Cài đặt"):
    return {
        "activity": "com.kenhlive.tv/.PlayerActivity",
        "focused_sig": f"{focused_id}#[1000,900][1200,980]",
        "focused_text": focused_text,
        "focusable_nodes": [
            {"id": "backBtn", "text": "Quay lại", "bounds": "[48,40][120,112]", "focused": focused_id == "backBtn"},
            {"id": "channelListBtn", "text": "Danh sách kênh", "bounds": "[800,900][980,980]", "focused": focused_id == "channelListBtn"},
            {"id": "qualityBtn", "text": "Cài đặt", "bounds": "[1000,900][1200,980]", "focused": focused_id == "qualityBtn"},
        ],
        "all_visible_texts": [
            ("channelListBtn", "Danh sách kênh"),
            ("qualityBtn", "Cài đặt"),
        ],
        "all_ids": ["topoverlay", "channellistbtn", "qualitybtn", "backbtn"],
        "ui_summary": (
            f"          channelListBtn ('Danh sách kênh') [800,900][980,980]\n"
            f"[FOCUSED] {focused_id} ('{focused_text}') [1000,900][1200,980]"
        ),
        "has_dialog": False,
        "video_motion_playing": True,
    }


def _state_sidebar_open(focused_bounds="[1114,420][1872,550]", names=("QA Kênh 1", "QA Kênh 2", "QA Kênh 3")):
    texts = [("overlayChannelName", n) for n in names]
    return {
        "activity": "com.kenhlive.tv/.PlayerActivity",
        "focused_sig": f"view#{focused_bounds}",
        "focused_text": "",
        "focusable_nodes": [{"id": "", "text": "", "bounds": focused_bounds, "focused": True}],
        "all_visible_texts": texts,
        "all_ids": ["channelsidebar", "sidebarchannellist", "overlaychannelname"],
        "ui_summary": f"[FOCUSED] view ('') {focused_bounds}",
        "has_dialog": False,
        "video_motion_playing": True,
    }


def _run_sim(suite, mission, step_fn):
    actions = []
    cur_state = step_fn(None, None, 0)
    while mission.steps_executed < mission.max_steps:
        mission.steps_executed += 1
        suite._scan_mission_evidence(mission, cur_state, cur_state["activity"])
        with patch.object(suite.brain, "chat_turn", side_effect=AssertionError("AI cloud must not be called")):
            dec = suite.brain.decide_mission_action(mission, cur_state)
        act = (dec["action_type"], dec["action_param"])
        actions.append(act)
        if act[0] == "COMPLETE_MISSION":
            break
        cur_state = step_fn(cur_state, act, mission.steps_executed)
    gate, findings = suite._check_mission_end_gates(mission)
    return actions, gate, findings


class Round5ReflexTests(unittest.TestCase):
    def test_miniguide_happy_path_via_enter_and_back_close(self):
        suite = _make_suite()
        m = _make_mission(suite, "MISSION_IPTV_MINI_GUIDE")
        panel = {"open": False, "idx": 0}

        def step(prev, act, n):
            if act == ("KEY", "ENTER"):
                panel["open"] = True
                panel["idx"] = 0
            elif panel["open"] and act == ("KEY", "DPAD_DOWN"):
                panel["idx"] = 1
            elif panel["open"] and act == ("KEY", "BACK"):
                panel["open"] = False
            if panel["open"]:
                b = "[1114,420][1872,550]" if panel["idx"] == 0 else "[1114,556][1872,686]"
                return _state_sidebar_open(focused_bounds=b)
            return _state_player_hidden()

        actions, gate, findings = _run_sim(suite, m, step)
        self.assertEqual(actions[0], ("WAIT", "4.5"))
        self.assertEqual(actions[1], ("KEY", "ENTER"))
        self.assertEqual(actions[2], ("KEY", "DPAD_DOWN"))
        self.assertEqual(actions[3], ("KEY", "BACK"))
        self.assertEqual(actions[4][0], "COMPLETE_MISSION")
        self.assertTrue(m.evidence.get("miniguide_open_seen"))
        self.assertTrue(m.evidence.get("miniguide_focus_changed"))
        self.assertTrue(m.evidence.get("miniguide_closed_verified"))
        self.assertEqual(gate, "pass")
        self.assertEqual(findings, [])

    def test_miniguide_fallback_dpad_left_and_dpad_up(self):
        suite = _make_suite()
        m = _make_mission(suite, "MISSION_IPTV_MINI_GUIDE")
        panel = {"open": False}

        def step(prev, act, n):
            if act == ("KEY", "DPAD_LEFT"):
                panel["open"] = True
            elif panel["open"] and act == ("KEY", "BACK"):
                panel["open"] = False
            return _state_sidebar_open() if panel["open"] else _state_player_hidden()

        actions, gate, findings = _run_sim(suite, m, step)
        self.assertIn(("KEY", "ENTER"), actions)
        self.assertIn(("WAIT", "1.5"), actions)
        self.assertIn(("KEY", "DPAD_LEFT"), actions)
        self.assertIn(("KEY", "DPAD_DOWN"), actions)
        self.assertIn(("KEY", "DPAD_UP"), actions)
        self.assertIn(("KEY", "BACK"), actions)
        self.assertEqual(actions[-1][0], "COMPLETE_MISSION")
        self.assertEqual(gate, "pass")
        self.assertEqual(findings, [])

    def test_miniguide_osd_hides_midway_recovers_cleanly(self):
        suite = _make_suite()
        m = _make_mission(suite, "MISSION_IPTV_MINI_GUIDE")
        sim = {"mode": "hidden"}

        def step(prev, act, n):
            if act == ("WAIT", "4.5"):
                # OSD transiently still visible when dump happens at step 2
                sim["mode"] = "osd"
            elif sim["mode"] == "osd" and act == ("KEY", "DPAD_LEFT"):
                # Simulate OSD auto-hiding right before the key landed and NOT
                # opening panel yet (worst-case transient race)
                sim["mode"] = "hidden"
            elif sim["mode"] == "hidden" and act == ("KEY", "ENTER"):
                sim["mode"] = "sidebar"
            elif sim["mode"] == "sidebar" and act == ("KEY", "BACK"):
                sim["mode"] = "hidden"
            if sim["mode"] == "osd":
                return _state_player_osd()
            if sim["mode"] == "sidebar":
                return _state_sidebar_open()
            return _state_player_hidden()

        actions, gate, findings = _run_sim(suite, m, step)
        self.assertEqual(actions[1], ("KEY", "DPAD_LEFT"))
        self.assertEqual(actions[2], ("KEY", "ENTER"))
        self.assertIn(("KEY", "BACK"), actions)
        self.assertEqual(actions[-1][0], "COMPLETE_MISSION")
        self.assertEqual(gate, "pass")
        self.assertEqual(findings, [])

    def test_miniguide_never_opens_fails_gate_no_fake_pass(self):
        suite = _make_suite()
        m = _make_mission(suite, "MISSION_IPTV_MINI_GUIDE")

        actions, gate, findings = _run_sim(suite, m, lambda prev, act, n: _state_player_hidden())
        self.assertEqual(actions[-1][0], "COMPLETE_MISSION")
        self.assertNotIn(("KEY", "BACK"), actions)
        self.assertEqual(gate, "fail")
        self.assertEqual(findings[0]["severity"], "HIGH")

    def test_miniguide_open_but_back_never_closes_fails_gate(self):
        suite = _make_suite()
        m = _make_mission(suite, "MISSION_IPTV_MINI_GUIDE")
        panel = {"open": False}

        def step(prev, act, n):
            if act == ("KEY", "ENTER"):
                panel["open"] = True
            return _state_sidebar_open() if panel["open"] else _state_player_hidden()

        actions, gate, findings = _run_sim(suite, m, step)
        self.assertEqual(actions.count(("KEY", "BACK")), 2)
        self.assertEqual(actions[-1][0], "COMPLETE_MISSION")
        self.assertEqual(gate, "fail")
        self.assertIn("BACK", findings[0]["issue"])

    def test_phim_episode_picker_finds_series_scrolls_and_closes(self):
        suite = _make_suite()
        m = _make_mission(suite, "MISSION_PHIM_EPISODE_PICKER_AND_FAVORITE")
        cards = [
            "Ước Nguyện - FHD · Full - 2013",
            "Phim Lẻ 2 - FHD · Full - 2024",
            "Bộ Phim Hay - FHD · Tập 18 - 2026",
        ]
        sim = {"zone": "hero", "card": 0, "scroll": 0, "loading_ticks": 0}

        def step(prev, act, n):
            if sim["zone"] == "hero" and act == ("KEY", "DPAD_DOWN"):
                sim["zone"] = "row"
            elif sim["zone"] == "row" and act == ("KEY", "DPAD_RIGHT"):
                sim["card"] = min(sim["card"] + 1, len(cards) - 1)
            elif sim["zone"] == "row" and act == ("KEY", "ENTER"):
                sim["zone"] = "loading"
                sim["loading_ticks"] = 1
            elif sim["zone"] == "loading":
                sim["zone"] = "picker"
            elif sim["zone"] == "picker" and act == ("KEY", "DPAD_DOWN"):
                sim["scroll"] += 1
            elif sim["zone"] == "picker" and act == ("KEY", "BACK"):
                sim["zone"] = "row"

            if sim["zone"] == "hero":
                return {
                    "activity": "com.kenhlive.tv/.MainActivity",
                    "focused_sig": "btnHeroPlay#[188,680][433,772]",
                    "focused_text": "Xem ngay",
                    "focusable_nodes": [],
                    "all_visible_texts": [("btnHeroPlay", "Xem ngay"), ("btnHeroEpisodes", "Chọn tập")],
                    "all_ids": ["btnheroplay", "btnheroepisodes"],
                    "ui_summary": "[FOCUSED] btnHeroPlay ('Xem ngay')",
                    "has_dialog": False,
                }
            if sim["zone"] == "row":
                txt = cards[sim["card"]]
                return {
                    "activity": "com.kenhlive.tv/.MainActivity",
                    "focused_sig": f"cardRoot#[{100 + sim['card'] * 200},800][{280 + sim['card'] * 200},1050]",
                    "focused_text": txt,
                    "focusable_nodes": [],
                    "all_visible_texts": [("cardRoot", txt)],
                    "all_ids": ["cardroot"],
                    "ui_summary": f"[FOCUSED] cardRoot ('{txt}')",
                    "has_dialog": False,
                }
            if sim["zone"] == "loading":
                return {
                    "activity": "com.kenhlive.tv/.MainActivity",
                    "focused_sig": "NONE",
                    "focused_text": "",
                    "focusable_nodes": [],
                    "all_visible_texts": [],
                    "all_ids": ["dialogepisoderoot", "dialogloading"],
                    "ui_summary": "",
                    "has_dialog": True,
                }
            start = sim["scroll"] + 1
            eps = [f"Tập {i}" for i in range(start, start + 4)]
            return {
                "activity": "com.kenhlive.tv/.MainActivity",
                "focused_sig": f"tvEpisodeName#[500,{400 + sim['scroll'] * 60}][650,{460 + sim['scroll'] * 60}]",
                "focused_text": eps[0],
                "focusable_nodes": [],
                "all_visible_texts": [("tvEpisodeName", e) for e in eps],
                "all_ids": ["dialogepisoderoot", "dialogserversrow", "dialogepisodesgrid", "tvepisodename"],
                "ui_summary": f"[FOCUSED] tvEpisodeName ('{eps[0]}')",
                "has_dialog": True,
            }

        actions, gate, findings = _run_sim(suite, m, step)
        self.assertEqual(gate, "pass")
        self.assertEqual(findings, [])
        self.assertTrue(m.evidence.get("ep_picker_grid_seen"))
        self.assertTrue(m.evidence.get("ep_picker_servers_seen"))
        self.assertTrue(m.evidence.get("ep_picker_focus_changed"))
        self.assertTrue(m.evidence.get("ep_picker_closed_verified"))
        self.assertEqual(m.evidence.get("ep_picker_scrolls"), 4)
        self.assertIn("Tập 18", m.evidence.get("ep_target_label", ""))
        self.assertEqual(actions[-1][0], "COMPLETE_MISSION")

    def test_phim_episode_picker_never_opens_fails_gate(self):
        suite = _make_suite()
        m = _make_mission(suite, "MISSION_PHIM_EPISODE_PICKER_AND_FAVORITE")
        stuck = {
            "activity": "com.kenhlive.tv/.MainActivity",
            "focused_sig": "btnHeroPlay#[188,680][433,772]",
            "focused_text": "Xem ngay",
            "focusable_nodes": [],
            "all_visible_texts": [("btnHeroPlay", "Xem ngay")],
            "all_ids": ["btnheroplay"],
            "ui_summary": "[FOCUSED] btnHeroPlay ('Xem ngay')",
            "has_dialog": False,
        }
        actions, gate, findings = _run_sim(suite, m, lambda prev, act, n: stuck)
        self.assertEqual(actions[-1][0], "COMPLETE_MISSION")
        self.assertEqual(gate, "fail")
        self.assertIn("dialogEpisodesGrid", findings[0]["issue"])

    def test_dump_ui_state_collects_non_focusable_recycler_ids(self):
        dev = object.__new__(qa.AndroidTVDevice)
        dev.adb = "adb"
        dev.pkg = qa.PKG
        sample_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<hierarchy rotation="0">'
            '<node resource-id="com.kenhlive.tv:id/dialogEpisodeRoot" text="" focusable="false" focused="false" bounds="[0,0][1920,1080]">'
            '<node resource-id="com.kenhlive.tv:id/dialogServersRow" text="" focusable="false" focused="false" bounds="[100,200][1800,280]" />'
            '<node resource-id="com.kenhlive.tv:id/dialogEpisodesGrid" text="" focusable="false" focused="false" bounds="[100,300][1800,900]">'
            '<node resource-id="com.kenhlive.tv:id/tvEpisodeName" text="Tập 1" focusable="true" focused="true" bounds="[120,320][260,390]" />'
            '</node></node></hierarchy>'
        )
        with patch.object(qa, "sh", side_effect=["", sample_xml]):
            st = dev.dump_ui_state()
        self.assertIn("dialogserversrow", st["all_ids"])
        self.assertIn("dialogepisodesgrid", st["all_ids"])
        self.assertIn("dialogepisoderoot", st["all_ids"])
        self.assertTrue(st["has_dialog"])
        self.assertEqual(st["focused_text"], "Tập 1")


if __name__ == "__main__":
    unittest.main()
