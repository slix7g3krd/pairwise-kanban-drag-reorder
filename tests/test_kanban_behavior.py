"""web/kanban.py 六项修复的行为测试（对应看板反馈的六个原则）。

与 tests/test_kanban.py 的契约冒烟互补：这里用具体场景锁定
“落点按元素命中 / 滚动按速度上限 / 提交按元素位置 / 撤销按操作归属 /
浮层按页面归属 / 排序按稳定次序”的可观察行为。
"""

import pytest

import web.kanban as k


@pytest.fixture()
def board():
    return k.build_kanban({"columns": [
        {"id": "todo", "title": "待办", "cards": [
            {"id": "c1", "title": "A"},
            {"id": "c2", "title": "B"},
            {"id": "c3", "title": "C"},
        ]},
        {"id": "done", "title": "完成", "cards": [
            {"id": "c4", "title": "D"},
        ]},
    ]})


COLUMN_WITH_RECTS = {
    "id": "todo",
    "scroll_top": 200,
    "scroll_left": 0,
    "cards": [
        {"id": "c1", "rect": {"x": 0, "y": 300, "w": 100, "h": 40}},
        {"id": "c2", "rect": {"x": 0, "y": 340, "w": 100, "h": 40}},
        {"id": "c3", "rect": {"x": 0, "y": 380, "w": 100, "h": 40}},
    ],
}


# 1. 落点按元素命中 -----------------------------------------------------------

def test_drop_hit_uses_document_coordinates_after_scroll():
    hit = k.knb_drop_hit({"column": COLUMN_WITH_RECTS,
                          "pointer": {"x": 10, "y": 150},
                          "dragging_id": "c3"})
    # 视口 y=150 + scroll_top 200 => 文档 y=350，落在 c2 上半 => before c2
    assert hit["hit_id"] == "c2"
    assert hit["placement"] == "before"
    assert hit["index"] == 1
    assert hit["document_point"] == [10.0, 350.0]


def test_drop_hit_excludes_dragging_card():
    hit_self = k.knb_drop_hit({"column": COLUMN_WITH_RECTS,
                               "pointer": {"x": 10, "y": 190},
                               "dragging_id": "c3"})
    assert hit_self["hit_id"] != "c3"


def test_drop_hit_empty_column_is_structured():
    r = k.knb_drop_hit(1)  # 契约标量入参
    assert r["method"] == "element-hit" and r["hit_id"] is None


# 2. 滚动按速度上限 -----------------------------------------------------------

def test_scroll_speed_hard_capped():
    slow = k.knb_scroll_cap({"edge": "bottom", "scroll_top": 10,
                             "scroll_height": 1000, "client_height": 400,
                             "dwell_ms": 10000, "max_speed": 900,
                             "delta_ms": 16})
    assert slow["velocity"] == 900
    assert slow["velocity_capped"] is True
    assert 0 <= slow["scroll_top"] <= slow["max_scroll"] == 600


def test_scroll_clamps_position_and_kills_velocity_at_boundary():
    edge = k.knb_scroll_cap({"edge": "bottom", "scroll_top": 600,
                             "scroll_height": 1000, "client_height": 400,
                             "dwell_ms": 10000, "max_speed": 900,
                             "delta_ms": 50})
    assert edge["scroll_top"] == 600
    assert edge["velocity"] == 0
    assert edge["at_boundary"] is True


def test_scroll_top_edge():
    top_edge = k.knb_scroll_cap({"edge": "top", "scroll_top": 0,
                                 "scroll_height": 1000, "client_height": 400,
                                 "dwell_ms": 5000})
    assert top_edge["scroll_top"] == 0 and top_edge["velocity"] == 0


# 3. 提交按元素位置 -----------------------------------------------------------

def test_position_commit_identity_anchors_survive_concurrent_moves(board):
    r1 = k.knb_position_commit({"board": board, "actor": "u1", "op_id": "op-1",
                                "move": {"card_id": "c1", "column_id": "done",
                                         "anchor_id": "c4", "placement": "after"}})
    assert r1["committed"]
    assert r1["board"]["columns"][1]["card_ids"] == ["c4", "c1"]
    assert r1["operation"]["commit"] == "position"
    assert "index" not in r1["operation"]

    r2 = k.knb_position_commit({"board": r1["board"], "actor": "u2", "op_id": "op-2",
                                 "move": {"card_id": "c4", "column_id": "todo",
                                          "anchor_id": "c2", "placement": "before"}})
    assert r2["board"]["columns"][0]["card_ids"] == ["c4", "c2", "c3"]

    r3 = k.knb_position_commit({"board": r2["board"], "actor": "u1", "op_id": "op-3",
                                 "move": {"card_id": "c2", "column_id": "done",
                                          "anchor_id": "c1", "placement": "after"}})
    assert r3["board"]["columns"][1]["card_ids"] == ["c1", "c2"]


def test_position_commit_never_mutates_input(board):
    snapshot = [c["card_ids"][:] for c in board["columns"]]
    k.knb_position_commit({"board": board, "actor": "u1",
                           "move": {"card_id": "c1", "column_id": "done",
                                    "anchor_id": "c4", "placement": "after"}})
    assert [c["card_ids"] for c in board["columns"]] == snapshot


def test_position_commit_missing_target_is_structured_failure(board):
    r = k.knb_position_commit({"board": board,
                               "move": {"card_id": "c1", "column_id": "nope"}})
    assert r["committed"] is False and r["reason"] == "column_missing"


