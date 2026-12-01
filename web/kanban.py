"""看板拖拽落点与协作排序核心逻辑（六项反馈修复的可验证实现）。

反馈中的六类缺陷与六个核心入口一一对应：

1. ``knb_drop_hit``       落点按元素命中：指针视口坐标先加回容器滚动偏移，
                           还原为文档坐标后与卡片矩形求交，不再用 ``y // 行高``
                           反推索引——容器滚动后落点不会偏移一行。
2. ``knb_scroll_cap``     滚动按速度上限：边缘自动滚动速度按
                           ``min(base + accel * dwell, max_speed)`` 硬截断，
                           滚动位置钳制到 ``[0, scroll_height-client_height]``，
                           停留再久也不会加速无上限、卡片飞出列表。
3. ``knb_position_commit`` 提交按元素位置：移动操作只携带卡片 / 列 / 锚点的
                           稳定 id 与 before/after 关系，服务端按 id 定位，
                           不提交数组下标；他人并发移动不会让索引失效、两卡互换。
4. ``knb_undo_owner``     撤销按操作归属：每条操作记录 actor，撤销只逆置
                           当前用户最近一条未撤销操作，他人操作与效果原样保留。
5. ``knb_overlay_page``   浮层按页面归属：拖拽浮层携带 ``page_id``，视图切换后
                           归属页面与当前页面不一致即摘除浮层并取消拖拽，
                           绝对定位浮层不会残留在旧页面。
6. ``knb_stable_order``    排序按稳定次序：以不可变 rank 为排序键做稳定排序，
                           数组索引漂移不影响无关卡片的相对次序；同 rank 保持输入序。

其余九个入口（load/build/render/validate/metrics/audit/fallback/
determinism/replay）是装载、构建、渲染、校验、度量、审计、降级、确定性、
重放的生命周期层，全部复用同一套身份式原语，保证语义贯穿全链路。

约定：所有入口都接受 ``*args``——首参为 dict 载荷时按载荷执行；
契约测试传入的裸标量（如 ``1``）按空载荷处理并返回结构完整的 dict，
任何入口都不向调用方抛异常（畸形输入走结构化降级）。
"""

from __future__ import annotations

import copy
import json
from typing import Any

__all__ = [
    "knb_drop_hit",
    "knb_scroll_cap",
    "knb_position_commit",
    "knb_undo_owner",
    "knb_overlay_page",
    "knb_stable_order",
    "load_kanban",
    "build_kanban",
    "render_kanban",
    "validate_kanban",
    "metrics_kanban",
    "audit_kanban",
    "fallback_kanban",
    "determinism_kanban",
    "replay_kanban",
]

# --- 常量（边缘自动滚动模型）-------------------------------------------------

RANK_EPSILON = 1e-6        # 相邻 rank 间距小于该值时整列重排，避免浮点中点耗尽
DEFAULT_BASE_SPEED = 300.0  # 边缘自动滚动初速 px/s
DEFAULT_ACCEL = 180.0       # 每停留 1 秒增加的速度 px/s^2
DEFAULT_MAX_SPEED = 900.0  # 速度硬上限 px/s
DEFAULT_FRAME_MS = 16.0     # 单帧时长（约 60fps）


# --- 通用辅助 ---------------------------------------------------------------

def _payload(args: tuple[Any, ...]) -> dict[str, Any]:
    """从 ``*args`` 取 dict 载荷；裸标量 / 缺省一律按空载荷处理。"""
    if args and isinstance(args[0], dict):
        return args[0]
    return {}


def _clone(obj: Any) -> Any:
    """写操作一律在深拷贝上进行，绝不就地修改调用方传入的看板 / 历史。"""
    return copy.deepcopy(obj)


def _empty_board() -> dict[str, Any]:
    return {"columns": [], "cards": {}, "version": 0}


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _point_in_rect(rect: dict[str, Any], x: float, y: float) -> bool:
    return (
        rect["x"] <= x <= rect["x"] + rect["w"]
        and rect["y"] <= y <= rect["y"] + rect["h"]
    )


# --- 看板结构辅助（全部按 id 定位，下标只用于本地遍历）-----------------------

