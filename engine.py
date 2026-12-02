"""绑扎、装载与经停拆架的证据引擎。

本模块只有纯逻辑：吃入设备消息（与 feed.py 的回放记录同形），维护一个
保守的证据状态，并给出逐段限值校核与可执行的装卸计划。所有 HTTP 与持久化
在 service.py 中。

证据规则（与 README/需求逐条对应）：

1. 只有「标号 + 动作位置 + 独立固定读回」三者同时成立，才认领一次实际绑扎；
   accepted/ack 只是操作回执，单独不构成证据；拉力读回没有车位时不能定位。
2. 压带位置复用后，迟到的拉力按（设备标号, 纪元）归档，只归当时那次固定。
3. 读码可能只见外层码；同质量的两件在途架称重不能区分。证据不足时槽位置于
   held（可能占用），不得把该槽转给另一订单。
4. 装车方案在接车和每一个已安排卸货点之后都要满足合成车辆限值；位置不确定
   时按所有可能工况校核，任一工况超限即判不可行。
5. 被压架可能要一起松开才卸得出；其中未交货的架保留可恢复位置与重绑空间。
6. 签收后纠正只改该次签收：原签收方拿到可核对的换码记录，其余架继续下一站。
"""

from copy import deepcopy


# ---------------------------------------------------------------------------
# 场地资料
# ---------------------------------------------------------------------------

def load_site(document):
    """归一化场地资料，兼容旧版 [id, mass, destination] 数组写法。"""
    vehicle = document["vehicle"]
    normalized_vehicle = {
        "id": vehicle["id"],
        "slots": list(vehicle["slots"]),
        "slot_capacity": vehicle.get("slot_capacity", 10**9),
        "sides": vehicle.get("sides", [[slot] for slot in vehicle["slots"]]),
        "side_limit": vehicle["side_limit"],
        "front_slots": list(vehicle.get("front_slots", [])),
        "front_min": vehicle.get("front_min", 0),
        "slot_access": dict(vehicle.get("slot_access", {})),
        "stop_faces": dict(vehicle.get("stop_faces", {})),
    }
    racks = {}
    for entry in document["racks"]:
        if isinstance(entry, dict):
            rack = {
                "id": entry["id"],
                "mass": entry["mass"],
                "destination": entry["destination"],
                "allowed_slots": list(entry.get("allowed_slots", normalized_vehicle["slots"])),
            }
        else:  # 旧版三元组
            rack = {
                "id": entry[0],
                "mass": entry[1],
                "destination": entry[2],
                "allowed_slots": list(normalized_vehicle["slots"]),
            }
        racks[rack["id"]] = rack
    stacks = [dict(entry) for entry in document.get("stacks", [])]
    return {"vehicle": normalized_vehicle, "racks": racks, "stacks": stacks}


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------

def initial_state(site):
    """以场地资料建立空班次状态。"""
    return {
        "site": deepcopy(site),
        "cursor": 0,
        "reader": {"mode": "online", "epoch": 0, "offline_since": None},
        # 每槽的显式观察：confirmed/held 由 reconcile 推导，这里只存原始事实
        "slots": {
            slot: {
                "occupant": None,          # 明确在该槽的架
                "possible": set(),         # 可能在该槽的架（证据矛盾/不足）
                "sightings": [],           # (cursor, rack_id)
                "weigh_mass": None,        # 该槽最近一次称重 kg
                "weigh_cursor": None,
                "vacated_by": {},          # rack_id -> 取走时的 cursor
            }
            for slot in site["vehicle"]["slots"]
        },
        "racks": {
            rack_id: {
                "id": rack_id,
                "mass": rack["mass"],
                "destination": rack["destination"],
                "allowed_slots": list(rack["allowed_slots"]),
                "delivered": None,         # {"stop": ..., "cursor": ...}
                "misdelivery": None,       # 实卸点与目的点不一致时记录
            }
            for rack_id, rack in site["racks"].items()
        },
        # 绑带会话：key 为 (strap_id, epoch)
        "strap_sessions": {},
        "late_orphans": [],                 # 找不到会话的迟到拉力
        "stacks": {entry["slot"]: dict(entry) for entry in site["stacks"]},
        "route": [],                        # 按出现顺序的经停点
        "requests": [],                     # 卸货请求事件
        "unloads": [],                      # 实际卸架回执
        "handovers": [],                   # 签收与纠正
        "discrepancies": [],
    }


def _log(state, cursor, code, detail):
    state["discrepancies"].append({"cursor": cursor, "code": code, "detail": detail})


def _rack(state, rack_id, cursor):
    rack = state["racks"].get(rack_id)
    if rack is None:
        _log(state, cursor, "unknown_rack", {"rack": rack_id})
    return rack


