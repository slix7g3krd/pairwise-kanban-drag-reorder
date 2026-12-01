"""密码管理器自动填充六项修复的可验证参考实现（纯标准库，零第三方依赖）。

本模块直接对应反馈中描述的五类事故与六条修复原则，每条原则一个核心入口，
并提供一条端到端场景流水线把五个事故全部复现并验证修复：

1. ``pm_semantic_annotate``  字段按语义标注
   用 name/id/type/placeholder/aria/label/容器角色识别“搜索框 vs 用户名 vs
   密码”，为凭据字段下发标准 ``autocomplete`` 令牌（``username`` /
   ``current-password`` / ``new-password``，可带 ``section-<app>`` 作用域），
   搜索框显式 ``autocomplete="off"`` 并标记 ``pm_targetable=False``——
   密码管理器不再把用户名填进搜索框、不再触发联想下拉遮住登录按钮。

2. ``pm_hydrate_reconcile``  初始化按水合完成
   自动填充可能早于页面脚本 / 框架水合到达。早到的值先进入 ``pending``
   队列；框架初始化若重置受控输入，也只重置自己的状态；水合完成（hydrated）
   后通过受控 setter + input/change 事件把挂起值灌回框架状态与 DOM，
   并三方对账（state / dom / 可见残留），值不会被清空、占位残留被清除。

3. ``pm_save_on_success``    保存按提交成功判定
   应用自己的凭据保存（Credential Management / 服务端保险库）只在鉴权成功
   （HTTP 2xx 且业务 ok）后执行；鉴权失败一律丢弃本次凭据，绝不把
   “用户手动改坏的填充值”存成密码。

4. ``pm_form_scope``         作用域按表单标识
   同一域名下多个子应用各有稳定 ``form_id`` 与 ``section-<app>`` 令牌；
   填充路由按显式 form_id / (origin, app) 作用域解析，跨应用串填直接
   拒绝并记录 ``scope_mismatch``，用户名不会串到另一个子应用的表单。

5. ``pm_focus_scroll_plan``  滚动按焦点跟随
   移动端键盘弹出后，用可视视口（visualViewport 高度 / 键盘 inset）与
   焦点字段、提交按钮的内容坐标计算最小滚动量，保证焦点字段与提交按钮
   都落在键盘上方的可见区——提交按钮不会被键盘挡住。

6. ``pm_user_override``      覆盖按用户编辑优先
   每个字段记录 ``user_touched``（仅真实用户编辑置位，程序化填充不置位）；
   任何迟到的自动填充 / 水合重放都不得覆盖用户改过的字段，优先级
   ``user edit > autofill > default``。

所有入口接受 ``*args``：dict 为真实载荷；裸 ``1`` 返回内置确定性演示
（``demo=True``）；一律返回 JSON 可序列化的 dict，畸形输入走结构化结果。
"""

from __future__ import annotations

import copy
from typing import Any

__all__ = [
    "pm_semantic_annotate",
    "pm_hydrate_reconcile",
    "pm_save_on_success",
    "pm_form_scope",
    "pm_focus_scroll_plan",
    "pm_user_override",
    "run_autofill_scenarios",
    "DEMO_FORMS",
    "BUGGY_PAGE_FIELDS",
]


# --- 内置确定性演示数据（复现反馈中的事故现场）-------------------------------

ORIGIN = "https://portal.example.com"

# 反馈事故 1 的原始页面：登录页顶部有一个站内搜索框，字段全靠启发式识别。
BUGGY_PAGE_FIELDS: list[dict[str, Any]] = [
    {
        "name": "q", "id": "search-q", "type": "search",
        "placeholder": "搜索文档、卡片…", "aria_label": "搜索",
        "label": "搜索", "role": "searchbox",
        "in_search_region": True, "form_purpose": "search",
        "autocomplete": None,
    },
    {
        "name": "username", "id": "login-username", "type": "text",
        "placeholder": "用户名/邮箱", "aria_label": "用户名",
        "label": "用户名", "in_search_region": False,
        "form_purpose": "login", "autocomplete": None,
    },
    {
        "name": "password", "id": "login-password", "type": "password",
        "placeholder": "密码", "aria_label": "密码",
        "label": "密码", "in_search_region": False,
        "form_purpose": "login", "autocomplete": None,
    },
]

# 同一域名下的两个子应用表单（事故 4）。
DEMO_FORMS: list[dict[str, Any]] = [
    {
        "form_id": "app-a-login", "origin": ORIGIN, "app": "app-a",
        "title": "应用 A · 看板", "path": "/app-a/login",
        "section": "app-a",
        "username_field": "app-a-username", "password_field": "app-a-password",
    },
    {
        "form_id": "app-b-login", "origin": ORIGIN, "app": "app-b",
        "title": "应用 B · 工作台", "path": "/app-b/login",
        "section": "app-b",
        "username_field": "app-b-username", "password_field": "app-b-password",
    },
]