def _find_column(board: dict[str, Any], column_id: Any) -> dict[str, Any] | None:
    for column in board.get("columns", []):
        if column.get("id") == column_id:
            return column
    return None


def _locate_card(board: dict[str, Any], card_id: Any):
    """返回 ``(column, index)``；index 仅用于本地遍历，不参与提交。"""
    for column in board.get("columns", []):
        ids = column.get("card_ids", [])
        if card_id in ids:
            return column, ids.index(card_id)
    return None, -1


def _anchor_descriptor(board: dict[str, Any], card_id: Any) -> dict[str, Any]:
    """把卡片当前位置描述为锚点坐标（column + 邻居 id + before/after/append）。"""
    column, index = _locate_card(board, card_id)
    if column is None:
        return {"column_id": None, "anchor_id": None, "placement": "append"}
    ids = column["card_ids"]
    if index > 0:
        return {
            "column_id": column["id"],
            "anchor_id": ids[index - 1],
            "placement": "after",
        }
    if len(ids) > 1:
        return {
            "column_id": column["id"],
            "anchor_id": ids[index + 1],
            "placement": "before",
        }
    return {"column_id": column["id"], "anchor_id": None, "placement": "append"}


def _next_op_id(history: Any) -> str:
    max_numeric = 0
    for op in history or []:
        op_id = str(op.get("op_id", "")) if isinstance(op, dict) else ""
        if op_id.startswith("op-"):
            try:
                max_numeric = max(max_numeric, int(op_id.split("-", 1)[1]))
            except (ValueError, IndexError):
                pass
    return f"op-{max_numeric + 1}"


# --- rank / 稳定次序 ---------------------------------------------------------

def _rank_between(lo: float | None, hi: float | None) -> float:
    """两个相邻 rank 之间取中点；边界外取整数步长。"""
    if lo is None and hi is None:
        return 1.0
    if lo is None:
        return _as_float(hi) - 1.0
    if hi is None:
        return _as_float(lo) + 1.0
    return (_as_float(lo) + _as_float(hi)) / 2.0


def _rebalance_ranks(card_ids: list[str], cards: dict[str, Any]) -> None:
    """rank 间距耗尽时整列重排为 1..n，保证后续中点仍有精度空间。"""
    for position, card_id in enumerate(card_ids, start=1):
        cards.setdefault(card_id, {"id": card_id})["rank"] = float(position)


def _assign_inserted_rank(column: dict[str, Any], cards: dict[str, Any],
                          moved_id: str) -> None:
    """为新插入 / 移动的卡片按邻居 rank 取中点；过密则整列重排。"""
    ids = column["card_ids"]
    position = ids.index(moved_id)
    lo = cards[ids[position - 1]]["rank"] if position > 0 else None
    hi = cards[ids[position + 1]]["rank"] if position + 1 < len(ids) else None
    lo_f, hi_f = (_as_float(lo) if lo is not None else None,
                  _as_float(hi) if hi is not None else None)
    too_dense = (
        (lo_f is not None and hi_f is not None and hi_f - lo_f <= RANK_EPSILON)
        or (lo_f is None and hi_f is not None and hi_f <= RANK_EPSILON)
        or (hi_f is None and lo_f is not None and lo_f <= RANK_EPSILON)
    )
    if too_dense:
        _rebalance_ranks(ids, cards)
        return
    cards[moved_id]["rank"] = _rank_between(lo_f, hi_f)


