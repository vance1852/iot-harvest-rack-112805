"""证据引擎规则测试：用合成班次与小型构造场景逐条钉死需求规则。"""

import copy
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from engine import (
    apply_record,
    apply_trace,
    check_arrangement,
    current_scenarios,
    evaluate_route,
    from_snapshot,
    initial_state,
    load_site,
    lashing_for,
    pending_racks,
    plan_next_stop,
    rack_view,
    rebase,
    slot_view,
    to_snapshot,
)


SITE = load_site(json.loads(Path("fixtures/site.json").read_text(encoding="utf-8")))
TRACE = [json.loads(line) for line in Path("fixtures/shift.ndjson").read_text(encoding="utf-8").splitlines()]


def replay(records=None, site=None):
    return apply_trace(site or SITE, TRACE if records is None else records)


class SiteLoadingTests(unittest.TestCase):
    def test_legacy_triple_supported(self):
        legacy = {
            "vehicle": {"id": "V", "slots": ["X"], "side_limit": 10, "front_slots": [], "front_min": 0},
            "racks": [["Z", 12, "D9"]],
        }
        site = load_site(legacy)
        self.assertEqual(site["racks"]["Z"], {
            "id": "Z", "mass": 12, "destination": "D9", "allowed_slots": ["X"]})

    def test_full_trace_replays(self):
        state = replay()
        self.assertEqual(state["cursor"], len(TRACE))


class LashingEvidenceTests(unittest.TestCase):
    def test_three_elements_required(self):
        state = replay()
        # S1: strap(S1,A,LF,1) 带标号、车位与设备固定读回 -> 认领；
        # A 随后在 D1 实际卸走，会话关闭，审计视图仍应查到这次已认领的绑扎。
        a_lashing = lashing_for(state, "A", include_closed=True)
        self.assertEqual([item["strap"] for item in a_lashing], ["S1"])
        self.assertTrue(a_lashing[0]["confirmed"])
        self.assertIn("尚无拉力旁证", a_lashing[0]["warnings"])  # 缺拉力不否定固定
        # 在途视图默认不含已关闭会话
        self.assertEqual(lashing_for(state, "A"), [])

    def test_ack_and_forceless_are_not_fixing(self):
        state = replay()
        # S2 只有 ack + 无车位的 force + 迟到拉力，没有 strap 固定事件 -> 不认领
        self.assertEqual(lashing_for(state, "B"), [])
        orphan_straps = {item["strap"] for item in state["late_orphans"]}
        self.assertIn("S2", orphan_straps)
        self.assertTrue(any(item["code"] == "ack_without_fixing" for item in state["discrepancies"]))

    def test_late_force_binds_to_original_epoch_only(self):
        state = initial_state(SITE)
        for record in [
            {"cursor": 1, "event": "strap", "values": ["S9", "A", "LF", 1]},
            {"cursor": 2, "event": "offline", "values": ["reader", 1]},
            {"cursor": 3, "event": "online", "values": ["reader", 2]},
            # 压带位置复用：S9 在新纪元固定另一件
            {"cursor": 4, "event": "strap", "values": ["S9", "B", "LR", 2]},
            # 旧设备掉线补传纪元 1 的拉力，只能归到当时那次 A@LF 固定
            {"cursor": 5, "event": "strap_late", "values": ["S9", 1, 560]},
        ]:
            apply_record(state, record)
        epoch1 = state["strap_sessions"][("S9", 1)]
        epoch2 = state["strap_sessions"][("S9", 2)]
        self.assertEqual(epoch1["force"], 560)
        self.assertIsNone(epoch2["force"])
        self.assertEqual(epoch1["slot"], "LF")
        self.assertEqual(epoch2["slot"], "LR")

    def test_force_without_position_is_orphan(self):
        state = initial_state(SITE)
        apply_record(state, {"cursor": 1, "event": "force", "values": ["strap", "SX", 400, 1]})
        self.assertEqual(len(state["late_orphans"]), 1)
        self.assertEqual(lashing_for(state, "A"), [])


