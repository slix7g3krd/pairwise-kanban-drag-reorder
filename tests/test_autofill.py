"""密码管理器六项修复的行为测试 + 前端产物静态契约 + 演示服务器冒烟。

运行：python -m pytest -q
"""

import json
import re
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import web.autofill as af
from web import serve_login

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC = REPO_ROOT / "web" / "static"
HTML = (STATIC / "login.html").read_text(encoding="utf-8")
# 跨行属性排版不影响契约：匹配时把连续空白归一为单个空格。
HTML_NORM = re.sub(r"\s+", " ", HTML)
JS = (STATIC / "login.js").read_text(encoding="utf-8")
CSS = (STATIC / "login.css").read_text(encoding="utf-8")


# ---------------------------------------------------------------- 1. 语义标注

def test_semantic_demo_reproduces_search_misroute_and_fixes_it():
    r = af.pm_semantic_annotate(1)
    assert r["demo"] is True
    legacy = r["legacy_routing"]
    assert legacy["misroute"] is True
    assert legacy["target_id"] == "search-q"
    assert r["search_fields_excluded"] == ["search-q"]
    assert r["fixed_routing_target"] == "login-username"
    annotated = {a["id"]: a for a in r["annotated"]}
    assert annotated["search-q"]["semantic"] == "search"
    assert annotated["search-q"]["autocomplete"] == "off"
    assert annotated["search-q"]["pm_targetable"] is False
    assert annotated["login-username"]["autocomplete"] == "username"
    assert annotated["login-password"]["autocomplete"] == "current-password"
    assert annotated["login-password"]["pm_targetable"] is True


def test_semantic_section_tokens_and_new_password():
    r = af.pm_semantic_annotate({"fields": [
        {"name": "q", "id": "top-search", "type": "search"},
        {"name": "email", "id": "signup-email", "type": "email"},
        {"name": "new_password", "id": "signup-pwd", "type": "password",
         "placeholder": "设置新密码"},
        {"name": "confirm", "id": "confirm-pwd", "type": "password"},
    ], "section": "signup"})
    by_id = {a["id"]: a for a in r["annotated"]}
    assert by_id["top-search"]["autocomplete"] == "off"
    assert by_id["signup-email"]["semantic"] == "username"
    assert by_id["signup-email"]["autocomplete"] == "section-signup username"
    assert by_id["signup-pwd"]["autocomplete"] == "section-signup new-password"
    assert by_id["confirm-pwd"]["semantic"] == "new_password"


# ---------------------------------------------------------------- 2. 水合完成

def test_hydration_demo_reconciles_and_legacy_loses():
    r = af.pm_hydrate_reconcile(1)
    assert r["reconciled"] is True
    assert r["lost_fields"] == []
    assert r["residue_fields"] == []
    assert r["pending_remaining"] == 0
    for name, state in r["final_fields"].items():
        assert state["consistent"] is True
    legacy = r["legacy_without_gate"]
    assert set(legacy["lost_fields"]) == {"username", "password"}
    assert set(legacy["residue_fields"]) == {"username", "password"}


def test_hydration_custom_user_edit_survives_flush():
    r = af.pm_hydrate_reconcile({"events": [
        {"t": 0, "type": "autofill", "field": "username", "value": "a@x.com"},
        {"t": 1, "type": "reset"},
        {"t": 2, "type": "hydrated"},
        {"t": 3, "type": "user_edit", "field": "username", "value": "edited@x.com"},
    ]})
    assert r["reconciled"] is True
    assert r["final_fields"]["username"]["state"] == "edited@x.com"


# ---------------------------------------------------------------- 3. 成功才保存

def test_save_gate_only_on_success():
    bad = af.pm_save_on_success({"submission": {
        "form_id": "app-a-login", "username": "u", "password": "wrong"},
        "auth": {"ok": False, "status": 401}})
    assert bad["decision"] == "discard" and bad["saved"] is False
    ok = af.pm_save_on_success({"submission": {
        "form_id": "app-a-login", "username": "u", "password": "right"},
        "auth": {"ok": True, "status": 200}})
    assert ok["decision"] == "save" and ok["saved"] is True
    server_err = af.pm_save_on_success({"submission": {}, "auth": {"ok": False, "status": 500}})
    assert server_err["decision"] == "discard"


