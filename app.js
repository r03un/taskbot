/* $aveMate standalone runtime.
 * Runs the design canvas's .dc.html screens as one full-screen web app
 * (Telegram Mini App, iPhone home screen, any browser), using Preact.
 * The screen files under screens/ are copied unchanged from the canvas.
 */
(function () {
  'use strict';
  var h = preact.h, Component = preact.Component;

  // Screens that are other screens opened at a given starting point
  var ALIASES = {
    GoalAdd: ['Goals', 'add'], GoalDetail: ['Goals', 'detail'], GoalTransactions: ['Goals', 'transactions'],
    GoalDeposit: ['Goals', 'deposit'], GoalWithdrawAlert: ['Goals', 'withdraw-alert'], GoalWithdraw: ['Goals', 'withdraw'], GoalEdit: ['Goals', 'edit'],
    ExpenseItems: ['Expenses', 'items'], ExpenseAdd: ['Expenses', 'add'], ExpenseDetail: ['Expenses', 'detail'], ExpenseTransactions: ['Expenses', 'transactions'],
    ExpenseDeposit: ['Expenses', 'deposit'], ExpenseWithdraw: ['Expenses', 'withdraw'], ExpenseEdit: ['Expenses', 'edit'],
    WalletPay: ['Wallet', 'pay'], WalletPaid: ['Wallet', 'details'], WalletTransactions: ['Wallet', 'transactions'],
    WalletReceipt: ['Wallet', 'receipt'], WalletCards: ['Wallet', 'cards'], WalletAccounts: ['Wallet', 'accounts'],
    ProfileInfo: ['Profile', 'info']
  };
  // Screens that are tabs or entry points: going there clears the back stack
  var ROOTS = { Main: 1, Home: 1, Wallet: 1, Notifications: 1, Profile: 1 };

  // ---------- template engine ----------
  function lookup(path, scope) {
    path = path.trim();
    if (path === 'true') return true;
    if (path === 'false') return false;
    if (/^-?\d+(\.\d+)?$/.test(path)) return Number(path);
    var parts = path.split('.'), v = scope;
    for (var i = 0; i < parts.length; i++) {
      if (v == null) return undefined;
      v = v[parts[i]];
    }
    return v;
  }
  var WHOLE = /^\{\{([^{}]+)\}\}$/, ANY = /\{\{([^{}]+)\}\}/g;
  function interp(str, scope) {
    var m = WHOLE.exec(str.trim());
    if (m && str.trim() === str) return lookup(m[1], scope);
    return str.replace(ANY, function (_, p) { var v = lookup(p, scope); return v == null ? '' : String(v); });
  }
  function withVar(scope, name, value, index) {
    var s = Object.create(scope);
    s[name] = value;
    s.$index = index;
    return s;
  }
  function renderNodes(nodes, scope, out) {
    for (var i = 0; i < nodes.length; i++) renderNode(nodes[i], scope, out);
    return out;
  }
  function renderNode(node, scope, out) {
    if (node.nodeType === 3) {
      var t = node.nodeValue;
      if (t.indexOf('{{') >= 0) t = interp(t, scope);
      if (t !== '' && t != null) out.push(t === true || t === false ? '' : String(t));
      return;
    }
    if (node.nodeType !== 1) return;
    var tag = node.localName;
    if (tag === 'sc-if') {
      if (lookup((node.getAttribute('value') || '').replace(/[{}]/g, ''), scope)) renderNodes(node.childNodes, scope, out);
      return;
    }
    if (tag === 'sc-for') {
      var list = lookup((node.getAttribute('list') || '').replace(/[{}]/g, ''), scope) || [];
      var as = node.getAttribute('as') || 'item';
      for (var k = 0; k < list.length; k++) renderNodes(node.childNodes, withVar(scope, as, list[k], k), out);
      return;
    }
    if (node.hasAttribute && node.hasAttribute('data-scfor')) {
      var l2 = lookup(node.getAttribute('data-scfor').replace(/[{}]/g, ''), scope) || [];
      var as2 = node.getAttribute('data-scas') || 'item';
      for (var j = 0; j < l2.length; j++) out.push(element(node, withVar(scope, as2, l2[j], j), true));
      return;
    }
    out.push(element(node, scope, false));
  }
  function element(node, scope, skipLoopAttrs) {
    var tag = node.localName, props = {}, attrs = node.attributes;
    for (var i = 0; i < attrs.length; i++) {
      var name = attrs[i].name, raw = attrs[i].value;
      if (name.indexOf('hint-') === 0) continue;
      if (skipLoopAttrs && (name === 'data-scfor' || name === 'data-scas')) continue;
      var v = raw.indexOf('{{') >= 0 ? interp(raw, scope) : raw;
      if (name.indexOf('on') === 0) {
        if (typeof v !== 'function') continue;
        // React-style onChange fires on every keystroke
        if (name === 'onchange' && (tag === 'input' || tag === 'textarea')) name = 'oninput';
        props[name] = v;
        continue;
      }
      if (name === 'ref') { if (typeof v === 'function') props.ref = v; continue; }
      if (name === 'readonly') name = 'readOnly';
      if (name === 'tabindex') name = 'tabIndex';
      props[name] = v;
    }
    var kids = renderNodes(node.childNodes, scope, []);
    return h.apply(null, [tag, props].concat(kids));
  }

  // ---------- screen loading ----------
  var cache = {};
  function loadScreen(name) {
    if (cache[name]) return cache[name];
    // Screens can sit in screens/ or next to index.html
    var get = function (url) { return fetch(url, { cache: 'no-cache' }).then(function (r) { if (!r.ok) throw new Error('Missing screen ' + name); return r.text(); }); };
    cache[name] = get('screens/' + name + '.dc.html')
      .catch(function () { return get(name + '.dc.html'); })
      .then(function (src) { return compile(name, src); });
    return cache[name];
  }
  function compile(name, src) {
    var helmet = (src.match(/<helmet>([\s\S]*?)<\/helmet>/) || [])[1] || '';
    var css = (helmet.match(/<style>([\s\S]*?)<\/style>/) || [])[1] || '';
    var body = (src.match(/<x-dc>([\s\S]*?)<\/x-dc>/) || [])[1] || '';
    body = body.replace(/<helmet>[\s\S]*?<\/helmet>/, '');
    // The HTML parser drops unknown tags inside <select>: carry the loop on the <option> instead
    body = body.replace(/<sc-for\s+list="([^"]*)"\s+as="([^"]*)"[^>]*>\s*<option/g, '<option data-scfor="$1" data-scas="$2"')
               .replace(/<\/option>\s*<\/sc-for>/g, '</option>');
    // Fill the device instead of a fixed 414 x 896 frame
    body = body.replace(/width: 414px; height: 896px;/, 'width: 100%; height: 100%;');
    var tpl = document.createElement('template');
    tpl.innerHTML = body.trim();
    var nodes = Array.prototype.slice.call(tpl.content.childNodes).filter(function (n) { return n.nodeType === 1; });
    var script = (src.match(/<script type="text\/x-dc"[^>]*>([\s\S]*?)<\/script>/) || [])[1] || '';
    var DCLogic = function (props) { Component.call(this, props); };
    DCLogic.prototype = Object.create(Component.prototype);
    DCLogic.prototype.constructor = DCLogic;
    DCLogic.prototype.render = function () {
      var vals;
      try { vals = this.renderVals(); } catch (e) { console.error(name, e); vals = {}; }
      var out = renderNodes(nodes, vals, []);
      return out.length === 1 ? out[0] : h('div', { style: 'height:100%' }, out);
    };
    // Each screen's script keeps its own scope (they reuse names like ICONS and money)
    var Cls = new Function('DCLogic', script + '\n;return Component;')(DCLogic);
    return { name: name, css: css, Cls: Cls };
  }

  // ---------- navigation ----------
  var tg = window.Telegram && window.Telegram.WebApp;
  var stack = [];
  var styleEl = document.getElementById('screen-css');
  var stage = document.getElementById('stage');

  function parseTarget(href) {
    var file = href.split('/').pop().replace(/\.dc\.html.*$/, '');
    var a = ALIASES[file];
    return a ? { screen: a[0], start: a[1] } : { screen: file, start: undefined };
  }
  function show(target, dir) {
    return loadScreen(target.screen).then(function (s) {
      styleEl.textContent = s.css;
      stage.className = 'stage ' + (dir || '');
      void stage.offsetWidth;
      stage.className = 'stage ' + (dir ? dir + ' go' : '');
      preact.render(null, stage);
      preact.render(h(s.Cls, { start: target.start, key: Math.random() }), stage);
      document.title = '$aveMate';
      updateBack();
    }).catch(function (e) {
      console.error(e);
      delete cache[target.screen];
      stage.innerHTML = '<p style="padding:120px 24px;text-align:center;font:15px -apple-system,sans-serif;color:#5E5E63">This screen could not load. Check your connection and try again.</p>';
    });
  }
  function go(href) {
    var t = parseTarget(href);
    if (ROOTS[t.screen] && !t.start) stack = [t];
    else stack.push(t);
    show(t, 'push');
  }
  function back() {
    if (stack.length < 2) return;
    stack.pop();
    show(stack[stack.length - 1], 'pop');
  }
  function updateBack() {
    if (!tg || !tg.BackButton) return;
    if (stack.length > 1) tg.BackButton.show(); else tg.BackButton.hide();
  }

  // In-screen links like <a href="Goals.dc.html"> move between screens
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a) return;
    var href = a.getAttribute('href') || '';
    if (/\.dc\.html/.test(href)) {
      e.preventDefault();
      var t = parseTarget(href), top = stack[stack.length - 1];
      // A link back to the previous screen behaves like Back
      if (stack.length > 1 && stack[stack.length - 2].screen === t.screen && stack[stack.length - 2].start === t.start && !ROOTS[t.screen]) back();
      else go(href);
    } else if (href === '#') {
      e.preventDefault();
    } else if (/^https?:/.test(href)) {
      e.preventDefault();
      if (tg && tg.openLink) tg.openLink(href); else window.open(href, '_blank');
    }
  }, true);

  // ---------- Telegram ----------
  if (tg) {
    try {
      tg.ready();
      tg.expand();
      if (tg.isVersionAtLeast && tg.isVersionAtLeast('8.0') && /ios|android/.test(tg.platform || '') && tg.requestFullscreen) tg.requestFullscreen();
      if (tg.disableVerticalSwipes) tg.disableVerticalSwipes();
      if (tg.setHeaderColor) tg.setHeaderColor('#F2F2F7');
      if (tg.setBackgroundColor) tg.setBackgroundColor('#F2F2F7');
      if (tg.setBottomBarColor) tg.setBottomBarColor('#F2F2F7');
      if (tg.BackButton) tg.BackButton.onClick(back);
      document.documentElement.classList.add('in-telegram');
    } catch (e) { console.warn(e); }
  }

  // Start: ?start=Home or Telegram's start_param opens a given screen
  var params = new URLSearchParams(location.search);
  var first = params.get('screen') || (tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param) || 'Main';
  if (!/^[A-Za-z]+$/.test(first)) first = 'Main';
  stack = [parseTarget(first + '.dc.html')];
  show(stack[0], '');
})();