def _require_slot(state, slot, cursor):
    if slot not in state["slots"]:
        _log(state, cursor, "unknown_slot", {"slot": slot})
        return False
    return True


# ---------------------------------------------------------------------------
# 消息处理
# ---------------------------------------------------------------------------

def apply_record(state, record):
    """处理一条回放记录，返回同一状态对象（原地更新）。"""
    cursor = record["cursor"]
    if cursor != state["cursor"] + 1:
        _log(state, cursor, "cursor_gap", {"expected": state["cursor"] + 1, "got": cursor})
    state["cursor"] = cursor
    kind = record["event"]
    values = record["values"]
    handler = _HANDLERS.get(kind)
    if handler is None:
        _log(state, cursor, "unknown_event", {"event": kind})
        return state
    handler(state, cursor, values)
    _reconcile(state)
    return state


def apply_trace(site, records):
    state = initial_state(site)
    for record in records:
        apply_record(state, record)
    return state


def _mark_possible(state, rack_id, slot):
    """把架登记为某槽的可能占用；与既有明确占用冲突时双方都降级为 held。"""
    cell = state["slots"][slot]
    if cell["occupant"] == rack_id or rack_id in cell["possible"]:
        return
    if cell["occupant"] is not None:
        cell["possible"].add(cell["occupant"])
        cell["possible"].add(rack_id)
        cell["occupant"] = None
    else:
        cell["possible"].add(rack_id)
    other = _occupied_elsewhere(state, rack_id, slot)
    if other is not None and state["slots"][other]["occupant"] == rack_id:
        other_cell = state["slots"][other]
        other_cell["possible"].add(rack_id)
        other_cell["occupant"] = None


def _h_scan(state, cursor, values):
    rack_id, slot = values
    if not _require_slot(state, slot, cursor) or _rack(state, rack_id, cursor) is None:
        return
    if state["reader"]["mode"] == "offline":
        _log(state, cursor, "scan_while_offline", {"rack": rack_id, "slot": slot})
    slot_state = state["slots"][slot]
    slot_state["sightings"].append((cursor, rack_id))
    current = slot_state["occupant"]
    if current is None:
        if rack_id in slot_state["possible"]:
            return
        # 新观察：若该架别处已明确在槽，两处都保留为可能（后到纠正会制造这种矛盾）
        if _occupied_elsewhere(state, rack_id, slot):
            _mark_possible(state, rack_id, slot)
        else:
            slot_state["occupant"] = rack_id
    elif current != rack_id:
        # 同一槽两个架号：证据冲突，降级为双可能，谁都不能认领
        _mark_possible(state, rack_id, slot)
        _log(state, cursor, "slot_identity_conflict",
             {"slot": slot, "racks": slot_view(state, slot)["racks"]})


def _h_strap(state, cursor, values):
    strap_id, rack_id, slot, epoch = values
    if not _require_slot(state, slot, cursor) or _rack(state, rack_id, cursor) is None:
        return
    key = (strap_id, epoch)
    session = state["strap_sessions"].get(key)
    if session is None:
        session = {
            "strap": strap_id,
            "epoch": epoch,
            "rack": rack_id,
            "slot": slot,
            "readback_cursors": [cursor],   # strap 事件本身即设备固定读回
            "force": None,
            "ack_cursors": [],
            "closed_by": None,
        }
        state["strap_sessions"][key] = session
    else:
        session["readback_cursors"].append(cursor)
        if (session["rack"], session["slot"]) != (rack_id, slot):
            _log(state, cursor, "strap_session_conflict",
                 {"strap": strap_id, "epoch": epoch})


def _h_ack(state, cursor, values):
    _family, strap_id, rack_id = values
    # 操作回执不是固定证据：只挂到同架最近的会话上，绝不单独成立绑扎
    for session in reversed(list(state["strap_sessions"].values())):
        if session["strap"] == strap_id and session["rack"] == rack_id and session["closed_by"] is None:
            session["ack_cursors"].append(cursor)
            return
    _log(state, cursor, "ack_without_fixing", {"strap": strap_id, "rack": rack_id})


def _h_force(state, cursor, values):
    _family, strap_id, tension, epoch = values
    session = state["strap_sessions"].get((strap_id, epoch))
    if session is None:
        # 无位置的拉力不能定位：留档，绝不猜架
        state["late_orphans"].append({"cursor": cursor, "strap": strap_id, "epoch": epoch, "tension": tension})
        _log(state, cursor, "force_without_position", {"strap": strap_id, "epoch": epoch})
        return
    session["force"] = tension
    session["readback_cursors"].append(cursor)