class SlotConservatismTests(unittest.TestCase):
    def test_outer_scan_keeps_inner_slot_held(self):
        state = replay()
        # frame_stack C/D@RF + D 曾明确在 RR，纠正后 C 离车：
        # D 仍可能占 RF 或 RR，两槽都 held，不得挪用
        d_view = rack_view(state, "D")
        self.assertEqual(d_view["location"], "uncertain")
        self.assertEqual(d_view["slots"], ["RF", "RR"])
        for slot in ("RF", "RR"):
            self.assertEqual(slot_view(state, slot)["status"], "held")
            self.assertIn("D", slot_view(state, slot)["racks"])

    def test_held_slot_cannot_be_reassigned(self):
        state = replay()
        plan = plan_next_stop(state)
        # 重布置搜索不得把别的架放进 held 的 RF/RR
        for step in plan["steps"]:
            if step["op"] == "reposition":
                self.assertNotIn(step["to_slot"], ("RF", "RR"))

    def test_equal_mass_cannot_distinguish(self):
        site = copy.deepcopy(SITE)
        site["racks"]["C"]["mass"] = 270  # 与 D 同质量
        state = initial_state(site)
        for record in [
            {"cursor": 1, "event": "scan", "values": ["C", "RF"]},
            {"cursor": 2, "event": "scan", "values": ["D", "RR"]},
            {"cursor": 3, "event": "weigh", "values": ["V1", [0, 0, 270, 270]]},
            {"cursor": 4, "event": "frame_stack", "values": ["C", "D", "RF"]},
        ]:
            apply_record(state, record)
        # 称重同质量无法区分，D 两处可能
        self.assertEqual(rack_view(state, "D")["slots"], ["RF", "RR"])
        self.assertTrue(slot_view(state, "RF")["held"])

    def test_conflicting_scans_downgrade_to_held(self):
        state = initial_state(SITE)
        apply_record(state, {"cursor": 1, "event": "scan", "values": ["A", "LF"]})
        apply_record(state, {"cursor": 2, "event": "scan", "values": ["B", "LF"]})
        view = slot_view(state, "LF")
        self.assertEqual(view["status"], "held")
        self.assertEqual(view["racks"], ["A", "B"])


class WeighAndLimitTests(unittest.TestCase):
    def test_weigh_mismatch_is_flagged(self):
        state = initial_state(SITE)
        apply_record(state, {"cursor": 1, "event": "scan", "values": ["A", "LF"]})
        apply_record(state, {"cursor": 2, "event": "weigh", "values": ["V1", [999, 0, 0, 0]]})
        self.assertTrue(any(item["code"] == "weigh_mass_mismatch" for item in state["discrepancies"]))

    def test_pickup_arrangement_passes(self):
        state = replay()
        assignment = {"A": "LF", "B": "LR", "C": "RF", "D": "RR"}
        self.assertEqual(check_arrangement(state, assignment), [])

    def test_side_and_front_limits(self):
        state = replay()
        # 双后槽 380+270=650 不超限；把 450 也塞左 -> 左 830 仍过；构造超限
        heavy = {"A": "LF", "B": "LR", "C": "RF"}  # 左 830, 右 240, 前 690
        self.assertFalse(any(v["code"] == "side_limit" for v in check_arrangement(state, heavy)))
        over = {"A": "LF", "B": "LR", "C": "LR"}  # LR 双占
        codes = {v["code"] for v in check_arrangement(state, over)}
        self.assertIn("slot_double_use", codes)
        front_fail = check_arrangement(state, {"D": "RR"})
        self.assertIn("front_min", {v["code"] for v in front_fail})

    def test_route_evaluation_covers_every_stop_and_scenario(self):
        state = replay()
        evaluation = evaluate_route(state)
        # 班次末尾 A、C 已离车，D 待证（RF/RR 两工况），前轴已凑不够 front_min：
        # 系统必须如实报险，而不是假设 D 已固定。
        pickup = next(s for s in evaluation["stages"] if s["stage"] == "pickup")
        self.assertFalse(pickup["feasible"])
        self.assertTrue(any(v["code"] == "front_min" for v in pickup["violations"]))
        after_d1 = next(s for s in evaluation["stages"] if s.get("stop") == "D1")
        self.assertFalse(after_d1["feasible"])
        self.assertTrue(any(v["code"] == "front_min" for v in after_d1["violations"]))
        # D 有两个可能位置 -> 每个卸货段都按两个工况校核
        self.assertEqual(after_d1["scenarios"], 2)
        stage_stops = [s.get("stop") for s in evaluation["stages"] if s["stage"] == "after_unload"]
        self.assertEqual(stage_stops, state["route"])

    def test_healthy_pickup_passes_before_any_unload(self):
        # 只放到装车完成（cursor 9 称重）时，四架各就各位，限值全部满足
        state = apply_trace(SITE, TRACE[:9])
        evaluation = evaluate_route(state)
        self.assertTrue(evaluation["stages"][0]["feasible"])

    def test_allowed_slots_enforced(self):
        state = replay()
        violations = check_arrangement(state, {"D": "LF"})  # D 只允许 RF/RR
        self.assertIn("slot_not_allowed", {v["code"] for v in violations})

    def test_face_accessibility(self):
        site = copy.deepcopy(SITE)
        site["vehicle"]["stop_faces"] = {"D2": ["tail"]}  # 只开尾门
        state = apply_trace(site, TRACE)
        violations = check_arrangement(state, {"B": "LR"}, stop="D2")  # tail 可达
        self.assertFalse(any(v["code"] == "face_not_reachable" for v in violations))
        blocked = check_arrangement(state, {"B": "LF"}, stop="D2")    # side 不可达
        self.assertIn("face_not_reachable", {v["code"] for v in blocked})