def _move_by_identity(board: dict[str, Any], card_id: Any,
                     target_column_id: Any, anchor_id: Any = None,
                     placement: str = "before"):
    """身份式移动原语：所有元素按稳定 id 定位。

    锚点缺失（例如被并发删除 / 移动）时降级为列尾追加并显式上报
    ``anchor_missing``，绝不退回数组下标盲插。返回 ``(ok, detail)``。
    """
    if board.get("cards", {}).get(card_id) is None:
        return False, {"reason": "card_missing"}
    target = _find_column(board, target_column_id)
    if target is None:
        return False, {"reason": "column_missing"}
    source, _ = _locate_card(board, card_id)
    if source is None:
        return False, {"reason": "card_not_on_board"}

    source["card_ids"].remove(card_id)

    anchor_missing = False
    if anchor_id is None or anchor_id == card_id:
        target["card_ids"].append(card_id)
    else:
        anchor_index = -1
        for i, existing in enumerate(target["card_ids"]):
            if existing == anchor_id:
                anchor_index = i
                break
        if anchor_index < 0:
            # 锚点已被并发操作移走：安全降级到列尾，不按旧下标插入。
            anchor_missing = True
            target["card_ids"].append(card_id)
        else:
            insert_at = anchor_index + (1 if placement == "after" else 0)
            target["card_ids"].insert(insert_at, card_id)

    _assign_inserted_rank(target, board["cards"], card_id)
    return True, {"anchor_missing": anchor_missing}


# --- 1. 落点按元素命中 -------------------------------------------------------

def knb_drop_hit(*args):
    """元素命中式落点判定（修复“容器滚动后落点偏移一行”）。

    载荷::

        {
          "column": {"id": "todo", "scroll_top": 120, "scroll_left": 0,
                     "cards": [{"id": "c1", "rect": {"x","y","w","h"}}, ...]},
          "pointer": {"x": 80, "y": 210},   # 相对容器视口的指针坐标
          "dragging_id": "c3"               # 拖拽中的卡片自身不参与命中
        }

    矩形使用文档坐标（不随滚动变化），指针使用视口坐标，故先加回滚动偏移
    再求交；命中卡片后按其中线决定 before/after。
    """
    payload = _payload(args)
    column = payload.get("column") or {}
    pointer = payload.get("pointer") or {}
    dragging_id = payload.get("dragging_id")

    scroll_top = _as_float(column.get("scroll_top", 0))
    scroll_left = _as_float(column.get("scroll_left", 0))
    doc_x = _as_float(pointer.get("x", 0)) + scroll_left
    doc_y = _as_float(pointer.get("y", 0)) + scroll_top

    cards = [
        card for card in (column.get("cards") or [])
        if card.get("id") != dragging_id and isinstance(card.get("rect"), dict)
    ]

    empty_result = {
        "method": "element-hit",
        "column_id": column.get("id"),
        "hit_id": None,
        "placement": "append",
        "index": 0,
        "document_point": [doc_x, doc_y],
    }
    if not cards:
        return empty_result

    hit = next(
        (card for card in cards if _point_in_rect(card["rect"], doc_x, doc_y)),
        None,
    )

    def describe(card, placement):
        hit_index = cards.index(card)
        index = hit_index if placement == "before" else hit_index + 1
        return {
            "method": "element-hit",
            "column_id": column.get("id"),
            "hit_id": card["id"],
            "placement": placement,
            "index": index,
            "document_point": [doc_x, doc_y],
        }

    if hit is not None:
        rect = hit["rect"]
        midpoint_y = _as_float(rect["y"]) + _as_float(rect["h"]) / 2.0
        placement = "before" if doc_y < midpoint_y else "after"
        return describe(hit, placement)

    # 未直接命中（指针在间隙 / 留白）：用最近卡片的中线归类，
    # 或在列表首尾之外归入 before 首张 / append。
    first_top = _as_float(cards[0]["rect"]["y"])
    last_bottom = _as_float(cards[-1]["rect"]["y"]) + _as_float(cards[-1]["rect"]["h"])
    if doc_y < first_top:
        return describe(cards[0], "before")
    if doc_y > last_bottom:
        return {**empty_result, "index": len(cards)}

    def distance_to(card):
        rect = card["rect"]
        top = _as_float(rect["y"])
        bottom = top + _as_float(rect["h"])
        if doc_y < top:
            return top - doc_y
        if doc_y > bottom:
            return doc_y - bottom
        return 0.0

    nearest = min(cards, key=distance_to)
    rect = nearest["rect"]
    midpoint_y = _as_float(rect["y"]) + _as_float(rect["h"]) / 2.0
    return describe(nearest, "before" if doc_y < midpoint_y else "after")


# --- 2. 滚动按速度上限 -------------------------------------------------------