def _h_strap_late(state, cursor, values):
    strap_id, epoch, tension = values
    # 压带位置复用：迟到拉力只归（标号, 纪元）指向的当时那次固定
    session = state["strap_sessions"].get((strap_id, epoch))
    if session is None:
        state["late_orphans"].append({"cursor": cursor, "strap": strap_id, "epoch": epoch, "tension": tension})
        _log(state, cursor, "late_force_unknown_session", {"strap": strap_id, "epoch": epoch})
        return
    session["force"] = tension
    session["readback_cursors"].append(cursor)


def _h_offline(state, cursor, values):
    _device, epoch = values
    state["reader"] = {"mode": "offline", "epoch": epoch, "offline_since": cursor}


def _h_online(state, cursor, values):
    _device, epoch = values
    state["reader"] = {"mode": "online", "epoch": epoch, "offline_since": None}


def _h_weigh(state, cursor, values):
    vehicle_id, masses = values
    if vehicle_id != state["site"]["vehicle"]["id"]:
        _log(state, cursor, "weigh_wrong_vehicle", {"vehicle": vehicle_id})
        return
    slots = state["site"]["vehicle"]["slots"]
    if len(masses) != len(slots):
        _log(state, cursor, "weigh_shape_mismatch", {"slots": slots, "masses": masses})
        return
    for slot, mass in zip(slots, masses):
        cell = state["slots"][slot]
        cell["weigh_mass"] = mass
        cell["weigh_cursor"] = cursor
        rack_id = cell["occupant"]
        if rack_id is not None and state["racks"][rack_id]["mass"] != mass:
            _log(state, cursor, "weigh_mass_mismatch",
                 {"slot": slot, "expected": state["racks"][rack_id]["mass"], "measured": mass})


def _h_unload_request(state, cursor, values):
    stop, rack_ids = values
    if stop not in state["route"]:
        state["route"].append(stop)
    state["requests"].append({"cursor": cursor, "stop": stop, "racks": list(rack_ids)})


def _h_unload(state, cursor, values):
    stop, rack_id, slot = values
    rack = _rack(state, rack_id, cursor)
    if rack is None or not _require_slot(state, slot, cursor):
        return
    cell = state["slots"][slot]
    if rack_id not in cell["possible"] and cell["occupant"] != rack_id:
        _log(state, cursor, "unload_slot_mismatch", {"rack": rack_id, "slot": slot})
    # 实际卸架回执只说明哪件被拿走
    cell["occupant"] = None
    cell["possible"].discard(rack_id)
    cell["vacated_by"][rack_id] = cursor
    for other in state["slots"].values():
        other["possible"].discard(rack_id)
    rack["delivered"] = {"stop": stop, "cursor": cursor}
    if rack["destination"] != stop:
        rack["misdelivery"] = {"actual": stop, "destination": rack["destination"], "cursor": cursor}
        _log(state, cursor, "misdelivery",
             {"rack": rack_id, "actual": stop, "destination": rack["destination"]})
    # 关闭该架在该槽的绑带会话
    for session in state["strap_sessions"].values():
        if session["rack"] == rack_id and session["slot"] == slot and session["closed_by"] is None:
            session["closed_by"] = cursor
    state["unloads"].append({"cursor": cursor, "stop": stop, "rack": rack_id, "slot": slot})


def _h_signed(state, cursor, values):
    stop, rack_id, slot, party = values
    if _rack(state, rack_id, cursor) is None or not _require_slot(state, slot, cursor):
        return
    state["handovers"].append({
        "id": f"H{len(state['handovers']) + 1}",
        "cursor": cursor,
        "stop": stop,
        "rack": rack_id,
        "slot": slot,
        "party": party,
        "status": "claimed",
        "superseded_by": None,
    })


def _h_scan_correction(state, cursor, values):
    party, actual_rack, actual_slot = values
    handover = next((h for h in state["handovers"]
                     if h["party"] == party and h["status"] == "claimed"), None)
    if handover is None:
        _log(state, cursor, "correction_without_handover", {"party": party})
        return
    claimed_rack = handover["rack"]
    handover["status"] = "corrected"
    handover["superseded_by"] = cursor
    state["handovers"].append({
        "id": f"H{len(state['handovers']) + 1}",
        "cursor": cursor,
        "stop": handover["stop"],
        "rack": actual_rack,
        "slot": actual_slot,
        "party": party,
        "status": "correction",
        "superseded_by": None,
        "replaces": handover["id"],
    })
    # 换码核对：原签收方拿到 claimed/corrected 两份记录。
    # 实签走的架标记交付（若错点则记误交）；原声称架若没有实际卸架回执，仍在途，
    # 其槽位继续 held，不得挪用。
    actual = state["racks"].get(actual_rack)
    if actual is not None and actual["delivered"] is None:
        actual["delivered"] = {"stop": handover["stop"], "cursor": cursor, "via": "correction"}
        if actual["destination"] != handover["stop"]:
            actual["misdelivery"] = {
                "actual": handover["stop"],
                "destination": actual["destination"],
                "cursor": cursor,
            }
            _log(state, cursor, "misdelivery",
                 {"rack": actual_rack, "actual": handover["stop"],
                  "destination": actual["destination"]})
    # 实签架无论在哪些槽出现过都随签收离车；原声称架没有实物卸架回执，
    # 其槽位保持 held，不得转给他架。
    for cell in state["slots"].values():
        if cell["occupant"] == actual_rack:
            cell["occupant"] = None
            cell["vacated_by"][actual_rack] = cursor
        cell["possible"].discard(actual_rack)
    _log(state, cursor, "handover_corrected",
         {"party": party, "claimed": claimed_rack, "actual": actual_rack})