class UnloadAndCorrectionTests(unittest.TestCase):
    def test_unload_receipt_only_removes_named_rack(self):
        state = replay()
        # A 在 D1 被实际卸走；其余架仍需查真实位置
        self.assertEqual(state["racks"]["A"]["delivered"]["stop"], "D1")
        self.assertIsNone(state["racks"]["B"]["delivered"])
        self.assertEqual(slot_view(state, "LF")["status"], "empty")

    def test_correction_swaps_claimed_rack_and_keeps_audit_trail(self):
        state = replay()
        statuses = [(h["id"], h["rack"], h["status"]) for h in state["handovers"]]
        self.assertIn(("H1", "D", "corrected"), statuses)
        correction = next(h for h in state["handovers"] if h["status"] == "correction")
        self.assertEqual((correction["rack"], correction["party"]), ("C", "H1"))
        # C 实签走且与目的点 D2 不符 -> 误交
        self.assertEqual(state["racks"]["C"]["delivered"]["stop"], "D1")
        self.assertEqual(state["racks"]["C"]["misdelivery"]["actual"], "D1")
        # D 没有实物卸架回执，仍在途待证
        self.assertIsNone(state["racks"]["D"]["delivered"])
        self.assertEqual(rack_view(state, "D")["location"], "uncertain")

    def test_unaffected_rack_continues_to_next_stop(self):
        state = replay()
        b_view = rack_view(state, "B")
        self.assertEqual(b_view["location"], "confirmed")
        self.assertEqual(b_view["slots"], ["LR"])

    def test_pending_racks_listed(self):
        state = replay()
        pending = {item["rack"]: item["reasons"] for item in pending_racks(state)}
        self.assertIn("D", pending)
        self.assertIn("位置待证", pending["D"])
        # B 无任何有效绑扎
        self.assertIn("B", pending)
        self.assertTrue(any("绑扎" in reason for reason in pending["B"]))