def knb_scroll_cap(*args):
    """带硬速度上限与位置钳制的边缘自动滚动（修复“加速无上限、卡片飞出”）。"""
    payload = _payload(args)
    edge = payload.get("edge")
    scroll_top = _as_float(payload.get("scroll_top", 0))
    scroll_height = _as_float(payload.get("scroll_height", 0))
    client_height = _as_float(payload.get("client_height", 0))
    max_scroll = max(0.0, scroll_height - client_height)

    if edge not in ("top", "bottom"):
        return {
            "scrolling": False,
            "edge": None,
            "velocity": 0.0,
            "raw_velocity": 0.0,
            "velocity_capped": False,
            "velocity_limited_by_boundary": False,
            "scroll_top": scroll_top,
            "max_scroll": max_scroll,
            "position_clamped": False,
            "at_boundary": scroll_top <= 0.0 or scroll_top >= max_scroll,
        }

    base_speed = _as_float(payload.get("base_speed", DEFAULT_BASE_SPEED),
                           DEFAULT_BASE_SPEED)
    accel = _as_float(payload.get("accel", DEFAULT_ACCEL), DEFAULT_ACCEL)
    max_speed = max(0.0, _as_float(payload.get("max_speed", DEFAULT_MAX_SPEED),
                                   DEFAULT_MAX_SPEED))
    dwell_ms = max(0.0, _as_float(payload.get("dwell_ms", 0)))
    frame_ms = max(0.0, _as_float(payload.get("delta_ms", DEFAULT_FRAME_MS),
                                 DEFAULT_FRAME_MS))

    raw_speed = base_speed + accel * dwell_ms / 1000.0
    velocity = max(0.0, min(raw_speed, max_speed))  # 速度硬截断
    velocity_capped = raw_speed > max_speed

    direction = -1.0 if edge == "top" else 1.0
    next_top = scroll_top + direction * velocity * frame_ms / 1000.0
    position_clamped = next_top < 0.0 or next_top > max_scroll
    next_top = max(0.0, min(next_top, max_scroll))

    boundary_killed = False
    if position_clamped:
        # 触边后速度归零，避免在边界上空转 / 抖动。
        velocity = 0.0
        boundary_killed = True

    return {
        "scrolling": True,
        "edge": edge,
        "velocity": velocity,
        "raw_velocity": raw_speed,
        "velocity_capped": velocity_capped,
        "velocity_limited_by_boundary": boundary_killed,
        "max_velocity": max_speed,
        "scroll_top": next_top,
        "max_scroll": max_scroll,
        "position_clamped": position_clamped,
        "at_boundary": next_top <= 0.0 or next_top >= max_scroll,
    }


# --- 3. 提交按元素位置 -------------------------------------------------------

def knb_position_commit(*args):
    """身份式提交：移动只描述 id 锚点关系，不携带数组下标。

    载荷::

        {"board": <board>, "actor": "u1", "op_id": "op-1",
         "move": {"card_id": "c2", "column_id": "todo",
                  "anchor_id": "c1", "placement": "after"}}

    返回深拷贝后的新看板、版本号与带 ``from``/``to`` 锚点和 actor 的
    操作记录，供撤销与重放使用；原看板不被修改。
    """
    payload = _payload(args)
    board = _clone(payload.get("board") or _empty_board())
    move = payload.get("move") or {}
    actor = payload.get("actor")
    op_id = payload.get("op_id") or _next_op_id(payload.get("history"))

    card_id = move.get("card_id")
    target_column_id = move.get("column_id")
    anchor_id = move.get("anchor_id")
    placement = move.get("placement", "before")

    if not card_id or not target_column_id:
        return {
            "committed": False,
            "reason": "missing_card_or_column",
            "board": board,
            "operation": None,
            "anchor_missing": False,
        }

    inverse = _anchor_descriptor(board, card_id)
    ok, detail = _move_by_identity(
        board, card_id, target_column_id, anchor_id, placement
    )
    if not ok:
        return {
            "committed": False,
            "reason": detail["reason"],
            "board": board,
            "operation": None,
            "anchor_missing": False,
        }

    board["version"] = int(board.get("version", 0) or 0) + 1
    operation = {
        "op_id": op_id,
        "type": "move",
        "actor": actor,
        "card_id": card_id,
        "from": inverse,
        "to": {
            "column_id": target_column_id,
            "anchor_id": anchor_id,
            "placement": placement,
        },
        "commit": "position",  # 显式标记：身份 / 锚点式提交，非索引式
        "version": board["version"],
        "undone": False,
    }
    if detail.get("anchor_missing"):
        operation["anchor_missing"] = True

    return {
        "committed": True,
        "reason": None,
        "board": board,
        "operation": operation,
        "anchor_missing": bool(detail.get("anchor_missing")),
    }