def _h_frame_stack(state, cursor, values):
    outer, inner, slot = values
    if not _require_slot(state, slot, cursor):
        return
    state["stacks"][slot] = {"outer": outer, "inner": inner, "slot": slot, "cursor": cursor}
    # 读码只见外层码：内层架在该槽的占用不能被外层观察抹掉，登记为可能占用，
    # 与内层架在别处的明确观察形成多可能（槽位继续 held）。
    _mark_possible(state, inner, slot)


_HANDLERS = {
    "scan": _h_scan,
    "strap": _h_strap,
    "ack": _h_ack,
    "force": _h_force,
    "strap_late": _h_strap_late,
    "offline": _h_offline,
    "online": _h_online,
    "weigh": _h_weigh,
    "unload_request": _h_unload_request,
    "unload": _h_unload,
    "signed": _h_signed,
    "scan_correction": _h_scan_correction,
    "frame_stack": _h_frame_stack,
}


# ---------------------------------------------------------------------------
# 证据归并
# ---------------------------------------------------------------------------

def _occupied_elsewhere(state, rack_id, slot):
    for other_slot, cell in state["slots"].items():
        if other_slot != slot and (cell["occupant"] == rack_id or rack_id in cell["possible"]):
            return other_slot
    return None


def _reconcile(state):
    """把原始观察归并为 confirmed/held 槽位结论。

    held = 有架可能占用（possible 非空）或明确占用但绑扎证据不足/称重对不上。
    held 槽在规划中不得转给其他订单。
    """
    for slot, cell in state["slots"].items():
        # 已取走的架从可能集中剔除
        for rack_id in list(cell["possible"]):
            rack = state["racks"].get(rack_id)
            if rack is not None and rack["delivered"] is not None and rack_id not in cell["vacated_by"]:
                cell["possible"].discard(rack_id)
        if cell["occupant"] is not None and state["racks"][cell["occupant"]]["delivered"] is not None:
            cell["occupant"] = None


def slot_view(state, slot):
    cell = state["slots"][slot]
    possible = set(cell["possible"])
    occupant = cell["occupant"]
    if occupant is not None:
        possible.add(occupant)
    if not possible:
        return {"slot": slot, "status": "empty", "racks": [], "held": False,
                "weigh_mass": cell["weigh_mass"]}
    racks = sorted(possible)
    if occupant is not None and len(possible) == 1:
        status = "confirmed"
    else:
        status = "held"
    return {
        "slot": slot,
        "status": status,
        "racks": racks,
        "held": True,
        "weigh_mass": cell["weigh_mass"],
    }


def rack_view(state, rack_id):
    rack = state["racks"][rack_id]
    slots = sorted(slot for slot, cell in state["slots"].items()
                   if cell["occupant"] == rack_id or rack_id in cell["possible"])
    if rack["delivered"] is not None:
        location = "delivered"
    elif len(slots) == 1 and state["slots"][slots[0]]["occupant"] == rack_id:
        location = "confirmed"
    elif slots:
        location = "uncertain"
    else:
        location = "unknown"
    lashing = lashing_for(state, rack_id)
    return {
        "rack": rack_id,
        "mass": rack["mass"],
        "destination": rack["destination"],
        "allowed_slots": rack["allowed_slots"],
        "location": location,
        "slots": slots,
        "delivered": rack["delivered"],
        "misdelivery": rack["misdelivery"],
        "lashing": lashing,
    }