class PlanningTests(unittest.TestCase):
    def test_plan_verifies_before_unloading_uncertain_rack(self):
        state = replay()
        plan = plan_next_stop(state)
        self.assertEqual(plan["stop"], "D1")
        ops = [step["op"] for step in plan["steps"]]
        # D 位置待证（RR 签收被纠正、RF 有叠放证据）：先核验再动作，不得直接卸
        self.assertIn("verify_location", ops)
        # D1 之后只剩 B、D，前轴/限值需重新布置；找不到才人工告警
        self.assertTrue({"reposition", "manual_alert"} & set(ops))

    def test_release_stack_when_inner_rack_blocked(self):
        # 独立构造：外层架未交货、内层架本点要卸 -> 必须先松开叠放，
        # 且未交货的外层架保留可恢复位与重绑空间
        state = initial_state(SITE)
        for record in [
            {"cursor": 1, "event": "scan", "values": ["C", "RF"]},
            {"cursor": 2, "event": "scan", "values": ["D", "RR"]},
            {"cursor": 3, "event": "frame_stack", "values": ["C", "D", "RF"]},
            {"cursor": 4, "event": "unload_request", "values": ["D1", ["D"]]},
        ]:
            apply_record(state, record)
        plan = plan_next_stop(state)
        release = next(step for step in plan["steps"] if step["op"] == "release_stack")
        self.assertEqual((release["outer"], release["inner"], release["slot"]), ("C", "D", "RF"))

    def test_plan_holds_slots_and_finds_rearrangement(self):
        state = replay()
        plan = plan_next_stop(state)
        repositions = [s for s in plan["steps"] if s["op"] == "reposition"]
        # held 的 RF/RR 只许待证架 D 自己使用，别的架不得挪入
        for step in repositions:
            if step["rack"] != "D":
                self.assertNotIn(step["to_slot"], ("RF", "RR"))
        # B 可移到 LF：380 >= front_min，且左 380 <= side_limit
        b_moves = [s for s in repositions if s["rack"] == "B"]
        if b_moves:
            self.assertEqual(b_moves[0]["to_slot"], "LF")

    def test_search_returns_none_when_no_legal_layout(self):
        site = copy.deepcopy(SITE)
        site["vehicle"]["front_min"] = 500  # 剩 D(270) 永远凑不够
        state = apply_trace(site, TRACE)
        plan = plan_next_stop(state)
        self.assertFalse(plan["feasible"])
        self.assertIn("manual_alert", [s["op"] for s in plan["steps"]])


class SnapshotAndRebaseTests(unittest.TestCase):
    def test_snapshot_roundtrip(self):
        state = replay()
        restored = from_snapshot(to_snapshot(state))
        self.assertEqual(
            {slot: slot_view(state, slot) for slot in SITE["vehicle"]["slots"]},
            {slot: slot_view(restored, slot) for slot in SITE["vehicle"]["slots"]},
        )
        self.assertEqual(pending_racks(state), pending_racks(restored))
        # 快照是普通 JSON 可序列化对象
        json.dumps(to_snapshot(state), ensure_ascii=False)

    def test_rebase_new_vehicle_keeps_actual_loading_state(self):
        state = replay()
        new_site = copy.deepcopy(SITE)
        new_site["vehicle"]["id"] = "V2"
        new_site["vehicle"]["front_min"] = 200
        new_site["vehicle"]["side_limit"] = 900
        new_route = ["D2"]
        rebased = rebase(state, new_site, new_route)
        self.assertEqual(rebased["site"]["vehicle"]["id"], "V2")
        self.assertEqual(rebased["route"], ["D2"])
        # 实际交付事实随车带走
        self.assertIsNotNone(rebased["racks"]["A"]["delivered"])
        self.assertIsNotNone(rebased["racks"]["C"]["delivered"])
        # 待证架仍待证，限值按新车重新校核
        self.assertIn("D", {item["rack"] for item in pending_racks(rebased)})
        evaluation = evaluate_route(rebased)
        self.assertTrue(all(isinstance(s["feasible"], bool) for s in evaluation["stages"]))

    def test_rebase_drops_slots_absent_from_new_vehicle(self):
        state = replay()
        new_site = copy.deepcopy(SITE)
        new_site["vehicle"]["slots"] = ["LF", "LR"]
        new_site["vehicle"]["sides"] = [["LF", "LR"]]
        new_site["vehicle"]["front_slots"] = ["LF"]
        new_site["vehicle"]["slot_access"] = {"LF": "side", "LR": "tail"}
        rebased = rebase(state, new_site, ["D2"])
        self.assertEqual(set(rebased["slots"]), {"LF", "LR"})
        # D 的候选槽 RF/RR 在新车不存在 -> unknown，绝不臆造位置
        self.assertEqual(rack_view(rebased, "D")["location"], "unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