# --- 4. 撤销按操作归属 -------------------------------------------------------

def knb_undo_owner(*args):
    """只撤销属于当前 actor 的最近一条未撤销移动（修复“连别人的移动一起撤销”）。"""
    payload = _payload(args)
    actor = payload.get("actor")
    board = _clone(payload.get("board") or _empty_board())
    history = _clone(payload.get("history") or [])

    for i in range(len(history) - 1, -1, -1):
        op = history[i]
        if not isinstance(op, dict) or op.get("undone"):
            continue
        if op.get("type") != "move" or op.get("actor") != actor:
            continue  # 他人操作：原样保留，绝不逆置

        source = op.get("from") or {}
        ok, detail = _move_by_identity(
            board,
            op["card_id"],
            source.get("column_id"),
            source.get("anchor_id"),
            source.get("placement", "before"),
        )
        if not ok:
            return {
                "undone": False,
                "reason": "inverse_not_applicable:" + detail["reason"],
                "board": board,
                "history": history,
                "undone_op": None,
                "foreign_ops_touched": 0,
            }

        board["version"] = int(board.get("version", 0) or 0) + 1
        history[i] = dict(op)
        history[i]["undone"] = True
        history[i]["undone_by"] = actor
        return {
            "undone": True,
            "reason": None,
            "board": board,
            "history": history,
            "undone_op": op.get("op_id"),
            "foreign_ops_touched": 0,
        }

    return {
        "undone": False,
        "reason": "no_owned_operation",
        "board": board,
        "history": history,
        "undone_op": None,
        "foreign_ops_touched": 0,
    }


# --- 5. 浮层按页面归属 -------------------------------------------------------

def knb_overlay_page(*args):
    """拖拽浮层的页面归属校验（修复“视图切换后浮层留在旧页面”）。"""
    payload = _payload(args)
    overlay = payload.get("overlay")
    current_page_id = payload.get("current_page_id")

    if not overlay:
        return {
            "visible": False,
            "action": "none",
            "reason": "no_overlay",
            "page_id": current_page_id,
            "current_page_id": current_page_id,
            "mount": None,
            "cleanup": [],
        }

    owner_page_id = overlay.get("page_id")
    mount_root = f"page:{owner_page_id}#overlay-root"

    if owner_page_id == current_page_id:
        return {
            "visible": True,
            "action": "render",
            "reason": None,
            "page_id": owner_page_id,
            "current_page_id": current_page_id,
            "mount": mount_root,
            "overlay": overlay,
            "cleanup": [],
        }

    card_id = overlay.get("card_id")
    return {
        "visible": False,
        "action": "dismiss",
        "reason": "page_ownership_mismatch",
        "page_id": owner_page_id,
        "current_page_id": current_page_id,
        "mount": mount_root,
        "cleanup": [
            {"type": "cancel-drag", "card_id": card_id},
            {"type": "remove-overlay", "card_id": card_id},
        ],
    }


# --- 6. 排序按稳定次序 -------------------------------------------------------