def lashing_for(state, rack_id, include_closed=False):
    """返回该架所有绑带会话的认领结论。

    认领条件：带车位的固定读回事件（strap）同时给出标号与动作位置，即三要素齐备；
    accepted/ack 只是操作回执，不计入独立读回。拉力是旁证：有则记录张力，无则
    给出警告但不否定固定本身；迟到拉力只按（标号, 纪元）进入当时会话。
    include_closed=True 时连同已随卸架关闭的历史会话一并返回（审计用）。
    """
    result = []
    for (strap_id, epoch), session in sorted(state["strap_sessions"].items(), key=lambda kv: kv[0]):
        if session["rack"] != rack_id:
            continue
        if session["closed_by"] is not None and not include_closed:
            continue
        fixing_readbacks = [c for c in session["readback_cursors"] if c not in session["ack_cursors"]]
        confirmed = bool(session["slot"]) and bool(fixing_readbacks)
        warnings = []
        if session["force"] is None:
            warnings.append("尚无拉力旁证")
        if session["ack_cursors"] and not fixing_readbacks:
            warnings.append("只有操作回执")
        result.append({
            "strap": strap_id,
            "epoch": epoch,
            "slot": session["slot"],
            "confirmed": confirmed,
            "tension": session["force"],
            "warnings": warnings,
            "reason": "标号+动作位置+独立固定读回齐备" if confirmed else _lashing_gap(session),
        })
    return result


def _lashing_gap(session):
    missing = []
    if not session["slot"]:
        missing.append("缺动作位置")
    if not any(c for c in session["readback_cursors"] if c not in session["ack_cursors"]):
        missing.append("缺独立固定读回（ack 不算）")
    return "、".join(missing) or "证据不足"


def pending_racks(state):
    """待证架：未交货且位置不确定，或绑扎未认领。"""
    pending = []
    for rack_id in state["site"]["racks"]:
        view = rack_view(state, rack_id)
        if view["location"] == "delivered":
            continue
        reasons = []
        if view["location"] in ("uncertain", "unknown"):
            reasons.append("位置待证")
        if not any(item["confirmed"] for item in view["lashing"]):
            reasons.append("绑扎未认领")
        if reasons:
            pending.append({"rack": rack_id, "reasons": reasons, "slots": view["slots"],
                            "destination": view["destination"]})
    return pending


# ---------------------------------------------------------------------------
# 限值校核
# ---------------------------------------------------------------------------

def _mass(state, rack_id):
    return state["racks"][rack_id]["mass"]


def check_arrangement(state, assignment, stop=None, onboard=None):
    """校核一个「架 -> 槽（或 None 表示已离车）」布置，返回违规清单。

    assignment 只需给出在车架；未列出的在途架视为缺失并记违规。
    onboard 显式给出本段在车架集合（逐段校核用），缺省取状态中未交付的架。
    """
    vehicle = state["site"]["vehicle"]
    violations = []
    used = set()
    if onboard is None:
        onboard = [rid for rid, rack in state["racks"].items() if rack["delivered"] is None]

    for rack_id, slot in assignment.items():
        if slot is None:
            continue
        if slot not in vehicle["slots"]:
            violations.append({"code": "unknown_slot", "slot": slot, "rack": rack_id})
            continue
        if slot in used:
            violations.append({"code": "slot_double_use", "slot": slot})
        used.add(slot)
        rack = state["racks"].get(rack_id)
        if rack is None:
            continue
        if slot not in rack["allowed_slots"]:
            violations.append({"code": "slot_not_allowed", "slot": slot, "rack": rack_id})
        if _mass(state, rack_id) > vehicle["slot_capacity"]:
            violations.append({"code": "slot_capacity", "slot": slot,
                               "mass": _mass(state, rack_id), "capacity": vehicle["slot_capacity"]})
        if stop is not None and not _face_reachable(state, slot, stop):
            violations.append({"code": "face_not_reachable", "slot": slot, "stop": stop, "rack": rack_id})

    missing = [rid for rid in onboard if rid not in assignment]
    if missing:
        violations.append({"code": "racks_unaccounted", "racks": sorted(missing)})

    slot_mass = {slot: 0 for slot in vehicle["slots"]}
    for rack_id, slot in assignment.items():
        if slot is not None and rack_id in state["racks"]:
            slot_mass[slot] += _mass(state, rack_id)

    for group in vehicle["sides"]:
        total = sum(slot_mass[slot] for slot in group)
        if total > vehicle["side_limit"]:
            violations.append({"code": "side_limit", "side": group, "mass": total,
                               "limit": vehicle["side_limit"]})
    front_total = sum(slot_mass[slot] for slot in vehicle["front_slots"])
    if front_total < vehicle["front_min"]:
        violations.append({"code": "front_min", "mass": front_total, "limit": vehicle["front_min"]})
    return violations


def _face_reachable(state, slot, stop):
    vehicle = state["site"]["vehicle"]
    faces = vehicle["stop_faces"].get(stop)
    if faces is None:
        return True  # 资料未约束时不拦
    face = vehicle["slot_access"].get(slot)
    return face is None or face in faces


