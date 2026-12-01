# pairwise-kanban-drag-reorder

## 领域

应用开发

## 主题

看板拖拽落点与协作排序

## 说明

落点按元素命中、提交按元素位置、撤销按操作归属。

## 目录

- `web/__init__.py`
- `web/kanban.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_kanban.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

## 本次实现

### 1. 看板拖拽排序契约（`web/kanban.py`，仓库原生 15 入口）

`web/kanban.py` 的 15 个入口已全部实现，`tests/test_kanban.py` 的 15 个契约用例
与 `tests/test_kanban_behavior.py` 的六场景行为用例全部通过。六个核心入口与
看板反馈的六条原则一一对应：

| 反馈原则 | 入口 | 实现要点 |
|---|---|---|
| 落点按元素命中 | `knb_drop_hit` | 指针视口坐标加回 `scroll_top/left` 还原文档坐标，与卡片矩形求交，按中线判 before/after，排除拖拽卡片 |
| 滚动按速度上限 | `knb_scroll_cap` | `min(base+accel·dwell, max_speed)` 硬截断速度，位置钳制到 `[0, scroll_height-client_height]`，触边归零 |
| 提交按元素位置 | `knb_position_commit` | 操作只携带 `card_id/column_id/anchor_id/placement`，按稳定 id 定位；锚点丢失降级列尾并上报 |
| 撤销按操作归属 | `knb_undo_owner` | 只逆置当前 actor 最近一条未撤销操作，他人操作原样保留（`foreign_ops_touched=0`） |
| 浮层按页面归属 | `knb_overlay_page` | 浮层携带 `page_id`，跨页即 `dismiss` 并发出 `cancel-drag`/`remove-overlay` 清理 |
| 排序按稳定次序 | `knb_stable_order` | 不可变 `rank` 键 + Python 稳定排序，等键保输入序，可选 `tiebreak="id"` |

九个生命周期入口（`load/build/render/validate/metrics/audit/fallback/
determinism/replay`）复用同一套身份式原语；所有写操作在深拷贝上进行，
输入不被修改；所有入口接受 `fn(1)` 标量并返回结构完整的 dict，不抛异常。

### 2. 密码管理器自动填充六项修复（对应本次反馈正文）

本次收到的反馈正文描述的是登录表单 / 密码管理器场景，仓库中原本没有对应
前端代码，因此在不破坏看板契约的前提下新增了一套可运行、可测试的参考实现：

- `web/autofill.py`：零依赖纯策略层，六个核心入口 + 端到端流水线
  `run_autofill_scenarios()`，每条原则都有确定性演示与判定：
  `pm_semantic_annotate`（字段按语义标注）、`pm_hydrate_reconcile`
  （初始化按水合完成）、`pm_save_on_success`（保存按提交成功判定）、
  `pm_form_scope`（作用域按表单标识）、`pm_focus_scroll_plan`
  （滚动按焦点跟随）、`pm_user_override`（覆盖按用户编辑优先）。
- `web/static/login.html` + `login.css` + `login.js`：真实浏览器页面，
  含同域名两个子应用（`app-a`/`app-b`）独立登录表单、语义化
  `autocomplete="section-<app> username|current-password"` 标注、
  独立搜索框（`autocomplete="off"` + `role="search"` + 受限联想下拉）、
  水合门控受控填充、成功才保存的提交门控、表单作用域路由、
  `visualViewport`/键盘 inset 焦点跟随滚动、用户编辑优先合并；
  页面控制台可复现五个事故，并提供 `window.__AUTOFILL_SELFCHECK__()`
  浏览器内六项自检（已在 jsdom 中全部通过、零运行期错误）。
- `web/serve_login.py`：零依赖演示服务器（静态托管 + `POST /api/login`
  演示鉴权）。运行：

  ```bash
  python3 -m web.serve_login --port 8765
  # 打开 http://127.0.0.1:8765/login.html ，点击“运行六项自检”
  ```

- `tests/test_autofill.py`：策略层六项断言、前端产物静态契约、
  JS 语法（有 esprima 时）与演示服务器 HTTP 冒烟。

### 测试与验证

```bash
python -m pytest -q
# 48 passed, 1 skipped（esprima 未安装时 JS 语法用例跳过；
# login.js 已另用 esprima 解析与 jsdom 实际执行验证）
```

另用仓库外的独立自检脚本对 `web/kanban.py` 跑过六场景端到端断言
（落点坐标 / 速度上限 / 并发身份提交 / 归属撤销 / 页面浮层 / 稳定排序 /
生命周期 / 输入不可变），全部通过。