# 4. 撤销按操作归属 -----------------------------------------------------------

def test_undo_only_touches_actors_own_latest_op(board):
    r1 = k.knb_position_commit({"board": board, "actor": "u1", "op_id": "op-1",
                                "move": {"card_id": "c1", "column_id": "done",
                                         "anchor_id": "c4", "placement": "after"}})
    r2 = k.knb_position_commit({"board": r1["board"], "actor": "u2", "op_id": "op-2",
                                 "move": {"card_id": "c4", "column_id": "todo",
                                          "anchor_id": "c2", "placement": "before"}})
    r3 = k.knb_position_commit({"board": r2["board"], "actor": "u1", "op_id": "op-3",
                                 "move": {"card_id": "c2", "column_id": "done",
                                          "anchor_id": "c1", "placement": "after"}})
    history = [r1["operation"], r2["operation"], r3["operation"]]

    undo = k.knb_undo_owner({"actor": "u1", "board": r3["board"], "history": history})
    assert undo["undone"] and undo["undone_op"] == "op-3"
    assert undo["foreign_ops_touched"] == 0
    assert undo["board"]["columns"][0]["card_ids"][0] == "c4"  # u2 的效果保留

    undo_u2 = k.knb_undo_owner({"actor": "u2", "board": undo["board"],
                                 "history": undo["history"]})
    assert undo_u2["undone"] and undo_u2["undone_op"] == "op-2"
    op1 = next(op for op in undo_u2["history"] if op["op_id"] == "op-1")
    assert op1["undone"] is False

    none = k.knb_undo_owner({"actor": "u9", "board": undo_u2["board"],
                             "history": undo_u2["history"]})
    assert none["undone"] is False and none["reason"] == "no_owned_operation"


# 5. 浮层按页面归属 -----------------------------------------------------------

def test_overlay_same_page_renders_other_page_dismisses():
    ov = {"card_id": "c2", "page_id": "board-1", "x": 8, "y": 8}
    same = k.knb_overlay_page({"overlay": ov, "current_page_id": "board-1"})
    assert same["visible"] is True and same["action"] == "render"
    assert same["mount"] == "page:board-1#overlay-root"

    switched = k.knb_overlay_page({"overlay": ov, "current_page_id": "board-2"})
    assert switched["visible"] is False and switched["action"] == "dismiss"
    assert [c["type"] for c in switched["cleanup"]] == ["cancel-drag", "remove-overlay"]


# 6. 排序按稳定次序 -----------------------------------------------------------

def test_stable_order_by_rank_ignores_array_reversal(board):
    board["columns"][0]["card_ids"].reverse()
    ordered = k.knb_stable_order({"board": board, "column_id": "todo"})
    assert ordered["order"] == ["c1", "c2", "c3"]
    assert ordered["stable"] is True


def test_stable_order_tie_preserves_input_then_id_tiebreak():
    tied = k.knb_stable_order({"cards": [
        {"id": "z", "rank": 1.0}, {"id": "a", "rank": 1.0}, {"id": "m", "rank": 2.0}]})
    assert tied["order"] == ["z", "a", "m"]
    by_id = k.knb_stable_order({"cards": [
        {"id": "z", "rank": 1.0}, {"id": "a", "rank": 1.0}], "tiebreak": "id"})
    assert by_id["order"] == ["a", "z"]


# 生命周期联动 ----------------------------------------------------------------

def test_lifecycle_pipeline_and_bad_data():
    loaded = k.load_kanban({"columns": [{"id": "todo", "card_ids": ["c1", "c2"]}],
                             "cards": {"c1": {"rank": 1.0}, "c2": {"rank": 2.0}}})
    assert loaded["loaded"] is True and loaded["issues"] == []
    view = k.render_kanban({"board": loaded["board"]})
    assert view["columns"][0]["cards"][0]["id"] == "c1"
    assert k.validate_kanban({"board": loaded["board"]})["valid"] is True
    metrics = k.metrics_kanban({"board": loaded["board"]})
    assert metrics["cards"] == 2 and metrics["columns"] == 1

    bad_json = k.load_kanban("{not-json")
    assert bad_json["loaded"] is False

    fallback = k.fallback_kanban(
        {"board": {"columns": [{"id": "x", "card_ids": ["ghost"]}], "cards": {}},
         "last_known_good": loaded["board"]})
    assert fallback["degraded"] is True and fallback["source"] == "last_known_good"

    det = k.determinism_kanban({"columns": [{"id": "todo", "cards": [{"id": "a"}, {"id": "b"}]}]})
    assert det["deterministic"] is True

    replay = k.replay_kanban({"board": k.build_kanban({"columns": [
        {"id": "todo", "cards": [{"id": "c1"}, {"id": "c2"}]}]}), "history": [
        {"op_id": "op-1", "type": "move", "card_id": "c2",
         "to": {"column_id": "todo", "anchor_id": "c1", "placement": "after"}},
    ]})
    assert replay["applied"] == ["op-1"] and replay["skipped"] == []


def test_all_entries_accept_scalar_and_return_dict():
    for name in ("knb_drop_hit", "knb_scroll_cap", "knb_position_commit",
                 "knb_undo_owner", "knb_overlay_page", "knb_stable_order",
                 "load_kanban", "build_kanban", "render_kanban", "validate_kanban",
                 "metrics_kanban", "audit_kanban", "fallback_kanban",
                 "determinism_kanban", "replay_kanban"):
        result = getattr(k, name)(1)
        assert isinstance(result, dict), name