def current_scenarios(state):
    """位置不确定时展开所有可能工况（笛卡尔积），每个工况是一份 assignment。"""
    fixed = {}
    uncertain = []
    for slot, cell in state["slots"].items():
        if cell["occupant"] is not None:
            fixed[cell["occupant"]] = slot
    for rack_id, rack in state["racks"].items():
        if rack["delivered"] is not None or rack_id in fixed:
            continue
        candidate_slots = sorted(slot for slot, cell in state["slots"].items()
                                 if rack_id in cell["possible"])
        if candidate_slots:
            uncertain.append((rack_id, candidate_slots))
    scenarios = [dict(fixed)]
    for rack_id, candidate_slots in uncertain:
        grown = []
        for base in scenarios:
            for slot in candidate_slots:
                if slot not in base.values():
                    grown.append({**base, rack_id: slot})
        scenarios = grown or scenarios
    return scenarios


def evaluate_route(state):
    """逐段校核：接车现状 + 每个已安排卸货点之后。

    不确定位置按全部可能工况校核，任一工况违规即判该段不可行。
    """
    stages = []
    scenarios = current_scenarios(state)
    current_violations = []
    for index, assignment in enumerate(scenarios):
        current_violations.extend(
            dict(v, scenario=index) for v in check_arrangement(state, assignment))
    stages.append({
        "stage": "pickup",
        "stop": None,
        "feasible": not current_violations,
        "violations": current_violations,
        "scenarios": len(scenarios),
    })

    # 逐段累积离车架：每个卸货点之后，把该点实际交付（含纠正签收）的架移出工况
    delivered_so_far = set()
    for stop in state["route"]:
        delivered_so_far |= {rid for rid, rack in state["racks"].items()
                             if _delivered_at_stop(state, rid, stop)}
        stop_violations = []
        onboard_here = [rid for rid in state["site"]["racks"] if rid not in delivered_so_far]
        for index, assignment in enumerate(scenarios):
            remaining = {rid: slot for rid, slot in assignment.items()
                         if rid not in delivered_so_far}
            stop_violations.extend(
                dict(v, scenario=index)
                for v in check_arrangement(state, remaining, stop=stop, onboard=onboard_here))
        stages.append({
            "stage": "after_unload",
            "stop": stop,
            "delivered": sorted(delivered_so_far),
            "feasible": not stop_violations,
            "violations": stop_violations,
            "scenarios": len(scenarios),
        })
    return {"feasible": all(s["feasible"] for s in stages), "stages": stages}


def _delivered_at_stop(state, rack_id, stop):
    rack = state["racks"][rack_id]
    return rack["delivered"] is not None and rack["delivered"].get("stop") == stop


# ---------------------------------------------------------------------------
# 装卸计划
# ---------------------------------------------------------------------------