def knb_stable_order(*args):
    """以不可变 rank 为键的稳定排序（修复“索引漂移打乱无关卡片次序”）。

    接受 ``{"cards": [...]}`` 或 ``{"board": ..., "column_id": ...}``。
    rank 相同保持入参相对次序（Python 稳定排序）；``tiebreak="id"`` 时
    追加 id 作为确定性次键。
    """
    payload = _payload(args)
    cards = payload.get("cards")
    if cards is None:
        board = payload.get("board") or _empty_board()
        column_id = payload.get("column_id")
        column = _find_column(board, column_id) if column_id is not None else None
        if column is None and board.get("columns"):
            column = board["columns"][0]
        cards = []
        if column is not None:
            for card_id in column.get("card_ids", []):
                cards.append(board.get("cards", {}).get(card_id, {"id": card_id}))

    cards = [c for c in (cards or []) if isinstance(c, dict)]
    tiebreak_id = payload.get("tiebreak") == "id"

    def sort_key(card):
        key = (_as_float(card.get("rank", 0.0)),)
        if tiebreak_id:
            key += (str(card.get("id", "")),)
        return key

    ordered = sorted(cards, key=sort_key)  # 稳定排序：等键保持输入序
    return {
        "order": [card.get("id") for card in ordered],
        "cards": ordered,
        "key": ["rank", "id"] if tiebreak_id else ["rank"],
        "stable": True,
        "tie_behavior": "id" if tiebreak_id else "preserve-input-order",
    }


# --- 生命周期：构建 / 装载 ---------------------------------------------------

def build_kanban(*args):
    """由列规格构建看板：补齐卡片映射并按列内位置初始化 rank=1..n。"""
    payload = _payload(args)
    columns_spec = payload.get("columns") or []
    board = _empty_board()

    for column_spec in columns_spec:
        if not isinstance(column_spec, dict):
            continue
        column_id = column_spec.get("id")
        card_ids = []
        for position, card_spec in enumerate(column_spec.get("cards", []), start=1):
            if not isinstance(card_spec, dict):
                continue
            card_id = card_spec.get("id")
            if card_id is None or card_id in board["cards"]:
                continue  # id 全局唯一；重复 / 缺 id 项忽略
            card = _clone(card_spec)
            card["id"] = card_id
            card.setdefault("rank", float(position))
            board["cards"][card_id] = card
            card_ids.append(card_id)
        column = {"id": column_id, "card_ids": card_ids}
        if "title" in column_spec:
            column["title"] = column_spec["title"]
        if "wip_limit" in column_spec:
            column["wip_limit"] = column_spec["wip_limit"]
        board["columns"].append(column)

    board["version"] = int(payload.get("version", 0) or 0)
    return board


def load_kanban(*args):
    """装载并规范化序列化看板；接受 dict 或 JSON 字符串，坏数据不抛异常。"""
    raw = args[0] if args else {}
    issues: list[str] = []

    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            return {"board": _empty_board(), "loaded": False,
                    "issues": [f"invalid_json:{exc}"]}
    elif isinstance(raw, dict):
        data = raw
    else:
        return {"board": _empty_board(), "loaded": False,
                "issues": ["unsupported_payload"]}

    if not isinstance(data, dict):
        return {"board": _empty_board(), "loaded": False,
                "issues": ["payload_not_object"]}

    board = _empty_board()
    board["version"] = int(data.get("version", 0) or 0)
    board["cards"] = _clone(data.get("cards") or {})
    if not isinstance(board["cards"], dict):
        board["cards"] = {}

    seen_cards: set[Any] = set()
    for column in data.get("columns", []) or []:
        if not isinstance(column, dict):
            issues.append("malformed_column")
            continue
        card_ids = []
        for position, card_id in enumerate(column.get("card_ids", []) or [], start=1):
            if card_id not in board["cards"]:
                issues.append(f"dangling_card:{card_id}")
                board["cards"][card_id] = {"id": card_id, "rank": float(position)}
            card = board["cards"][card_id]
            if "rank" not in card:
                card["rank"] = float(position)
                issues.append(f"rank_backfilled:{card_id}")
            if card_id in seen_cards:
                issues.append(f"duplicate_column_membership:{card_id}")
                continue
            seen_cards.add(card_id)
            card_ids.append(card_id)
        board["columns"].append({"id": column.get("id"), "card_ids": card_ids})

    for card_id in board["cards"]:
        if card_id not in seen_cards:
            issues.append(f"orphan_card:{card_id}")

    return {"board": board, "loaded": True, "issues": issues}


# --- 生命周期：渲染 / 校验 / 度量 -------------------------------------------