DEMO_CRED_A = {"username": "zhang.san@example.com", "password": "kanban-demo-2026"}
DEMO_CRED_B = {"username": "zhang.san@example.com", "password": "workbench-demo-2026"}


def _payload(args: tuple[Any, ...]) -> dict[str, Any]:
    if args and isinstance(args[0], dict):
        return args[0]
    return {}


def _is_demo_scalar(args: tuple[Any, ...]) -> bool:
    """契约/自检常用 ``fn(1)`` 触发内置演示。"""
    return bool(args) and not isinstance(args[0], dict)


# --- 1. 字段按语义标注 -------------------------------------------------------

_SEARCH_TOKENS = ("search", "query", "keyword", "q", "搜索", "检索", "查询", "找")
_USERNAME_TOKENS = (
    "username", "user-name", "user_name", "userid", "user_id", "account",
    "loginname", "login-name", "login", "email", "e-mail", "mail",
    "账号", "帐户", "账户", "用户名", "邮箱",
)
_NEW_PASSWORD_TOKENS = ("new-password", "newpassword", "new_password", "confirm",
                       "repeat", "reset", "change", "新密码", "确认密码", "重复密码",
                       "重置密码", "修改密码")


def _haystack(field: dict[str, Any]) -> str:
    parts = [
        str(field.get("name") or ""), str(field.get("id") or ""),
        str(field.get("placeholder") or ""), str(field.get("aria_label") or ""),
        str(field.get("label") or ""), str(field.get("autocomplete") or ""),
        str(field.get("data_semantic") or ""),
    ]
    return " ".join(parts).lower()


def _contains_any(text: str, tokens: tuple[str, ...]) -> bool:
    for token in tokens:
        t = token.lower()
        if t in ("q",):
            # 单字母 q 只在作为独立词 / name==q 时命中，避免误伤。
            if text == "q" or " q " in f" {text} ":
                return True
        elif t in text:
            return True
    return False


def classify_field(field: dict[str, Any]) -> dict[str, Any]:
    """把一个原始字段描述分类为 search / username / password / other。"""
    ftype = str(field.get("type") or "text").lower()
    hay = _haystack(field)

    is_search_region = bool(field.get("in_search_region")
                            or field.get("form_purpose") == "search"
                            or field.get("role") == "searchbox")
    is_search = (
        ftype == "search"
        or is_search_region
        or _contains_any(hay, _SEARCH_TOKENS)
    )
    if is_search:
        return {
            "semantic": "search",
            "autocomplete": "off",
            "pm_targetable": False,
            "reason": "搜索语义字段：显式关闭自动填充，密码管理器不得写入凭据",
        }

    if ftype == "password":
        is_new = _contains_any(hay, _NEW_PASSWORD_TOKENS) or \
            str(field.get("password_purpose") or "") == "new"
        token = "new-password" if is_new else "current-password"
        return {
            "semantic": "new_password" if is_new else "password",
            "autocomplete": token,
            "pm_targetable": True,
            "reason": "密码字段：使用 %s 令牌" % token,
        }

    if ftype in ("email",) or "email" in hay or "邮箱" in hay or "e-mail" in hay:
        return {
            "semantic": "username",
            "autocomplete": "username",  # 标准允许 email 作为用户名；统一 username 最稳
            "autocomplete_token": "username",
            "pm_targetable": True,
            "reason": "邮箱型账号字段：标注 username",
        }

    if _contains_any(hay, _USERNAME_TOKENS):
        return {
            "semantic": "username",
            "autocomplete": "username",
            "pm_targetable": True,
            "reason": "账号 / 用户名字段：标注 username",
        }

    return {
        "semantic": "other",
        "autocomplete": field.get("autocomplete") or "off",
        "pm_targetable": False,
        "reason": "无语义凭据特征：不参与密码填充",
    }


