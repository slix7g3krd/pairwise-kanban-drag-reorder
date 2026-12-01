/*
 * 密码管理器自动填充六项修复（零依赖原生 JS，ES2017 兼容）。
 *
 * 与 web/autofill.py 的纯策略实现一一对应、几何规则完全同构：
 *   1. SemanticGuard / classifyField  —— 字段按语义标注
 *   2. HydrationGate / ControlledField —— 初始化按水合完成
 *   3. SaveGate / CredentialSaver      —— 保存按提交成功判定
 *   4. ScopeRegistry / PMBridge       —— 作用域按表单标识
 *   5. ScrollPlanner / ScrollFollower  —— 滚动按焦点跟随
 *   6. OverridePolicy                —— 覆盖按用户编辑优先
 *
 * 页面暴露 window.__AUTOFILL_SELFCHECK__() 供浏览器 / 自动化验证。
 */
(function () {
  'use strict';

  // --------------------------------------------------------------- 工具

  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function $all(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }

  function num(value, fallback) {
    var n = parseFloat(value);
    return isNaN(n) ? (fallback === undefined ? 0 : fallback) : n;
  }

  function nowTs() {
    var d = new Date();
    function pad(n) { return (n < 10 ? '0' : '') + n; }
    return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }

  var logEl = $('#event-log');
  function log(level, message) {
    if (!logEl) { return; }
    var li = document.createElement('li');
    li.className = level || 'info';
    var ts = document.createElement('span');
    ts.className = 'ts';
    ts.textContent = nowTs();
    li.appendChild(ts);
    li.appendChild(document.createTextNode(message));
    logEl.appendChild(li);
    while (logEl.children.length > 60) { logEl.removeChild(logEl.firstChild); }
  }

  // --------------------------------------------------------------- 演示数据

  var DEMO_CRED_A = { username: 'demo@example.com', password: 'kanban-demo-2026' };
  var DEMO_CRED_B = { username: 'demo@example.com', password: 'workbench-demo-2026' };

  // 事故 1 的原始（未标注）字段，用于在自检中复现旧启发式误路由。
  var BUGGY_PAGE_FIELDS = [
    { name: 'q', id: 'search-q', type: 'search', placeholder: '搜索文档、卡片…',
      aria_label: '搜索', role: 'searchbox', in_search_region: true, form_purpose: 'search' },
    { name: 'username', id: 'login-username', type: 'text', placeholder: '用户名/邮箱',
      aria_label: '用户名', form_purpose: 'login' },
    { name: 'password', id: 'login-password', type: 'password', placeholder: '密码',
      aria_label: '密码', form_purpose: 'login' }
  ];

  // --------------------------------------------------------------- 1. 语义标注

  var SEARCH_TOKENS = ['search', 'query', 'keyword', '搜索', '检索', '查询'];
  var USERNAME_TOKENS = ['username', 'user-name', 'user_name', 'userid', 'user_id',
    'account', 'loginname', 'login-name', 'login', 'email', 'e-mail', 'mail',
    '账号', '帐户', '账户', '用户名', '邮箱'];
  var NEW_PWD_TOKENS = ['new-password', 'newpassword', 'new_password', 'confirm',
    'repeat', 'reset', 'change', '新密码', '确认密码', '重复密码', '重置密码', '修改密码'];

  function haystack(f) {
    return [f.name, f.id, f.placeholder, f.aria_label, f.label, f.autocomplete,
      f.data_semantic].filter(Boolean).join(' ').toLowerCase();
  }

  function containsAny(text, tokens) {
    for (var i = 0; i < tokens.length; i++) {
      if (text.indexOf(tokens[i].toLowerCase()) !== -1) { return true; }
    }
    return false;
  }

  function classifyField(f) {
    var type = String(f.type || 'text').toLowerCase();
    var hay = haystack(f);
    var isSearchRegion = f.in_search_region || f.form_purpose === 'search' ||
      f.role === 'searchbox';
    var isSearch = type === 'search' || isSearchRegion ||
      containsAny(hay, SEARCH_TOKENS) || String(f.name || '').toLowerCase() === 'q';
    if (isSearch) {
      return { semantic: 'search', autocomplete: 'off', pm_targetable: false,
        reason: '搜索语义字段：关闭自动填充，不接收凭据' };
    }
    if (type === 'password') {
      var isNew = containsAny(hay, NEW_PWD_TOKENS) || f.password_purpose === 'new';
      return { semantic: isNew ? 'new_password' : 'password',
        autocomplete: isNew ? 'new-password' : 'current-password', pm_targetable: true };
    }
    if (type === 'email' || hay.indexOf('email') !== -1 || hay.indexOf('邮箱') !== -1) {
      return { semantic: 'username', autocomplete: 'username', pm_targetable: true };
    }
    if (containsAny(hay, USERNAME_TOKENS)) {
      return { semantic: 'username', autocomplete: 'username', pm_targetable: true };
    }
    return { semantic: 'other', autocomplete: f.autocomplete || 'off', pm_targetable: false };
  }

  // 旧 PM 启发式：无标注时选 DOM 中第一个可见文本输入 -> 正好是搜索框。
  function legacyFirstTextRoute(fields) {
    var victim = null;
    for (var i = 0; i < fields.length; i++) {
      var t = String(fields[i].type || 'text').toLowerCase();
      if (t !== 'password' && t !== 'hidden' && t !== 'submit' && t !== 'button') {
        victim = fields[i];
        break;
      }
    }
    return { target_id: victim ? victim.id : null, target_name: victim ? victim.name : null,
      misroute: victim ? classifyField(victim).semantic === 'search' : false };
  }

  var SemanticGuard = {
    // 审计真实 DOM：搜索框必须排除；两个登录表单的凭据令牌必须完整且带 section。
    auditDom: function () {
      var issues = [];
      var search = $('#search-q');
      if (!search) { issues.push('缺少搜索框'); }
      else {
        if (search.getAttribute('autocomplete') !== 'off') { issues.push('搜索框 autocomplete 必须为 off'); }
        if (search.dataset.semantic !== 'search') { issues.push('搜索框缺少 data-semantic="search"'); }
        var searchForm = search.closest('form');
        if (!searchForm || searchForm.dataset.purpose !== 'search') {
          issues.push('搜索框所在表单缺少 data-purpose="search"');
        }
        if (searchForm && searchForm.hasAttribute('data-form-id')) {
          issues.push('搜索表单不得占用登录表单标识 data-form-id');
        }
      }
      $all('form.login-form').forEach(function (form) {
        var fid = form.dataset.formId;
        var section = form.dataset.app;
        var u = form.querySelector('[data-semantic="username"]');
        var p = form.querySelector('[data-semantic="password"]');
        if (!u || (u.getAttribute('autocomplete') || '').indexOf('username') === -1) {
          issues.push(fid + ' 用户名缺少 autocomplete username');
        }
        if (u && (u.getAttribute('autocomplete') || '').indexOf('section-' + section) === -1) {
          issues.push(fid + ' 用户名缺少 section-' + section + ' 作用域令牌');
        }
        if (!p || (p.getAttribute('autocomplete') || '').indexOf('current-password') === -1) {
          issues.push(fid + ' 密码缺少 autocomplete current-password');
        }
        if (p && (p.getAttribute('autocomplete') || '').indexOf('section-' + section) === -1) {
          issues.push(fid + ' 密码缺少 section-' + section + ' 作用域令牌');
        }
      });
      return { ok: issues.length === 0, issues: issues };
    }
  };

  // --------------------------------------------------------------- 搜索联想下拉

  var SEARCH_SUGGESTIONS = [
    '看板拖拽排序：落点按元素命中',
    '密码管理器自动填充六项修复',
    '移动端表单键盘遮挡与焦点滚动',
    '同域名多子应用的表单作用域隔离',
    '框架水合完成后再同步受控输入',
    '用户编辑优先于一切自动填充'
  ];

  var SearchSuggest = {
    input: null, list: null, items: [], active: -1,
    init: function () {
      this.input = $('#search-q');
      this.list = $('#search-suggestions');
      if (!this.input || !this.list) { return; }
      var self = this;
      this.input.addEventListener('input', function () { self.open(self.input.value); });
      this.input.addEventListener('focus', function () { self.open(self.input.value); });
      this.input.addEventListener('keydown', function (e) { self.onKey(e); });
      document.addEventListener('mousedown', function (e) {
        if (!$('#site-search').contains(e.target)) { self.close(); }
      });
      $('#site-search').addEventListener('submit', function (e) {
        e.preventDefault();
        self.close();
        log('info', '搜索表单提交（演示）：q=' + self.input.value);
      });
    },
    open: function (query) {
      var q = String(query || '').trim().toLowerCase();
      var matched = SEARCH_SUGGESTIONS.filter(function (s) {
        return !q || s.toLowerCase().indexOf(q) !== -1;
      });
      this.items = (matched.length ? matched : SEARCH_SUGGESTIONS).slice(0, 5);
      this.active = -1;
      this.list.innerHTML = '';
      var self = this;
      this.items.forEach(function (text, i) {
        var li = document.createElement('li');
        li.setAttribute('role', 'option');
        li.id = 'search-opt-' + i;
        li.textContent = text;
        li.addEventListener('mousedown', function (ev) {
          ev.preventDefault(); // 保持输入框焦点，避免 blur 抢先关闭
          self.input.value = text;
          self.close();
          log('info', '联想选中：' + text + '（仅写入搜索框，登录字段不受影响）');
        });
        self.list.appendChild(li);
      });
      this.list.hidden = false;
      this.input.setAttribute('aria-expanded', 'true');
      this.input.setAttribute('aria-activedescendant', '');
    },
    close: function () {
      this.list.hidden = true;
      this.input.setAttribute('aria-expanded', 'false');
      this.active = -1;
    },
    onKey: function (e) {
      if (e.key === 'Escape') { this.close(); return; }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        var dir = e.key === 'ArrowDown' ? 1 : -1;
        this.active = Math.max(-1, Math.min(this.items.length - 1, this.active + dir));
        $all('li[role="option"]', this.list).forEach(function (li, i) {
          li.setAttribute('aria-selected', i === this.active ? 'true' : 'false');
          if (i === this.active) { li.classList.add('active'); } else { li.classList.remove('active'); }
        }, this);
        if (this.active >= 0) { this.input.setAttribute('aria-activedescendant', 'search-opt-' + this.active); }
      } else if (e.key === 'Enter') {
        e.preventDefault();
        if (this.active >= 0 && this.items[this.active]) { this.input.value = this.items[this.active]; }
        this.close();
        log('info', '搜索提交（演示）：q=' + this.input.value);
      }
    },
    isOpen: function () { return !this.list.hidden; }
  };

  // --------------------------------------------------------------- 2. 水合门 + 受控字段

  function ControlledField(input) {
    this.input = input;
    this.stateValue = input ? input.value : '';
    this.userTouched = false;
    var self = this;
    if (input) {
      // 仅“用户意图事件”置位 userTouched；程序化派发的 input isTrusted=false。
      input.addEventListener('keydown', function () { self.userTouched = true; });
      input.addEventListener('paste', function () { self.userTouched = true; });
      input.addEventListener('cut', function () { self.userTouched = true; });
      input.addEventListener('beforeinput', function () { self.userTouched = true; });
      input.addEventListener('input', function (e) {
        self.stateValue = input.value; // 框架受控绑定：以 DOM 值同步 state
        if (e && e.isTrusted) { self.userTouched = true; }
      });
    }
  }

  // 通过原生 value setter 赋值并派发事件，确保 React/Vue 等受控框架能感知。
  ControlledField.prototype.externalFill = function (value, source) {
    var input = this.input;
    if (input) {
      var proto = Object.getPrototypeOf(input);
      var desc = proto ? Object.getOwnPropertyDescriptor(proto, 'value') : null;
      if (desc && desc.set) { desc.set.call(input, value); } else { input.value = value; }
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }
    this.stateValue = value;
    // 注意：程序化填充不修改 userTouched —— 用户编辑优先策略据此生效。
  };

  ControlledField.prototype.userEdit = function (value) {
    this.userTouched = true;
    this.stateValue = value;
    if (this.input) {
      this.input.value = value;
      this.input.dispatchEvent(new Event('input', { bubbles: true }));
    }
  };

  ControlledField.prototype.reset = function () {
    this.userTouched = false;
    this.stateValue = '';
    if (this.input) { this.input.value = ''; }
  };

  function HydrationGate() {
    this.hydrated = false;
    this.pending = [];
  }
  HydrationGate.prototype.queue = function (rec) {
    if (this.hydrated) { return false; }
    this.pending.push(rec);
    return true;
  };
  HydrationGate.prototype.hydrate = function (flush) {
    this.hydrated = true;
    var queued = this.pending.splice(0, this.pending.length);
    queued.forEach(function (rec) { flush(rec); });
    return queued;
  };

  // 时间线实验室：在（可脱离 DOM 的）受控字段上复现事故 2 的旧时序 vs 修复时序。
  function runHydrationTimeline() {
    function makePair() {
      return {
        username: new ControlledField(document.createElement('input')),
        password: new ControlledField(document.createElement('input'))
      };
    }
    var fixed = makePair();
    var gate = new HydrationGate();
    var phases = [];

    // t=0 早到填充（水合前）-> 只入队，不直接灌受控状态
    gate.queue({ field: 'username', value: DEMO_CRED_A.username });
    gate.queue({ field: 'password', value: DEMO_CRED_A.password });
    phases.push('t0 自动填充早于初始化：2 条进入 pending 队列');

    // t=1 框架初始化重置受控输入（旧逻辑此处会把早填值清掉并残留占位）
    fixed.username.reset();
    fixed.password.reset();
    phases.push('t1 框架重置受控输入：state/DOM 归空');

    // t=2 水合完成 -> 经受控 setter + 事件 flush
    var flushed = gate.hydrate(function (rec) {
      fixed[rec.field].externalFill(rec.value, 'hydration-flush');
    });
    phases.push('t2 水合完成：flush ' + flushed.length + ' 条挂起填充（原生 setter+input 事件）');

    var fixedOk = fixed.username.stateValue === DEMO_CRED_A.username &&
      fixed.username.input.value === DEMO_CRED_A.username &&
      fixed.password.stateValue === DEMO_CRED_A.password &&
      fixed.password.input.value === DEMO_CRED_A.password &&
      gate.pending.length === 0;

    // 对照：无门控的旧时序——早填直接写 DOM，重置后丢失。
    var legacy = makePair();
    legacy.username.externalFill(DEMO_CRED_A.username, 'early-pm');
    legacy.password.externalFill(DEMO_CRED_A.password, 'early-pm');
    legacy.username.reset();
    legacy.password.reset();
    var legacyLost = legacy.username.stateValue === '' && legacy.password.stateValue === '';

    return {
      phases: phases,
      fixed_reconciled: fixedOk,
      legacy_values_lost_after_reset: legacyLost,
      final: {
        username: fixed.username.stateValue,
        password: fixed.password.stateValue
      }
    };
  }

  // --------------------------------------------------------------- 6. 用户编辑优先

  var OverridePolicy = {
    // fields: [{id, value, user_touched}]；incoming: [{id, value}]
    apply: function (fields, incoming) {
      var state = {};
      fields.forEach(function (f) { state[f.id] = Object.assign({}, f); });
      var decisions = [];
      var protectedCount = 0, appliedCount = 0;
      incoming.forEach(function (fill) {
        var fid = fill.id || fill.field;
        var cur = state[fid];
        if (!cur) { decisions.push({ id: fid, decision: 'unknown_field' }); return; }
        var touched = !!(cur.user_touched || cur.userEdited || cur.dirty);
        if (touched && cur.value) {
          decisions.push({ id: fid, decision: 'preserve_user_edit',
            kept_value: cur.value, rejected_incoming: fill.value });
          protectedCount++;
        } else if (fill.value) {
          cur.value = fill.value;
          cur.autofill_source = fill.source || 'autofill';
          decisions.push({ id: fid, decision: 'apply_autofill', value: fill.value });
          appliedCount++;
        } else {
          decisions.push({ id: fid, decision: 'keep_default', value: cur.value });
        }
      });
      return {
        resolved: Object.keys(state).map(function (k) {
          return { id: k, value: state[k].value, user_touched: !!state[k].user_touched };
        }),
        decisions: decisions,
        user_edits_protected: protectedCount,
        autofill_applied: appliedCount,
        policy: 'user-edit > autofill > default'
      };
    }
  };

  // --------------------------------------------------------------- 4. 表单作用域

  var ScopeRegistry = {
    forms: [],
    register: function (formEl) {
      this.forms.push({
        form_id: formEl.dataset.formId,
        app: formEl.dataset.app,
        origin: window.location.origin || 'https://portal.example.com',
        path: formEl.getAttribute('action') || ''
      });
    },
    resolve: function (route) {
      route = route || {};
      if (route.form_id) {
        var target = this.forms.filter(function (f) { return f.form_id === route.form_id; })[0] || null;
        if (!target) { return { routed: false, decision: 'reject_unknown_form', target_form_id: null, leaked: false }; }
        if (route.credential_scope_app && route.credential_scope_app !== target.app) {
          return { routed: false, decision: 'reject_scope_mismatch',
            target_form_id: target.form_id, leaked: false,
            reason: '凭据作用域 ' + route.credential_scope_app + ' 与表单作用域 ' + target.app + ' 不一致' };
        }
        return { routed: true, decision: 'route', target_form_id: target.form_id,
          app: target.app, leaked: false, reason: 'form_id 精确匹配' };
      }
      var candidates = this.forms;
      if (route.origin) { candidates = candidates.filter(function (f) { return f.origin === route.origin; }); }
      if (route.app) { candidates = candidates.filter(function (f) { return f.app === route.app; }); }
      if (candidates.length === 1) {
        return { routed: true, decision: 'route', target_form_id: candidates[0].form_id,
          app: candidates[0].app, leaked: false };
      }
      return { routed: false, decision: candidates.length ? 'reject_ambiguous_scope' : 'reject_no_scope_match',
        target_form_id: null, leaked: false };
    }
  };

  var coordinators = {};

  var PMBridge = {
    fill: function (formId, cred, meta) {
      meta = meta || {};
      var route = ScopeRegistry.resolve({
        form_id: formId,
        credential_scope_app: meta.credentialScopeApp
      });
      if (!route.routed) {
        log('warn', '作用域守卫拒绝填充 ' + formId + '：' + route.decision +
          (route.reason ? '（' + route.reason + '）' : '') + '；零串填');
        return { ok: false, route: route };
      }
      var coord = coordinators[formId];
      if (!coord) { log('err', '未找到表单控制器：' + formId); return { ok: false }; }

      var fieldStates = [
        { id: coord.username.input.id, value: coord.username.stateValue, user_touched: coord.username.userTouched },
        { id: coord.password.input.id, value: coord.password.stateValue, user_touched: coord.password.userTouched }
      ];
      var policy = OverridePolicy.apply(fieldStates, [
        { id: coord.username.input.id, value: cred.username, source: 'password-manager' },
        { id: coord.password.input.id, value: cred.password, source: 'password-manager' }
      ]);
      policy.decisions.forEach(function (d) {
        if (d.decision === 'apply_autofill') {
          var cf = d.id === coord.username.input.id ? coord.username : coord.password;
          cf.externalFill(d.value, 'password-manager');
        }
      });
      var preserved = policy.decisions.filter(function (d) { return d.decision === 'preserve_user_edit'; });
      log('ok', 'PM 填充 ' + formId + '（' + cred.username + '）：应用 ' +
        policy.autofill_applied + ' 个字段' +
        (preserved.length ? '，保护用户已编辑字段 ' + preserved.length + ' 个' : ''));
      return { ok: true, route: route, policy: policy };
    }
  };

  // --------------------------------------------------------------- 3. 提交成功判定 + 保存

  var SaveGate = {
    evaluate: function (submission, auth) {
      var status = auth && auth.status;
      var httpOk = status === undefined || status === null || (status >= 200 && status < 300);
      var success = !!(auth && auth.ok) && httpOk;
      return {
        decision: success ? 'save' : 'discard',
        saved: success,
        reason: success ? 'auth_success' : 'auth_failed(status=' + status + ')',
        credential: { form_id: submission.form_id, username: submission.username,
          password: submission.password }
      };
    }
  };

  var Vault = {
    items: [],
    save: function (cred) {
      this.items.push(cred);
      this.render();
      // 优先走 Credential Management 的应用侧保存；不支持 / 非安全上下文时静默降级到本地记录。
      try {
        if (navigator.credentials && navigator.credentials.store && window.PasswordCredential) {
          var pc = new window.PasswordCredential({
            id: cred.username, password: cred.password, name: cred.form_id
          });
          Promise.resolve(navigator.credentials.store(pc)).catch(function () { /* 降级 */ });
        }
      } catch (e) { /* 环境不支持时忽略 */ }
    },
    render: function () {
      var ul = $('#vault-list');
      if (!ul) { return; }
      ul.innerHTML = '';
      if (!this.items.length) {
        var li = document.createElement('li');
        li.className = 'empty';
        li.textContent = '尚无凭据保存';
        ul.appendChild(li);
        return;
      }
      this.items.forEach(function (c) {
        var li = document.createElement('li');
        var form = document.createElement('span');
        form.className = 'vault-form';
        form.textContent = c.form_id + ' ';
        li.appendChild(form);
        li.appendChild(document.createTextNode(c.username + ' / ••••••（提交成功后保存）'));
        ul.appendChild(li);
      });
    }
  };

  var MockAuth = {
    accounts: {
      'app-a-login': { 'demo@example.com': 'kanban-demo-2026' },
      'app-b-login': { 'demo@example.com': 'workbench-demo-2026' }
    },
    check: function (formId, username, password) {
      var acc = this.accounts[formId] || {};
      var ok = Object.prototype.hasOwnProperty.call(acc, username) && acc[username] === password;
      return Promise.resolve({ ok: ok, status: ok ? 200 : 401, mock: true });
    }
  };

  var AuthClient = {
    login: function (formId, username, password) {
      var modeSel = $('#mock-auth-mode');
      var mode = modeSel ? modeSel.value : 'auto';
      if (mode === 'force-success') { return Promise.resolve({ ok: true, status: 200, mock: true }); }
      if (mode === 'force-fail') { return Promise.resolve({ ok: false, status: 401, mock: true }); }
      return fetch('api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ form_id: formId, username: username, password: password })
      }).then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          return { ok: res.ok && !!data.ok, status: res.status, mock: false };
        });
      }).catch(function () {
        // 直接以 file:// 打开或无服务器时，使用内置演示鉴权。
        return MockAuth.check(formId, username, password);
      });
    }
  };

  // --------------------------------------------------------------- 5. 焦点跟随滚动

  function numOr(value, fallback) { return num(value, fallback); }

  // 纯几何规划：与 web/autofill.py 的 plan_focus_scroll 同规则。
  function planFocusScroll(plan) {
    plan = plan || {};
    var scroll = plan.scroll || {};
    var top = num(scroll.top, 0);
    var clientH = num(scroll.client_height, num(scroll.clientHeight, 0));
    var scrollH = num(scroll.scroll_height, num(scroll.scrollHeight, clientH));
    var keyboard = num(plan.keyboard_inset, num(plan.keyboardInset, 0));
    var margin = num(plan.margin, 12);
    var availH = Math.max(0, clientH - keyboard);

    var rects = [];
    if (plan.focus_rect || plan.focusRect) {
      var f = plan.focus_rect || plan.focusRect;
      rects.push([num(f.top), num(f.bottom, num(f.top) + num(f.height, 0))]);
    }
    if (plan.button_rect || plan.buttonRect) {
      var b = plan.button_rect || plan.buttonRect;
      rects.push([num(b.top), num(b.bottom, num(b.top) + num(b.height, 0))]);
    }
    if (!rects.length) {
      return { target_scroll_top: top, delta: 0, moved: false, reason: 'no_rects',
        available_height: availH };
    }
    var unionTop = Math.min.apply(null, rects.map(function (r) { return r[0]; }));
    var unionBottom = Math.max.apply(null, rects.map(function (r) { return r[1]; }));
    var maxScroll = Math.max(0, scrollH - clientH);

    var target = top;
    var reason = 'already-visible';
    if (unionBottom + margin > target + availH) {
      target = unionBottom + margin - availH;
      reason = 'scroll-down-to-reveal-bottom';
    }
    if (unionTop - margin < target) {
      target = unionTop - margin;
      if (reason === 'already-visible') { reason = 'scroll-up-to-reveal-top'; }
      else { reason += '+up'; }
    }
    target = Math.max(0, Math.min(target, maxScroll));
    var delta = target - top;

    function visible(rt, rb) {
      return rt >= target - margin && rb <= target + availH + margin;
    }
    return {
      target_scroll_top: Math.round(target * 1000) / 1000,
      delta: Math.round(delta * 1000) / 1000,
      moved: Math.abs(delta) > 0.5,
      reason: reason,
      available_height: Math.round(availH * 1000) / 1000,
      keyboard_inset: keyboard,
      union_rect: { top: unionTop, bottom: unionBottom },
      focus_visible: rects.length > 0 ? visible(rects[0][0], rects[0][1]) : null,
      submit_visible: rects.length > 1 ? visible(rects[rects.length - 1][0], rects[rects.length - 1][1]) : null,
      scroll_bounds: [0, Math.round(maxScroll * 1000) / 1000]
    };
  }

  function keyboardInsetFromViewport() {
    if (window.__KEYBOARD_INSET__ != null) { return num(window.__KEYBOARD_INSET__, 0); }
    if (window.visualViewport) {
      var vv = window.visualViewport;
      return Math.max(0, Math.round(window.innerHeight - (vv.offsetTop + vv.height)));
    }
    return 0;
  }

  function findScroller(el) {
    var node = el.parentElement;
    while (node && node !== document.body && node !== document.documentElement) {
      var style = window.getComputedStyle(node);
      if (/(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 1) {
        return node;
      }
      node = node.parentElement;
    }
    return document.scrollingElement || document.documentElement;
  }

  function contentRect(el, scroller) {
    var r = el.getBoundingClientRect();
    var sr = scroller.getBoundingClientRect ? scroller.getBoundingClientRect() : { top: 0 };
    var scrollTop = scroller === document.scrollingElement || scroller === document.documentElement
      ? window.pageYOffset
      : scroller.scrollTop;
    // 相对滚动容器内容原点的坐标。
    return { top: r.top - sr.top + scrollTop,
             bottom: r.bottom - sr.top + scrollTop,
             height: r.height };
  }

  var ScrollFollower = {
    follow: function (el, opts) {
      opts = opts || {};
      if (!el) { return null; }
      var form = el.closest ? el.closest('form.login-form') : null;
      var btn = form ? form.querySelector('.submit-btn') : null;
      var scroller = findScroller(el);
      var isWindow = scroller === document.scrollingElement || scroller === document.documentElement;
      var scroll = isWindow
        ? { top: window.pageYOffset, client_height: window.innerHeight,
            scroll_height: document.documentElement.scrollHeight }
        : { top: scroller.scrollTop, client_height: scroller.clientHeight,
            scroll_height: scroller.scrollHeight };
      var inset = keyboardInsetFromViewport();
      var plan = planFocusScroll({
        scroll: scroll,
        keyboard_inset: inset,
        margin: 12,
        focus_rect: contentRect(el, scroller),
        button_rect: btn ? contentRect(btn, scroller) : null
      });
      if (plan.moved) {
        if (isWindow) {
          window.scrollTo({ top: plan.target_scroll_top, behavior: opts.smooth ? 'smooth' : 'auto' });
        } else {
          scroller.scrollTop = plan.target_scroll_top;
        }
      }
      log('info', '焦点跟随滚动：' + el.id + ' -> target=' + plan.target_scroll_top +
        '（inset=' + inset + ', 按钮可见=' + plan.submit_visible + '）');
      return plan;
    },
    init: function () {
      document.addEventListener('focusin', function (e) {
        if (e.target && e.target.matches && e.target.matches('.login-form input')) {
          ScrollFollower.follow(e.target);
        }
      });
      if (window.visualViewport) {
        var reflow = function () {
          var ae = document.activeElement;
          if (ae && ae.matches && ae.matches('.login-form input')) { ScrollFollower.follow(ae); }
        };
        window.visualViewport.addEventListener('resize', reflow);
        window.visualViewport.addEventListener('scroll', reflow);
      }
    }
  };

  // --------------------------------------------------------------- 表单接线

  function setMessage(coord, kind, text) {
    coord.msg.className = 'form-msg' + (kind ? ' ' + kind : '');
    coord.msg.textContent = text || '';
  }

  function handleSubmit(coord) {
    var u = coord.username.input.value.trim();
    var p = coord.password.input.value;
    if (!u || !p) {
      setMessage(coord, 'err', '请输入用户名和密码。');
      return;
    }
    var btn = coord.form.querySelector('.submit-btn');
    btn.disabled = true;
    setMessage(coord, '', '正在校验…');
    AuthClient.login(coord.form.dataset.formId, u, p).then(function (auth) {
      btn.disabled = false;
      var gate = SaveGate.evaluate(
        { form_id: coord.form.dataset.formId, username: u, password: p }, auth);
      if (gate.saved) {
        Vault.save(gate.credential);
        setMessage(coord, 'ok', '登录成功：凭据仅在提交成功后保存（' +
          (auth.mock ? '内置模拟鉴权' : '服务器鉴权') + '）。');
        log('ok', coord.form.dataset.formId + ' 鉴权成功 status=' + auth.status + '；凭据已保存');
      } else {
        setMessage(coord, 'err', '登录失败（status=' + (auth.status || '?') +
          '）：本次凭据已丢弃，不会保存为密码。');
        log('err', coord.form.dataset.formId + ' 鉴权失败 status=' + auth.status +
          '；凭据丢弃（保存按提交成功判定）');
      }
    }).catch(function (err) {
      btn.disabled = false;
      setMessage(coord, 'err', '提交异常：' + (err && err.message ? err.message : err));
      log('err', coord.form.dataset.formId + ' 提交异常：' + err);
    });
  }

  function wireLoginForm(formEl) {
    var formId = formEl.dataset.formId;
    var userInput = formEl.querySelector('[data-semantic="username"]');
    var passInput = formEl.querySelector('[data-semantic="password"]');
    var msg = formId === 'app-a-login' ? $('#app-a-msg') : $('#app-b-msg');
    var coord = {
      form: formEl,
      app: formEl.dataset.app,
      msg: msg,
      username: new ControlledField(userInput),
      password: new ControlledField(passInput)
    };
    coordinators[formId] = coord;
    ScopeRegistry.register(formEl);
    formEl.addEventListener('submit', function (e) {
      e.preventDefault();
      handleSubmit(coord);
    });
  }

  // --------------------------------------------------------------- 控制台按钮

  function resetCoord(formId) {
    var c = coordinators[formId];
    if (c) { c.username.reset(); c.password.reset(); setMessage(c, '', ''); }
  }

  function wireConsole() {
    $('#btn-fill-a').addEventListener('click', function () {
      resetCoord('app-a-login');
      PMBridge.fill('app-a-login', DEMO_CRED_A);
    });
    $('#btn-fill-b').addEventListener('click', function () {
      resetCoord('app-b-login');
      PMBridge.fill('app-b-login', DEMO_CRED_B);
    });
    $('#btn-cross').addEventListener('click', function () {
      // 事故 4 复现：把 A 应用的凭据声明投递给 B 表单（跨子应用串填）。
      PMBridge.fill('app-b-login', DEMO_CRED_A, { credentialScopeApp: 'app-a' });
    });
    $('#btn-timeline').addEventListener('click', function () {
      var r = runHydrationTimeline();
      r.phases.forEach(function (p) { log('info', '[水合时序] ' + p); });
      log(r.fixed_reconciled ? 'ok' : 'err',
        '[水合时序] 修复路径对账一致=' + r.fixed_reconciled +
        '；无门控旧时序重置后丢值=' + r.legacy_values_lost_after_reset);
    });
    $('#btn-story3-bad').addEventListener('click', function () {
      resetCoord('app-a-login');
      PMBridge.fill('app-a-login', DEMO_CRED_A);
      // 用户手动修改填充后的密码（改成错误值），覆盖优先，随后提交。
      coordinators['app-a-login'].password.userEdit('manually-edited-wrong-pass');
      log('warn', '事故3：用户把填充密码改成错误值并提交，等待鉴权结果…');
      coordinators['app-a-login'].form.requestSubmit();
    });
    $('#btn-story3-good').addEventListener('click', function () {
      resetCoord('app-a-login');
      PMBridge.fill('app-a-login', DEMO_CRED_A);
      // 用户把密码改回正确值（编辑优先仍生效，但值正确），提交应成功并保存。
      coordinators['app-a-login'].password.userEdit(DEMO_CRED_A.password);
      log('ok', '事故3：用户将密码修正为正确值并提交…');
      coordinators['app-a-login'].form.requestSubmit();
    });
    $('#btn-keyboard').addEventListener('click', function () {
      var on = window.__KEYBOARD_INSET__ != null && window.__KEYBOARD_INSET__ > 0;
      if (on) {
        window.__KEYBOARD_INSET__ = 0;
        document.body.classList.remove('keyboard-open');
        document.body.style.setProperty('--demo-keyboard-inset', '0px');
        log('info', '模拟键盘收起');
      } else {
        window.__KEYBOARD_INSET__ = 320;
        document.body.classList.add('keyboard-open');
        document.body.style.setProperty('--demo-keyboard-inset', '320px');
        var pwd = $('#app-a-password');
        pwd.focus();
        ScrollFollower.follow(pwd);
        log('info', '模拟移动端键盘弹起 inset=320px，焦点跟随滚动已执行');
      }
    });
    $('#btn-selfcheck').addEventListener('click', function () {
      var report = runSelfCheck();
      renderSelfCheck(report);
      log(report.ok ? 'ok' : 'err', '六项自检完成：' +
        report.checks.filter(function (c) { return c.passed; }).length + '/' +
        report.checks.length + ' 通过');
    });
  }

  // --------------------------------------------------------------- 浏览器内六项自检

  function rectsIntersect(a, b) {
    return !(a.right < b.left || a.left > b.right || a.bottom < b.top || a.top > b.bottom);
  }

  function runSelfCheck() {
    var checks = [];
    function add(name, passed, detail) { checks.push({ name: name, passed: !!passed, detail: detail || '' }); }

    // 1. 语义标注
    var audit = SemanticGuard.auditDom();
    var legacy = legacyFirstTextRoute(BUGGY_PAGE_FIELDS);
    var annotated = BUGGY_PAGE_FIELDS.map(classifyField);
    var fixedTarget = null;
    annotated.forEach(function (f, i) {
      if (f.semantic === 'username') { fixedTarget = BUGGY_PAGE_FIELDS[i].id; }
    });
    var overlap = null;
    try {
      SearchSuggest.open('');
      var dd = SearchSuggest.list.getBoundingClientRect();
      overlap = $all('.submit-btn').some(function (btn) {
        return rectsIntersect(dd, btn.getBoundingClientRect());
      });
      SearchSuggest.close();
    } catch (e) { overlap = 'error:' + e.message; }
    add('1 字段按语义标注',
      audit.ok && legacy.misroute === true && legacy.target_id === 'search-q' &&
      fixedTarget === 'login-username' && overlap === false,
      'DOM 审计=' + (audit.ok ? '通过' : audit.issues.join('；')) +
      '；旧启发式误填=' + legacy.target_id + '；修复目标=' + fixedTarget +
      '；下拉与登录按钮重叠=' + overlap);

    // 2. 水合完成
    var ht = runHydrationTimeline();
    add('2 初始化按水合完成',
      ht.fixed_reconciled === true && ht.legacy_values_lost_after_reset === true,
      '水合后 state/DOM 对账一致=' + ht.fixed_reconciled +
      '；无门控旧时序重置丢值=' + ht.legacy_values_lost_after_reset);

    // 3. 保存按提交成功判定
    var gBad = SaveGate.evaluate(
      { form_id: 'app-a-login', username: DEMO_CRED_A.username, password: 'wrong' },
      { ok: false, status: 401 });
    var gOk = SaveGate.evaluate(
      { form_id: 'app-a-login', username: DEMO_CRED_A.username, password: DEMO_CRED_A.password },
      { ok: true, status: 200 });
    var g500 = SaveGate.evaluate(
      { form_id: 'app-a-login', username: 'x', password: 'y' }, { ok: false, status: 500 });
    add('3 保存按提交成功判定',
      gBad.decision === 'discard' && gBad.saved === false &&
      gOk.decision === 'save' && gOk.saved === true &&
      g500.decision === 'discard',
      '401->' + gBad.decision + '；200->' + gOk.decision + '；500->' + g500.decision);

    // 4. 作用域按表单标识
    ScopeRegistry.forms = [];
    $all('form.login-form').forEach(ScopeRegistry.register, ScopeRegistry);
    var rA = ScopeRegistry.resolve({ form_id: 'app-a-login' });
    var rB = ScopeRegistry.resolve({ form_id: 'app-b-login' });
    var rCross = ScopeRegistry.resolve({ form_id: 'app-b-login', credential_scope_app: 'app-a' });
    var rApp = ScopeRegistry.resolve({ origin: window.location.origin || 'https://portal.example.com', app: 'app-a' });
    add('4 作用域按表单标识',
      rA.target_form_id === 'app-a-login' && rB.target_form_id === 'app-b-login' &&
      rCross.routed === false && rCross.decision === 'reject_scope_mismatch' &&
      rApp.target_form_id === 'app-a-login',
      'A->' + rA.target_form_id + '；B->' + rB.target_form_id +
      '；跨应用->' + rCross.decision + '；按 app 解析->' + rApp.target_form_id);

    // 5. 滚动按焦点跟随（确定性几何，与 Python 测试同参数）
    var sp = planFocusScroll({
      scroll: { top: 0, client_height: 844, scroll_height: 1240 },
      keyboard_inset: 320, margin: 12,
      focus_rect: { top: 500, height: 44, bottom: 544 },
      button_rect: { top: 640, height: 48, bottom: 688 }
    });
    add('5 滚动按焦点跟随',
      sp.target_scroll_top === 176 && sp.submit_visible === true && sp.focus_visible === true,
      'target=' + sp.target_scroll_top + '（期望 176）；焦点可见=' + sp.focus_visible +
      '；提交按钮可见=' + sp.submit_visible + '；可用高度=' + sp.available_height);

    // 6. 用户编辑优先
    var op = OverridePolicy.apply([
      { id: 'app-a-password', value: 'edited-wrong', user_touched: true },
      { id: 'app-a-username', value: DEMO_CRED_A.username, user_touched: false }
    ], [
      { id: 'app-a-password', value: DEMO_CRED_A.password, source: 'late-replay' },
      { id: 'app-a-username', value: DEMO_CRED_A.username, source: 'pm' }
    ]);
    var pwdResolved = op.resolved.filter(function (r) { return r.id === 'app-a-password'; })[0];
    add('6 覆盖按用户编辑优先',
      pwdResolved.value === 'edited-wrong' && op.user_edits_protected === 1,
      '用户改过的密码在迟到填充后仍为「' + pwdResolved.value + '」；保护字段数=' +
      op.user_edits_protected);

    return { ok: checks.every(function (c) { return c.passed; }), checks: checks };
  }

  function renderSelfCheck(report) {
    var pre = $('#selfcheck-output');
    pre.hidden = false;
    var html = report.checks.map(function (c, i) {
      var cls = c.passed ? 'pass' : 'fail';
      var mark = c.passed ? 'PASS' : 'FAIL';
      var detail = String(c.detail || '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
      return '<span class="' + cls + '">[' + mark + '] ' + (i + 1) + '. ' +
        c.name + '</span>\n      ' + detail;
    }).join('\n');
    pre.innerHTML = '<span class="' + (report.ok ? 'pass' : 'fail') + '">' +
      (report.ok ? 'ALL 6 CHECKS PASSED' : 'SOME CHECKS FAILED') + '</span>\n' + html;
  }

  // --------------------------------------------------------------- 启动

  function init() {
    SearchSuggest.init();
    $all('form.login-form').forEach(wireLoginForm);
    ScrollFollower.init();
    wireConsole();
    var audit = SemanticGuard.auditDom();
    log(audit.ok ? 'ok' : 'err', '语义标注审计：' + (audit.ok ? '全部字段标注正确' : audit.issues.join('；')));
    log('info', '六项修复模块已加载：语义标注 / 水合门控 / 成功判定保存 / 表单作用域 / 焦点滚动 / 用户编辑优先');
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  // 对外暴露（自动化 / 控制台验证用）
  window.AutofillFix = {
    classifyField: classifyField,
    annotateFields: function (fields) { return fields.map(classifyField); },
    legacyFirstTextRoute: legacyFirstTextRoute,
    planFocusScroll: planFocusScroll,
    SaveGate: SaveGate,
    ScopeRegistry: ScopeRegistry,
    OverridePolicy: OverridePolicy,
    PMBridge: PMBridge,
    runHydrationTimeline: runHydrationTimeline,
    runSelfCheck: runSelfCheck,
    SemanticGuard: SemanticGuard
  };
  window.__AUTOFILL_SELFCHECK__ = runSelfCheck;
})();