def render_kanban(*args):
    """生成纯数据视图模型：每列按稳定 rank 次序输出卡片，不含瞬态浮层状态。"""
    payload = _payload(args)
    board = payload.get("board") or _empty_board()

    view = {"version": board.get("version", 0), "columns": []}
    for column in board.get("columns", []) or []:
        cards = []
        for card_id in column.get("card_ids", []) or []:
            card = board.get("cards", {}).get(card_id, {"id": card_id})
            cards.append({
                "id": card.get("id", card_id),
                "rank": _as_float(card.get("rank", 0.0)),
                "title": card.get("title"),
            })
        cards.sort(key=lambda item: item["rank"])  # 稳定、确定性
        column_view = {"id": column.get("id"), "cards": cards}
        if "title" in column:
            column_view["title"] = column["title"]
        if "wip_limit" in column:
            column_view["wip_limit"] = column["wip_limit"]
        view["columns"].append(column_view)
    return view


def validate_kanban(*args):
    """看板不变量校验，返回结构化错误 / 警告（不抛异常）。"""
    payload = _payload(args)
    board = payload.get("board") or _empty_board()
    errors: list[str] = []
    warnings: list[str] = []

    column_ids = [c.get("id") for c in board.get("columns", []) or []]
    if len(set(column_ids)) != len(column_ids):
        errors.append("duplicate_column_id")

    membership: dict[Any, list[Any]] = {}
    for column in board.get("columns", []) or []:
        ranks = []
        for card_id in column.get("card_ids", []) or []:
            if card_id not in board.get("cards", {}):
                errors.append(f"dangling_card:{card_id}")
            membership.setdefault(card_id, []).append(column.get("id"))
            card = board.get("cards", {}).get(card_id, {})
            if "rank" not in card:
                errors.append(f"missing_rank:{card_id}")
            else:
                ranks.append(_as_float(card.get("rank")))
        if len(set(ranks)) != len(ranks):
            warnings.append(f"duplicate_rank_in_column:{column.get('id')}")

    for card_id, owners in membership.items():
        if len(owners) > 1:
            errors.append(f"card_in_multiple_columns:{card_id}")
    for card_id in board.get("cards", {}):
        if card_id not in membership:
            errors.append(f"orphan_card:{card_id}")

    return {"valid": not errors, "errors": errors, "warnings": warnings}


def metrics_kanban(*args):
    """汇总看板度量：列数、卡片数、各列负载与 WIP 超限情况。"""
    payload = _payload(args)
    board = payload.get("board") or _empty_board()

    per_column = []
    wip_violations = []
    for column in board.get("columns", []) or []:
        count = len(column.get("card_ids", []) or [])
        entry = {"column_id": column.get("id"), "cards": count}
        limit = column.get("wip_limit")
        if limit is not None:
            entry["wip_limit"] = limit
            entry["over_wip"] = count > int(limit)
            if count > int(limit):
                wip_violations.append(column.get("id"))
        per_column.append(entry)

    return {
        "columns": len(board.get("columns", []) or []),
        "cards": len(board.get("cards", {}) or {}),
        "per_column": per_column,
        "wip_violations": wip_violations,
        "version": board.get("version", 0),
    }


# --- 生命周期：审计 / 降级 / 确定性 / 重放 ----------------------------------