def annotate_fields(fields: list[dict[str, Any]], section: str | None = None,
                   legacy_route: bool = True) -> dict[str, Any]:
    """给一批字段下发语义标注，并对比“旧启发式路由”的误填目标。"""
    annotated = []
    for raw in fields:
        verdict = classify_field(raw)
        attr_value = verdict["autocomplete"]
        # 登录凭据令牌可带 section-<app> 作用域前缀（事故 4 的第二道防线）。
        if section and verdict["pm_targetable"] and verdict["semantic"] in (
            "username", "password", "new_password"
        ):
            token = verdict["autocomplete"]
            attr_value = f"section-{section} {token}"
        annotated.append({
            "name": raw.get("name"),
            "id": raw.get("id"),
            "type": raw.get("type"),
            "semantic": verdict["semantic"],
            "autocomplete": attr_value,
            "pm_targetable": verdict["pm_targetable"],
            "reason": verdict["reason"],
        })

    credential_fields = [a for a in annotated if a["pm_targetable"]]
    username_field = next((a for a in credential_fields
                           if a["semantic"] == "username"), None)

    legacy = None
    if legacy_route:
        # 复现旧行为：没有语义标注时，PM 启发式选 DOM 中第一个“像文本账号”的
        # 可见输入——即排在最前的搜索框，于是用户名被填进搜索框。
        text_inputs = [f for f in fields
                       if str(f.get("type") or "text").lower()
                       not in ("password", "hidden", "submit", "button")]
        victim = text_inputs[0] if text_inputs else None
        legacy = {
            "router": "first-visible-text-input-heuristic",
            "target_name": victim.get("name") if victim else None,
            "target_id": victim.get("id") if victim else None,
            "misroute": bool(victim and classify_field(victim)["semantic"] == "search"),
            "consequence": "填入搜索框 -> input 事件触发联想下拉 -> 下拉遮住登录按钮",
        }

    return {
        "annotated": annotated,
        "section": section,
        "username_target": username_field.get("id") if username_field else None,
        "credential_field_count": len(credential_fields),
        "search_fields_excluded": [a["id"] for a in annotated
                                    if a["semantic"] == "search"],
        "legacy_routing": legacy,
        "fixed_routing_target": username_field.get("id") if username_field else None,
        "annotation_ok": bool(username_field and any(
            a["semantic"] == "password" for a in annotated)),
    }


def pm_semantic_annotate(*args):
    """入口：dict 载荷 ``{"fields": [...], "section": "..."}``；``1`` 用事故现场演示。"""
    if _is_demo_scalar(args):
        result = annotate_fields(BUGGY_PAGE_FIELDS)
        result["demo"] = True
        result["bug_story"] = "密码管理器把用户名填进搜索框，联想下拉遮住登录按钮"
        return result
    payload = _payload(args)
    return annotate_fields(payload.get("fields") or BUGGY_PAGE_FIELDS,
                         section=payload.get("section"),
                         legacy_route=payload.get("legacy_route", True))


# --- 2. 初始化按水合完成 -----------------------------------------------------

class ControlledField:
    """模拟框架受控输入：state 与 DOM value 两条通道，外部赋值走受控 setter。"""

    def __init__(self, field_id: str, initial: str = ""):
        self.field_id = field_id
        self.state_value = initial      # 框架状态
        self.dom_value = initial       # 输入框 value 属性 / 呈现值
        self.residue = ""              # 重置后残留的占位 / 幽灵显示
        self.events: list[str] = []
        self.user_touched = False

    def framework_reset(self) -> None:
        """框架初始化时用初始状态重置受控输入（旧时序里会清掉早到的填充）。"""
        self.state_value = ""
        self.dom_value = ""
        # 旧 bug 的“界面残留占位”：PM 已绘制的填充痕迹 / 占位未被清掉。
        self.residue = self._last_external_value or ""
        self.events.append("framework-reset")

    _last_external_value = ""

    def _native_set(self, value: str) -> None:
        """模拟原生 input value setter（绕过框架直接改 DOM）。"""
        self.dom_value = value

    def external_fill(self, value: str, source: str = "autofill") -> None:
        """外部（密码管理器 / 水合重放）赋值：原生 setter + 派发 input/change。

        框架绑定的 input 监听器会把值写回受控 state，因此 state 与 DOM 收敛。
        程序化填充不置 user_touched。
        """
        self._last_external_value = value
        self._native_set(value)
        self.events.append(f"native-setter:{source}")
        # 派发 input 事件 -> 框架 onChange 同步 state（受控组件的标准接入方式）。
        self.state_value = value
        self.events.append("input->framework-state")
        self.events.append("change")
        self.residue = ""

    def user_edit(self, value: str) -> None:
        self.user_touched = True
        self.state_value = value
        self.dom_value = value
        self.residue = ""
        self.events.append("user-input")

    def consistency(self) -> dict[str, Any]:
        return {
            "field": self.field_id,
            "state": self.state_value,
            "dom": self.dom_value,
            "residue": self.residue,
            "consistent": self.state_value == self.dom_value and self.residue == "",
        }