def test_save_demo_story():
    r = af.pm_save_on_success(1)
    assert r["all_gates_correct"] is True
    assert r["wrong_password_stored"] is False
    assert r["correct_password_stored"] is True


# ---------------------------------------------------------------- 4. 表单作用域

def test_scope_demo_blocks_cross_app_leak():
    r = af.pm_form_scope(1)
    assert r["all_scoped_correct"] is True
    assert r["cross_app_leak"] is False
    decisions = [a["result"]["decision"] for a in r["attempts"]]
    assert "reject_scope_mismatch" in decisions
    routed = {a["name"]: a["result"].get("target_form_id") for a in r["attempts"]}
    assert routed["fill app-a credential -> form-app-a"] == "app-a-login"


def test_scope_unknown_and_ambiguous_rejected():
    forms = af.DEMO_FORMS
    unknown = af.pm_form_scope({"route": {"form_id": "nope"}})
    assert unknown["routed"] is False and unknown["decision"] == "reject_unknown_form"
    amb = af.resolve_form_scope({"origin": af.ORIGIN}, forms)
    assert amb["routed"] is False and amb["decision"] == "reject_ambiguous_scope"
    one = af.resolve_form_scope({"origin": af.ORIGIN, "app": "app-b"}, forms)
    assert one["target_form_id"] == "app-b-login"


# ---------------------------------------------------------------- 5. 焦点滚动

def test_scroll_demo_makes_button_visible_above_keyboard():
    r = af.pm_focus_scroll_plan(1)
    assert r["fixed"] is True
    p = r["plan"]
    assert p["target_scroll_top"] == 176.0
    assert p["focus_visible"] is True and p["submit_visible"] is True
    assert p["available_height"] == 524.0
    assert r["after_apply"]["submit_visible"] is True


def test_scroll_planner_already_visible_does_not_move():
    p = af.plan_focus_scroll({
        "scroll": {"top": 100, "client_height": 800, "scroll_height": 2000},
        "keyboard_inset": 0,
        "focus_rect": {"top": 200, "bottom": 240},
        "button_rect": {"top": 300, "bottom": 340},
    })
    assert p["moved"] is False and p["delta"] == 0


def test_scroll_planner_clamps_to_content_bounds():
    p = af.plan_focus_scroll({
        "scroll": {"top": 0, "client_height": 800, "scroll_height": 900},
        "keyboard_inset": 400,  # available 400
        "button_rect": {"top": 700, "bottom": 760},
    })
    # 需要 target = 760+12-400 = 372；max_scroll = 100 -> 钳制到 100
    assert p["target_scroll_top"] == 100
    assert p["scroll_bounds"] == [0.0, 100.0]


# ---------------------------------------------------------------- 6. 用户编辑优先

def test_user_override_protects_edited_value():
    r = af.pm_user_override(1)
    assert r["edited_password_survives"] is True
    assert r["user_edits_protected"] == 1
    pwd = next(x for x in r["resolved"] if x["id"] == "app-a-password")
    assert pwd["value"] == "manually-edited-wrong-pass"


def test_user_override_policy_ordering():
    r = af.apply_override_policy(
        [{"id": "a", "value": "", "user_touched": False},
         {"id": "b", "value": "typed", "user_touched": True}],
        [{"id": "a", "value": "fill-a"}, {"id": "b", "value": "late-fill-b"}])
    by_id = {d["id"]: d["decision"] for d in r["decisions"]}
    assert by_id["a"] == "apply_autofill"
    assert by_id["b"] == "preserve_user_edit"


# ---------------------------------------------------------------- 端到端

def test_end_to_end_scenarios_all_pass():
    r = af.run_autofill_scenarios()
    assert r["ok"] is True
    assert len(r["scenarios"]) == 6
    assert all(s["passed"] for s in r["scenarios"])
    # 所有入口 fn(1) 都返回 JSON 可序列化 dict
    for fn in (af.pm_semantic_annotate, af.pm_hydrate_reconcile,
               af.pm_save_on_success, af.pm_form_scope,
               af.pm_focus_scroll_plan, af.pm_user_override):
        out = fn(1)
        assert isinstance(out, dict)
        json.dumps(out, ensure_ascii=False)


# ---------------------------------------------------------------- 前端静态契约