def plan_next_stop(state):
    """为下一个卸货点生成可执行计划；证据不足处只给核验步骤，不编造装卸。"""
    if not state["route"]:
        return {"stop": None, "steps": [{"op": "wait", "detail": "尚无卸货请求"}],
                "feasible": None}
    delivered = {rid for rid, rack in state["racks"].items() if rack["delivered"] is not None}
    next_stop = next(stop for stop in state["route"]
                     if _stop_pending(state, stop, delivered))
    requested = [rid for rid in _requested_racks(state, next_stop) if rid not in delivered]
    steps = []

    # 1) 证据核验覆盖所有仍在途的架（绑扎/位置问题与本点是否卸货无关）
    onboard = [rid for rid in state["site"]["racks"] if rid not in delivered]
    for rack_id in onboard:
        rack = state["racks"][rack_id]
        view = rack_view(state, rack_id)
        if view["location"] in ("uncertain", "unknown"):
            steps.append({"op": "verify_location", "rack": rack_id,
                          "candidate_slots": view["slots"],
                          "detail": "证据不足，先现场核对实际槽位，held 槽不得挪用"})
        if not any(item["confirmed"] for item in view["lashing"]):
            steps.append({"op": "verify_lashing", "rack": rack_id,
                          "detail": "未见标号+车位+固定读回齐备的绑扎，不得按已固定处理"})
        if rack["misdelivery"] is not None:
            steps.append({"op": "reconcile_misdelivery", "rack": rack_id,
                          "detail": f"实卸点 {rack['misdelivery']['actual']} 与目的点 "
                                    f"{rack['destination']} 不符，联系原签收方核对换码"})

    # 2) 叠放依赖：内层架要卸，先处理外层；未交货的内层保留可恢复位与重绑空间
    for slot, stack in state["stacks"].items():
        if stack["inner"] in requested and stack["outer"] not in delivered:
            steps.append({"op": "release_stack", "slot": slot,
                          "outer": stack["outer"], "inner": stack["inner"],
                          "detail": "被压架需一起松开才卸得出；内层若继续在途，保留可恢复位与重绑空间"})

    # 3) 实际卸架动作（只对位置已确认的架）
    for rack_id in requested:
        view = rack_view(state, rack_id)
        if view["location"] == "confirmed":
            slot = view["slots"][0]
            if _face_reachable(state, slot, next_stop):
                steps.append({"op": "unload", "rack": rack_id, "slot": slot, "stop": next_stop})
            else:
                steps.append({"op": "reposition_then_unload", "rack": rack_id, "from_slot": slot,
                              "detail": f"{next_stop} 卸货面不可接近该槽，先移到可接近槽"})

    # 4) 卸后重布置搜索：让所有仍在途的架（含待证架）重新满足限值。
    #    held 槽只对其他架关闭，待证架自己仍可留在其候选槽内。
    remaining = [rid for rid in state["site"]["racks"]
                 if rid not in delivered and rid not in requested]
    rearrangement = _search_arrangement(state, remaining, next_stop)
    if rearrangement is None:
        steps.append({"op": "manual_alert",
                      "detail": f"{next_stop} 卸后无满足限值的布置，需换车型或调整经停计划"})
        feasible = False
    else:
        for rack_id, slot in sorted(rearrangement.items()):
            current = _current_slot(state, rack_id)
            if current != slot:
                steps.append({"op": "reposition", "rack": rack_id,
                              "from_slot": current, "to_slot": slot,
                              "detail": "移动后须重新取得标号+车位+固定读回"})
        feasible = True

    # 5) 逐段校核结论随计划附上
    evaluation = evaluate_route(state)
    return {"stop": next_stop, "steps": steps, "feasible": feasible,
            "evaluation": evaluation}


def _stop_pending(state, stop, delivered):
    return any(rid not in delivered for rid in _requested_racks(state, stop))


def _requested_racks(state, stop):
    rack_ids = []
    for request in state["requests"]:
        if request["stop"] == stop:
            rack_ids.extend(request["racks"])
    seen = set()
    return [rid for rid in rack_ids if not (rid in seen or seen.add(rid))]


def _current_slot(state, rack_id):
    for slot, cell in state["slots"].items():
        if cell["occupant"] == rack_id:
            return slot
    return None


def _search_arrangement(state, rack_ids, stop):
    """回溯搜索满足全部限值的布置，找不到返回 None。

    槽位纪律：held 槽对其他架关闭（不得把空出的槽转给另一订单），但待证架
    自己仍可留在其候选槽内；没有任何位置证据的架不臆造槽位，返回 None 转人工。
    """
    vehicle = state["site"]["vehicle"]
    held_by_others = {
        slot: {rid for rid in slot_view(state, slot)["racks"]}
        for slot in vehicle["slots"]
        if slot_view(state, slot)["held"]
    }
    domains = {}
    for rack_id in rack_ids:
        rack = state["racks"][rack_id]
        view = rack_view(state, rack_id)
        if view["location"] == "unknown":
            return None  # 无位置证据，不能凭空安排
        if view["location"] == "uncertain":
            # 待证架只能在观察支持的候选槽内，不得臆造位置
            candidates = [s for s in view["slots"] if s in rack["allowed_slots"]]
        else:
            # 位置已确认的架允许重布置到任意允许槽（配合 reposition 步骤与重新绑扎）
            candidates = list(rack["allowed_slots"])
        # held 槽只有该槽的待证架自己可用
        domains[rack_id] = [s for s in candidates
                            if s not in held_by_others or rack_id in held_by_others[s]]
        if not domains[rack_id]:
            return None

    assignment = {}

    def backtrack(index):
        if index == len(rack_ids):
            return not check_arrangement(state, assignment, stop=stop, onboard=rack_ids)
        rack_id = rack_ids[index]
        for slot in domains[rack_id]:
            if slot in assignment.values():
                continue
            assignment[rack_id] = slot
            partial_ok = not _partial_violations(state, assignment)
            if partial_ok and backtrack(index + 1):
                return True
            del assignment[rack_id]
        return False

    return dict(assignment) if backtrack(0) else None


def _partial_violations(state, assignment):
    vehicle = state["site"]["vehicle"]
    slot_mass = {slot: 0 for slot in vehicle["slots"]}
    for rack_id, slot in assignment.items():
        slot_mass[slot] += _mass(state, rack_id)
    violations = []
    for group in vehicle["sides"]:
        if sum(slot_mass[slot] for slot in group) > vehicle["side_limit"]:
            violations.append(1)
    for slot, mass in slot_mass.items():
        if mass > vehicle["slot_capacity"]:
            violations.append(1)
    return violations