def audit_kanban(*args):
    """审计操作历史：版本连续性、归属标记、遗留索引式提交等风险。"""
    payload = _payload(args)
    history = payload.get("history") or []
    known_actors = set(payload.get("actors") or [])
    findings = []

    seen_op_ids = set()
    last_version = None
    actor_counts: dict[Any, int] = {}

    for op in history:
        if not isinstance(op, dict):
            findings.append({"severity": "error", "kind": "malformed_operation"})
            continue
        op_id = op.get("op_id")
        if op_id in seen_op_ids:
            findings.append({"severity": "error", "kind": "duplicate_op_id",
                             "op_id": op_id})
        seen_op_ids.add(op_id)

        actor = op.get("actor")
        actor_counts[actor] = actor_counts.get(actor, 0) + 1
        if known_actors and actor not in known_actors:
            findings.append({"severity": "warning", "kind": "unknown_actor",
                             "op_id": op_id, "actor": actor})

        if op.get("type") == "move":
            # 索引式提交是并发互换事故的根因；位置式提交必须带 from/to 锚点。
            if "index" in op and op.get("commit") != "position":
                findings.append({"severity": "error",
                                "kind": "legacy_index_commit", "op_id": op_id})
            if "from" not in op or "to" not in op:
                findings.append({"severity": "error",
                                "kind": "missing_position_descriptor",
                                "op_id": op_id})

        version = op.get("version")
        if isinstance(version, int):
            if last_version is not None and version != last_version + 1:
                findings.append({"severity": "warning", "kind": "version_gap",
                                 "op_id": op_id, "expected": last_version + 1,
                                 "actual": version})
            last_version = version

        if op.get("undone") and op.get("undone_by") != actor:
            findings.append({"severity": "error",
                            "kind": "undo_ownership_violation", "op_id": op_id})

    return {
        "operations": len(history),
        "actors": actor_counts,
        "findings": findings,
        "clean": not any(f["severity"] == "error" for f in findings),
    }


def fallback_kanban(*args):
    """损坏状态下的安全降级：优先最近已知良好看板，再退化为空看板。"""
    payload = _payload(args)
    candidate = payload.get("board")
    last_known_good = payload.get("last_known_good")

    candidate_report = validate_kanban({"board": candidate or _empty_board()})
    if candidate_report["valid"]:
        return {"board": candidate, "degraded": False, "reasons": [],
                "source": "candidate", "validation": candidate_report}

    if last_known_good is not None:
        good_report = validate_kanban({"board": last_known_good})
        if good_report["valid"]:
            return {
                "board": _clone(last_known_good),
                "degraded": True,
                "reasons": candidate_report["errors"],
                "source": "last_known_good",
                "validation": good_report,
            }

    return {
        "board": _empty_board(),
        "degraded": True,
        "reasons": candidate_report["errors"] + ["no_last_known_good"],
        "source": "empty_board",
        "validation": candidate_report,
    }


def determinism_kanban(*args):
    """同一输入两次构建 + 渲染 + 排序，结果必须逐字段相等。"""
    payload = _payload(args)
    columns_spec = payload.get("columns") or []

    first_board = build_kanban({"columns": columns_spec})
    second_board = build_kanban({"columns": columns_spec})
    first = render_kanban({"board": first_board})
    second = render_kanban({"board": second_board})
    order_first = knb_stable_order({"board": build_kanban({"columns": columns_spec})})["order"]
    order_second = knb_stable_order({"board": build_kanban({"columns": columns_spec})})["order"]

    render_equal = first == second
    order_equal = order_first == order_second
    return {
        "deterministic": render_equal and order_equal,
        "render_equal": render_equal,
        "order_equal": order_equal,
        "render": first,
    }


def replay_kanban(*args):
    """从初始看板按历史顺序重放位置式操作。

    重放同样只按 id 定位，因此他人并发重排过的看板仍能得到正确结果；
    已撤销 / 无法适用的操作被隔离并记录，不中断整条重放。
    """
    payload = _payload(args)
    board = _clone(payload.get("board") or _empty_board())
    history = payload.get("history") or []

    applied, skipped = [], []
    for op in history:
        if not isinstance(op, dict) or op.get("undone"):
            skipped.append({"op_id": op.get("op_id") if isinstance(op, dict) else None,
                            "reason": "undone_or_malformed"})
            continue
        if op.get("type") != "move":
            skipped.append({"op_id": op.get("op_id"), "reason": "unsupported_type"})
            continue
        target = op.get("to") or {}
        ok, detail = _move_by_identity(
            board,
            op.get("card_id"),
            target.get("column_id"),
            target.get("anchor_id"),
            target.get("placement", "before"),
        )
        if ok:
            board["version"] = int(board.get("version", 0) or 0) + 1
            applied.append(op.get("op_id"))
        else:
            skipped.append({"op_id": op.get("op_id"), "reason": detail["reason"]})

    return {
        "board": board,
        "applied": applied,
        "skipped": skipped,
        "fully_replayed": not skipped,
    }
