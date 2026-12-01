import pytest
import web.kanban as mod

CASES = [
    ("knb_drop_hit", (1,)),
    ("knb_scroll_cap", (1,)),
    ("knb_position_commit", (1,)),
    ("knb_undo_owner", (1,)),
    ("knb_overlay_page", (1,)),
    ("knb_stable_order", (1,)),
    ("load_kanban", (1,)),
    ("build_kanban", (1,)),
    ("render_kanban", (1,)),
    ("validate_kanban", (1,)),
    ("metrics_kanban", (1,)),
    ("audit_kanban", (1,)),
    ("fallback_kanban", (1,)),
    ("determinism_kanban", (1,)),
    ("replay_kanban", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