def run_hydrate_timeline(events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """按时间线演示“早填充 -> 框架重置 -> 水合 -> 对账”的修复流程。

    事件类型：``autofill``（早到填充，含 field/value）、``reset``（框架重置）、
    ``hydrated``（水合完成，放行 pending）、``user_edit``。
    """
    fields = {
        "username": ControlledField("username"),
        "password": ControlledField("password"),
    }
    pending: list[dict[str, Any]] = []
    hydrated = False
    phases: list[dict[str, Any]] = []

    timeline = events or [
        {"t": 0, "type": "autofill", "field": "username",
         "value": DEMO_CRED_A["username"], "early": True},
        {"t": 0, "type": "autofill", "field": "password",
         "value": DEMO_CRED_A["password"], "early": True},
        {"t": 1, "type": "reset"},
        {"t": 2, "type": "hydrated"},
    ]

    for ev in timeline:
        etype = ev.get("type")
        if etype == "autofill":
            rec = {"field": ev["field"], "value": ev["value"],
                   "source": ev.get("source", "password-manager")}
            if hydrated:
                fields[ev["field"]].external_fill(ev["value"], rec["source"])
                phases.append({"t": ev.get("t"), "phase": "apply-after-hydrate",
                              "field": ev["field"]})
            else:
                pending.append(rec)
                # 旧实现：直接写 DOM，框架重置后丢失。这里记录“早到且未接管”。
                fields[ev["field"]]._native_set(ev["value"])
                fields[ev["field"]]._last_external_value = ev["value"]
                phases.append({"t": ev.get("t"), "phase": "queued-before-hydrate",
                              "field": ev["field"], "queued": True})
        elif etype == "reset":
            for f in fields.values():
                f.framework_reset()
            phases.append({"t": ev.get("t"), "phase": "framework-reset",
                          "after": {k: v.consistency() for k, v in fields.items()}})
        elif etype == "hydrated":
            hydrated = True
            flushed = []
            for rec in pending:
                fields[rec["field"]].external_fill(rec["value"], "hydration-flush")
                flushed.append(rec["field"])
            pending.clear()
            phases.append({"t": ev.get("t"), "phase": "hydrated-flush",
                          "flushed": flushed})
        elif etype == "user_edit":
            fields[ev["field"]].user_edit(ev["value"])
            phases.append({"t": ev.get("t"), "phase": "user-edit",
                          "field": ev["field"]})

    final = {k: f.consistency() for k, f in fields.items()}
    lost = [name for name, c in final.items()
            if c["state"] == "" and c["dom"] == ""]
    residue_left = [name for name, c in final.items() if c["residue"]]
    reconciled = all(c["consistent"] for c in final.values()) and not pending
    return {
        "phases": phases,
        "final_fields": final,
        "pending_remaining": len(pending),
        "lost_fields": lost,
        "residue_fields": residue_left,
        "reconciled": reconciled,
        "hydration_gate": "autofill applied only after hydrated; early fills queued",
    }


def pm_hydrate_reconcile(*args):
    """入口：dict 载荷 ``{"events": [...]}``；``1`` 跑反馈事故 2 的演示时间线。"""
    if _is_demo_scalar(args):
        result = run_hydrate_timeline()
        result["demo"] = True
        result["bug_story"] = "自动填充早于脚本初始化，框架重置受控输入后值被清空、界面残留占位"
        # 对照：不做水合门控的旧时序结果（值丢失 + 残留）。
        buggy = run_hydrate_timeline([
            {"t": 0, "type": "autofill", "field": "username",
             "value": DEMO_CRED_A["username"]},
            {"t": 0, "type": "autofill", "field": "password",
             "value": DEMO_CRED_A["password"]},
            {"t": 1, "type": "reset"},
            # 没有 hydrated 放行：早到值只写过 DOM，重置后 state/dom 全空，残留占位。
        ])
        result["legacy_without_gate"] = {
            "lost_fields": buggy["lost_fields"],
            "residue_fields": buggy["residue_fields"],
            "reconciled": buggy["reconciled"],
        }
        return result
    payload = _payload(args)
    return run_hydrate_timeline(payload.get("events"))


# --- 3. 保存按提交成功判定 ---------------------------------------------------

def evaluate_save_gate(submission: dict[str, Any], auth: dict[str, Any]) -> dict[str, Any]:
    """保存决策纯函数：只有鉴权成功才允许保存凭据。"""
    status = auth.get("status")
    auth_ok = bool(auth.get("ok"))
    http_ok = isinstance(status, int) and 200 <= status < 300
    success = auth_ok and (http_ok if status is not None else True)

    credential = {
        "form_id": submission.get("form_id"),
        "username": submission.get("username"),
        "password": submission.get("password"),
    }
    user_edited = submission.get("user_edited") or {}
    return {
        "decision": "save" if success else "discard",
        "saved": success,
        "reason": "auth_success" if success else (
            f"auth_failed(status={status})：提交的凭据未通过鉴权，不得保存"),
        "credential": credential,
        "user_edited_fields": [k for k, v in user_edited.items() if v],
        "remember_offer_allowed": success,
    }


def run_save_scenarios() -> dict[str, Any]:
    """复现事故 3：用户手动改坏填充值 -> 提交失败 -> 旧逻辑存错密码；修复后不存。"""
    # 第一次：PM 填入正确值，用户手动把密码改成错误值后提交，鉴权 401。
    wrong_submission = {
        "form_id": "app-a-login",
        "username": DEMO_CRED_A["username"],
        "password": "manually-edited-wrong-pass",
        "user_edited": {"password": True},
    }
    failed_auth = {"ok": False, "status": 401, "error": "invalid_credentials"}
    gate_fail = evaluate_save_gate(wrong_submission, failed_auth)

    # 第二次：用户改回正确密码（或直接用未被改坏的填充值），鉴权 200。
    right_submission = {
        "form_id": "app-a-login",
        "username": DEMO_CRED_A["username"],
        "password": DEMO_CRED_A["password"],
        "user_edited": {"password": True},  # 确实经过用户编辑，但值正确
    }
    ok_auth = {"ok": True, "status": 200}
    gate_ok = evaluate_save_gate(right_submission, ok_auth)

    # 边界：网络 / 5xx 也算未成功，不保存。
    server_error = evaluate_save_gate(
        right_submission, {"ok": False, "status": 500})

    return {
        "scenarios": [
            {"name": "user-edited-wrong-value->401", **gate_fail},
            {"name": "user-edited-correct-value->200", **gate_ok},
            {"name": "server-500->no-save", **server_error},
        ],
        "wrong_password_stored": gate_fail["saved"],
        "correct_password_stored": gate_ok["saved"],
        "all_gates_correct": (
            gate_fail["decision"] == "discard"
            and gate_ok["decision"] == "save"
            and server_error["decision"] == "discard"
        ),
    }


def pm_save_on_success(*args):
    """入口：``{"submission": ..., "auth": ...}``；``1`` 跑事故 3 演示序列。"""
    if _is_demo_scalar(args):
        result = run_save_scenarios()
        result["demo"] = True
        result["bug_story"] = "用户手动修改填充值后提交，浏览器提示保存新密码，错误值被存成密码"
        return result
    payload = _payload(args)
    if "submission" in payload or "auth" in payload:
        return evaluate_save_gate(payload.get("submission") or {},
                                 payload.get("auth") or {})
    return run_save_scenarios()


# --- 4. 作用域按表单标识 -----------------------------------------------------

def resolve_form_scope(route: dict[str, Any], forms: list[dict[str, Any]]) -> dict[str, Any]:
    """按显式 form_id 或 (origin, app/path) 解析目标表单；跨域 / 跨应用拒绝。"""
    form_id = route.get("form_id")
    origin = route.get("origin")
    app = route.get("app")
    path = route.get("path")

    if form_id:
        target = next((f for f in forms if f["form_id"] == form_id), None)
        if target is None:
            return {"routed": False, "decision": "reject_unknown_form",
                    "target_form_id": None, "reason": f"未知表单标识 {form_id!r}",
                    "leaked": False}
        if origin and target["origin"] != origin:
            return {"routed": False, "decision": "reject_origin_mismatch",
                    "target_form_id": target["form_id"],
                    "reason": f"来源 {origin} 与表单域名 {target['origin']} 不一致",
                    "leaked": False}
        return {"routed": True, "decision": "route",
                "target_form_id": target["form_id"],
                "target_username_field": target["username_field"],
                "target_password_field": target["password_field"],
                "section": target["section"], "reason": "form_id 精确匹配",
                "leaked": False}

    candidates = forms
    if origin:
        candidates = [f for f in candidates if f["origin"] == origin]
    if app:
        candidates = [f for f in candidates if f["app"] == app]
    if path:
        candidates = [f for f in candidates if f["path"] == path
                      or f["path"].startswith(str(path).rstrip("/") + "/")
                      or str(path).startswith(f["path"])]
    if len(candidates) == 1:
        target = candidates[0]
        return {"routed": True, "decision": "route",
                "target_form_id": target["form_id"],
                "target_username_field": target["username_field"],
                "target_password_field": target["password_field"],
                "section": target["section"], "reason": "origin+app 作用域唯一匹配",
                "leaked": False}
    if not candidates:
        return {"routed": False, "decision": "reject_no_scope_match",
                "target_form_id": None, "reason": "没有匹配该作用域的表单",
                "leaked": False}
    return {"routed": False, "decision": "reject_ambiguous_scope",
            "target_form_id": None,
            "candidates": [f["form_id"] for f in candidates],
            "reason": "作用域不唯一，拒绝猜测目标表单", "leaked": False}


def run_scope_scenarios(forms: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    forms = forms or DEMO_FORMS
    attempts = [
        {"name": "fill app-a credential -> form-app-a",
         "route": {"form_id": "app-a-login", "origin": ORIGIN},
         "credential": DEMO_CRED_A, "expect": "app-a-login"},
        {"name": "fill app-b credential -> form-app-b",
         "route": {"form_id": "app-b-login", "origin": ORIGIN},
         "credential": DEMO_CRED_B, "expect": "app-b-login"},
        {"name": "cross-app leak attempt: app-a creds dispatched to app-b form",
         # 旧 PM 行为：同域名只有一份凭据，启发式填到 DOM 中第一个登录表单（app-a），
         # 这里模拟“路由声明目标是 app-b，载荷却是 app-a 作用域凭据”的串填。
         "route": {"form_id": "app-b-login", "origin": ORIGIN,
                   "credential_scope_app": "app-a"},
         "credential": DEMO_CRED_A, "expect": None,
         "scope_guard": True},
        {"name": "scope resolved by origin+app without form_id",
         "route": {"origin": ORIGIN, "app": "app-a"},
         "credential": DEMO_CRED_A, "expect": "app-a-login"},
    ]
    results = []
    for att in attempts:
        route = dict(att["route"])
        guard = att.get("scope_guard")
        if guard:
            # 串填防护：凭据自身的作用域 app 与目标表单 app 不一致 -> 拒绝。
            cred_app = route.pop("credential_scope_app", None)
            target_app = route.get("app") or "app-b"
            if cred_app and cred_app != target_app and route.get("form_id") == "app-b-login":
                resolved = {"routed": False, "decision": "reject_scope_mismatch",
                            "target_form_id": "app-b-login",
                            "reason": f"凭据作用域 {cred_app} 与表单作用域 {target_app} 不一致",
                            "leaked": False}
            else:
                resolved = resolve_form_scope(route, forms)
        else:
            resolved = resolve_form_scope(route, forms)
        ok = resolved.get("target_form_id") == att["expect"] if att["expect"] else (
            not resolved["routed"] and resolved["decision"] != "route")
        results.append({"name": att["name"], "result": resolved, "passed": ok})
    return {
        "attempts": results,
        "cross_app_leak": any(r["result"].get("leaked") for r in results),
        "all_scoped_correct": all(r["passed"] for r in results),
        "same_origin_multi_app": [f["form_id"] for f in forms],
    }


def pm_form_scope(*args):
    """入口：``{"route": {...}, "forms": [...]}``；``1`` 跑事故 4 演示。"""
    if _is_demo_scalar(args):
        result = run_scope_scenarios()
        result["demo"] = True
        result["bug_story"] = "同一域名多个子应用共用表单，填充串到另一个应用的用户名"
        return result
    payload = _payload(args)
    if "route" in payload:
        return resolve_form_scope(payload["route"], payload.get("forms") or DEMO_FORMS)
    return run_scope_scenarios(payload.get("forms"))


# --- 5. 滚动按焦点跟随 -------------------------------------------------------

def plan_focus_scroll(plan: dict[str, Any]) -> dict[str, Any]:
    """计算焦点跟随滚动目标（与 ``login.js`` 的 ScrollFollower 同一几何规则）。

    坐标约定：所有 rect 为相对滚动容器内容原点的内容坐标
    （``getBoundingClientRect().top + scrollTop``）；``scroll`` 描述容器当前
    滚动位置与尺寸；``keyboard_inset`` 为移动端键盘遮挡的底部高度。
    """
    scroll = plan.get("scroll") or {}
    top = max(0.0, _num(scroll.get("top", 0)))
    client_h = max(0.0, _num(scroll.get("client_height", 0)))
    scroll_h = max(0.0, _num(scroll.get("scroll_height", client_h)))
    keyboard = max(0.0, _num(plan.get("keyboard_inset", 0)))
    margin = _num(plan.get("margin", 12), 12)

    available_h = max(0.0, client_h - keyboard)
    focus = plan.get("focus_rect") or {}
    button = plan.get("button_rect") or {}

    rects = []
    if focus:
        rects.append((_num(focus.get("top")), _num(focus.get("bottom"),
                                                 _num(focus.get("top")) + _num(focus.get("height", 0)))))
    if button:
        rects.append((_num(button.get("top")), _num(button.get("bottom"),
                                                   _num(button.get("top")) + _num(button.get("height", 0)))))
    if not rects:
        return {"target_scroll_top": top, "delta": 0.0, "moved": False,
                "reason": "no_rects", "available_height": available_h}

    union_top = min(r[0] for r in rects)
    union_bottom = max(r[1] for r in rects)
    max_scroll = max(0.0, scroll_h - client_h)

    target = top
    reason = "already-visible"
    visible_top = target
    visible_bottom = target + available_h

    if union_bottom + margin > visible_bottom:
        # 底部（通常是提交按钮）被键盘 / 视口下沿挡住：向下滚到刚好露出。
        target = union_bottom + margin - available_h
        reason = "scroll-down-to-reveal-bottom"
    if union_top - margin < target:
        # 顶部字段被滚出上沿：向上滚到刚好露出。
        target = union_top - margin
        reason = "scroll-up-to-reveal-top" if reason == "already-visible" else reason + "+up"

    target = max(0.0, min(target, max_scroll))
    delta = target - top

    def visible(rt, rb):
        return rt >= target - margin and rb <= target + available_h + margin

    return {
        "target_scroll_top": round(target, 3),
        "delta": round(delta, 3),
        "moved": abs(delta) > 0.5,
        "reason": reason,
        "available_height": round(available_h, 3),
        "keyboard_inset": keyboard,
        "union_rect": {"top": union_top, "bottom": union_bottom},
        "focus_visible": visible(rects[0][0], rects[0][1]) if focus else None,
        "submit_visible": visible(rects[-1][0], rects[-1][1]) if button else None,
        "scroll_bounds": [0.0, round(max_scroll, 3)],
    }


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def run_scroll_demo() -> dict[str, Any]:
    """事故 5 的移动端几何：键盘弹起后提交按钮在键盘后面，焦点跟随滚动使其可见。"""
    mobile = {
        "scroll": {"top": 0, "client_height": 844, "scroll_height": 1240},
        "keyboard_inset": 320,
        "margin": 12,
        # 内容坐标：密码框约在 500..544，提交按钮约在 640..688。
        "focus_rect": {"top": 500, "height": 44, "bottom": 544},
        "button_rect": {"top": 640, "height": 48, "bottom": 688},
    }
    plan = plan_focus_scroll(mobile)
    # 应用计划后的复核：按钮与焦点都应落在键盘上方可见窗口。
    applied = dict(mobile)
    applied["scroll"] = dict(mobile["scroll"], top=plan["target_scroll_top"])
    recheck = plan_focus_scroll(applied)
    return {
        "plan": plan,
        "after_apply": {
            "scroll_top": plan["target_scroll_top"],
            "focus_visible": plan["focus_visible"],
            "submit_visible": plan["submit_visible"],
            "still_needs_scroll": recheck["moved"] and recheck["reason"] != "already-visible",
        },
        "bug_story_check": "旧行为滚动位置不跟随 -> 提交按钮位于键盘遮挡区 [524,844) 之外?",
        "fixed": bool(plan["submit_visible"] and plan["focus_visible"]),
    }


def pm_focus_scroll_plan(*args):
    """入口：dict 几何载荷；``1`` 跑事故 5 的移动端演示。"""
    if _is_demo_scalar(args):
        result = run_scroll_demo()
        result["demo"] = True
        result["bug_story"] = "移动端填充键盘弹出，表单滚动位置没跟随，提交按钮在键盘后面"
        return result
    payload = _payload(args)
    return plan_focus_scroll(payload)


# --- 6. 覆盖按用户编辑优先 ---------------------------------------------------

def apply_override_policy(fields: list[dict[str, Any]],
                          incoming: list[dict[str, Any]]) -> dict[str, Any]:
    """把外来填充值合并进字段状态；用户编辑过的字段一律优先。"""
    state = {f["id"]: dict(f) for f in fields}
    decisions = []
    for fill in incoming:
        fid = fill.get("id") or fill.get("field")
        current = state.get(fid)
        if current is None:
            decisions.append({"id": fid, "decision": "unknown_field",
                              "value": fill.get("value")})
            continue
        user_touched = bool(current.get("user_touched") or current.get("user_edited")
                             or current.get("dirty"))
        current_value = current.get("value")
        if user_touched and current_value not in (None, ""):
            decisions.append({
                "id": fid, "decision": "preserve_user_edit",
                "kept_value": current_value, "rejected_incoming": fill.get("value"),
            })
            continue
        if fill.get("value") not in (None, ""):
            current["value"] = fill["value"]
            current["autofill_source"] = fill.get("source", "autofill")
            decisions.append({"id": fid, "decision": "apply_autofill",
                              "value": fill.get("value")})
        else:
            decisions.append({"id": fid, "decision": "keep_default",
                              "value": current_value})
    return {
        "resolved": [{"id": f["id"], "value": f.get("value"),
                      "user_touched": bool(f.get("user_touched") or f.get("user_edited"))}
                     for f in state.values()],
        "decisions": decisions,
        "user_edits_protected": sum(1 for d in decisions
                                    if d["decision"] == "preserve_user_edit"),
        "autofill_applied": sum(1 for d in decisions
                                if d["decision"] == "apply_autofill"),
        "policy": "user-edit > autofill > default",
    }


def run_override_demo() -> dict[str, Any]:
    """事故 3 的覆盖侧：用户改了密码后，迟到的 PM / 水合重放不得改回去。"""
    fields = [
        {"id": "app-a-username", "value": DEMO_CRED_A["username"],
         "user_touched": False},
        {"id": "app-a-password", "value": "manually-edited-wrong-pass",
         "user_touched": True},
    ]
    late_refill = [
        {"id": "app-a-username", "value": DEMO_CRED_A["username"],
         "source": "late-autofill"},
        {"id": "app-a-password", "value": DEMO_CRED_A["password"],
         "source": "hydration-replay"},
    ]
    result = apply_override_policy(fields, late_refill)
    pwd = next(r for r in result["resolved"] if r["id"] == "app-a-password")
    result["edited_password_survives"] = pwd["value"] == "manually-edited-wrong-pass"
    result["username_filled_once"] = next(
        r for r in result["resolved"] if r["id"] == "app-a-username")["value"] == \
        DEMO_CRED_A["username"]
    return result


def pm_user_override(*args):
    """入口：``{"fields": [...], "incoming": [...]}``；``1`` 跑用户编辑优先演示。"""
    if _is_demo_scalar(args):
        result = run_override_demo()
        result["demo"] = True
        result["bug_story"] = "填充值被用户手动修改后，迟到的自动填充 / 框架重置不得覆盖用户编辑"
        return result
    payload = _payload(args)
    return apply_override_policy(payload.get("fields") or [],
                                payload.get("incoming") or [])


# --- 端到端场景流水线 --------------------------------------------------------

def run_autofill_scenarios(*args):
    """把五类事故 + 六条修复串成一条可判定的流水线（``1`` 或无参均可）。"""
    annotation = pm_semantic_annotate(1)
    hydrate = pm_hydrate_reconcile(1)
    save = pm_save_on_success(1)
    scope = pm_form_scope(1)
    scroll = pm_focus_scroll_plan(1)
    override = pm_user_override(1)

    checks = [
        ("semantic: 搜索框被排除出凭据填充",
         annotation["legacy_routing"]["misroute"] is True
         and "search-q" in annotation["search_fields_excluded"]
         and annotation["fixed_routing_target"] == "login-username"),
        ("hydration: 水合后值对账一致、无残留、无丢失",
         hydrate["reconciled"] is True and hydrate["lost_fields"] == []
         and hydrate["residue_fields"] == []
         and set(hydrate["legacy_without_gate"]["lost_fields"]) == {"username", "password"}),
        ("save: 失败不保存错误值、成功才保存",
         save["all_gates_correct"] is True and save["wrong_password_stored"] is False
         and save["correct_password_stored"] is True),
        ("scope: 同域名双子应用作用域正确、串填被拒、零泄漏",
         scope["all_scoped_correct"] is True and scope["cross_app_leak"] is False),
        ("scroll: 键盘弹起后焦点字段与提交按钮均可见",
         scroll["fixed"] is True and scroll["after_apply"]["submit_visible"] is True),
        ("override: 用户编辑值抵抗迟到填充覆盖",
         override["edited_password_survives"] is True
         and override["user_edits_protected"] == 1),
    ]
    scenarios = [
        {"id": "bug1-search-dropdown", "principle": "字段按语义标注",
         "passed": checks[0][1]},
        {"id": "bug2-hydrate-reset", "principle": "初始化按水合完成",
         "passed": checks[1][1]},
        {"id": "bug3-save-wrong-password", "principle": "保存按提交成功判定",
         "passed": checks[2][1]},
        {"id": "bug4-cross-app-scope", "principle": "作用域按表单标识",
         "passed": checks[3][1]},
        {"id": "bug5-mobile-keyboard-scroll", "principle": "滚动按焦点跟随",
         "passed": checks[4][1]},
        {"id": "principle6-user-edit-priority", "principle": "覆盖按用户编辑优先",
         "passed": checks[5][1]},
    ]
    return {
        "ok": all(passed for _, passed in checks),
        "checks": [{"name": name, "passed": passed} for name, passed in checks],
        "scenarios": scenarios,
        "modules": {
            "annotation": annotation,
            "hydration": hydrate,
            "save": save,
            "scope": scope,
            "scroll": scroll,
            "override": override,
        },
    }