def test_html_semantic_contract():
    # 搜索框：独立语义区、关闭自动填充、name=q，且不在登录表单内
    assert '<form class="search-form" id="site-search" role="search"' in HTML
    assert 'data-purpose="search"' in HTML
    assert 'id="search-q" name="q" type="search"' in HTML
    assert 'id="search-q"' in HTML and 'autocomplete="off"' in HTML
    assert 'data-semantic="search"' in HTML
    assert 'id="search-suggestions"' in HTML and 'class="suggest-dropdown"' in HTML
    # 两个子应用登录表单：form_id 作用域 + section 令牌 + 标准凭据令牌
    for app, fid in (("a", "app-a-login"), ("b", "app-b-login")):
        assert f'id="form-app-{app}" data-form-id="{fid}" data-app="app-{app}"' in HTML_NORM
        assert f'autocomplete="section-app-{app} username"' in HTML
        assert f'autocomplete="section-app-{app} current-password"' in HTML
        assert f'id="app-{app}-username"' in HTML
        assert f'id="app-{app}-password"' in HTML
        assert f'id="app-{app}-submit"' in HTML
    # 控制台覆盖五类事故复现 + 自检入口
    for btn in ("btn-fill-a", "btn-fill-b", "btn-cross", "btn-timeline",
                "btn-story3-bad", "btn-story3-good", "btn-keyboard", "btn-selfcheck"):
        assert f'id="{btn}"' in HTML
    assert '<script src="login.js" defer></script>' in HTML
    assert 'href="login.css"' in HTML


def test_css_key_fixes_present():
    # 联想下拉有高度上限与内部滚动，不会无限遮住页面
    assert ".suggest-dropdown" in CSS
    assert "max-height: 220px" in CSS
    assert "overflow-y: auto" in CSS
    # 提交按钮具备滚动边距（焦点跟随）
    assert ".submit-btn" in CSS and "scroll-margin-bottom" in CSS
    # 移动端视口与键盘安全区
    assert "viewport-fit=cover" in HTML
    assert "keyboard-open" in CSS and "--demo-keyboard-inset" in CSS


def test_js_implements_six_principles_and_selfcheck():
    for marker in ("classifyField", "legacyFirstTextRoute", "HydrationGate",
                   "runHydrationTimeline", "SaveGate", "ScopeRegistry",
                   "planFocusScroll", "ScrollFollower", "OverridePolicy",
                   "PMBridge", "window.__AUTOFILL_SELFCHECK__",
                   "reject_scope_mismatch", "preserve_user_edit",
                   "scroll-down-to-reveal-bottom", "auth_failed"):
        assert marker in JS, f"login.js 缺少机制标记: {marker}"
    # 自检中的确定性几何期望值与 Python 实现一致
    assert "target_scroll_top === 176" in JS
    # 原生 setter + 事件，保证受控框架能感知填充
    assert "getOwnPropertyDescriptor(proto, 'value')" in JS
    assert "new Event('input', { bubbles: true })" in JS
    # 保存走成功判定；失败分支不调用 Vault.save
    assert "Vault.save(gate.credential)" in JS


def test_js_syntax_if_esprima_available():
    esprima = pytest.importorskip("esprima")
    esprima.parseScript(JS)  # 抛错即失败


# ---------------------------------------------------------------- 演示服务器冒烟

def test_serve_login_api_and_static(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), serve_login.LoginDemoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200 and health["ok"] is True

        with urllib.request.urlopen(base + "/login.html", timeout=5) as resp:
            page = resp.read().decode("utf-8")
            assert resp.status == 200 and 'data-form-id="app-a-login"' in page

        def post_login(form_id, user, pwd):
            req = urllib.request.Request(
                base + "/api/login",
                data=json.dumps({"form_id": form_id, "username": user,
                                 "password": pwd}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        status, body = post_login("app-a-login", "demo@example.com", "kanban-demo-2026")
        assert status == 200 and body["ok"] is True and body["saved_by_gate"] is True
        status, body = post_login("app-a-login", "demo@example.com", "wrong")
        assert status == 401 and body["ok"] is False
        status, body = post_login("app-b-login", "demo@example.com", "workbench-demo-2026")
        assert status == 200 and body["ok"] is True
        status, _ = post_login("unknown-form", "u", "p")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