# ---------------------------------------------------------------------------
# 快照与交接班
# ---------------------------------------------------------------------------

def to_snapshot(state):
    """可 JSON 序列化的完整状态，供下一班接手。"""
    serializable = deepcopy(state)
    serializable["slots"] = {
        slot: {**cell, "possible": sorted(cell["possible"]),
               "sightings": [list(item) for item in cell["sightings"]]}
        for slot, cell in state["slots"].items()
    }
    serializable["strap_sessions"] = {
        f"{strap_id}|{epoch}": session for (strap_id, epoch), session in state["strap_sessions"].items()
    }
    serializable["slot_views"] = {slot: slot_view(state, slot) for slot in state["site"]["vehicle"]["slots"]}
    serializable["rack_views"] = {rid: rack_view(state, rid) for rid in state["site"]["racks"]}
    serializable["pending"] = pending_racks(state)
    serializable["route_evaluation"] = evaluate_route(state)
    return serializable


def from_snapshot(snapshot):
    """从快照重建可继续处理的状态。"""
    state = {
        "site": deepcopy(snapshot["site"]),
        "cursor": snapshot["cursor"],
        "reader": dict(snapshot["reader"]),
        "slots": {},
        "racks": deepcopy(snapshot["racks"]),
        "strap_sessions": {},
        "late_orphans": list(snapshot.get("late_orphans", [])),
        "stacks": deepcopy(snapshot.get("stacks", {})),
        "route": list(snapshot["route"]),
        "requests": list(snapshot["requests"]),
        "unloads": list(snapshot["unloads"]),
        "handovers": deepcopy(snapshot["handovers"]),
        "discrepancies": list(snapshot.get("discrepancies", [])),
    }
    for slot, cell in snapshot["slots"].items():
        state["slots"][slot] = {
            **cell,
            "possible": set(cell["possible"]),
            "sightings": [tuple(item) for item in cell["sightings"]],
            "vacated_by": dict(cell.get("vacated_by", {})),
        }
    for composite, session in snapshot["strap_sessions"].items():
        strap_id, epoch = composite.split("|")
        state["strap_sessions"][(strap_id, int(epoch))] = session
    _reconcile(state)
    return state


def rebase(state, new_site, new_route=None):
    """换车型/换经停计划：沿用实际装卸状态，在新场地上重新校核。"""
    old = state
    rebased = initial_state(new_site)
    rebased["cursor"] = old["cursor"]
    rebased["reader"] = deepcopy(old["reader"])
    # 只迁移新车型仍存在的槽位事实，旧槽位的不确定架进入 unknown，槽不臆造
    for slot in new_site["vehicle"]["slots"]:
        old_cell = old["slots"].get(slot)
        if old_cell is None:
            continue
        rebased["slots"][slot] = {
            "occupant": old_cell["occupant"] if old_cell["occupant"] in new_site["racks"] else None,
            "possible": {rid for rid in old_cell["possible"] if rid in new_site["racks"]},
            "sightings": list(old_cell["sightings"]),
            "weigh_mass": old_cell["weigh_mass"],
            "weigh_cursor": old_cell["weigh_cursor"],
            "vacated_by": dict(old_cell["vacated_by"]),
        }
    for rack_id, rack in new_site["racks"].items():
        old_rack = old["racks"].get(rack_id)
        if old_rack is not None:
            rebased["racks"][rack_id].update({
                "delivered": deepcopy(old_rack["delivered"]),
                "misdelivery": deepcopy(old_rack["misdelivery"]),
            })
    rebased["strap_sessions"] = {
        key: deepcopy(session) for key, session in old["strap_sessions"].items()
        if session["slot"] in new_site["vehicle"]["slots"] and session["rack"] in new_site["racks"]
    }
    rebased["stacks"] = {slot: deepcopy(stack) for slot, stack in old["stacks"].items()
                         if slot in new_site["vehicle"]["slots"]}
    rebased["route"] = list(new_route if new_route is not None else old["route"])
    rebased["requests"] = [r for r in old["requests"] if r["stop"] in rebased["route"]]
    rebased["unloads"] = list(old["unloads"])
    rebased["handovers"] = deepcopy(old["handovers"])
    rebased["discrepancies"] = list(old["discrepancies"])
    _reconcile(rebased)
    rebased["discrepancies"].append({"cursor": rebased["cursor"], "code": "rebased",
                                     "detail": {"vehicle": new_site["vehicle"]["id"],
                                                "route": rebased["route"]}})
    return rebased
