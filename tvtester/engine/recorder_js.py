"""JavaScript-ul recorderului: descrierea unui element și ascultătorul de clickuri.

Nu citește niciodată valori de câmpuri și nu transmite coordonate.
"""

# Funcție `describe(el)`: folosită în ascultător și, pentru elementele <iframe>, din Python.
JS_DESCRIBE = r"""
function describe(el) {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  const SECRET = /[^\s@]+@[^\s@]+\.[^\s@]+|[A-Za-z0-9_\-+=]{24,}|\d{8,}/;
  const clean = s => { s = norm(s); return s && s.length <= 80 && !SECRET.test(s) ? s : ''; };
  const UNSTABLE = /\d{4,}|[a-f0-9]{8,}|^(:r|ember|react-|ui-id|radix)/i;
  const stable = s => !!s && s.length <= 64 && !UNSTABLE.test(s) && !SECRET.test(s);
  const BUTTONS = ['button', 'submit', 'reset', 'image'];
  const isField = e => e.matches('textarea, select, [contenteditable]:not([contenteditable=false])')
    || (e.tagName === 'INPUT' && !BUTTONS.includes(e.type));

  const roots = [document];
  const all = [];
  for (let i = 0; i < roots.length; i++) {
    for (const e of roots[i].querySelectorAll('*')) {
      all.push(e);
      if (e.shadowRoot) roots.push(e.shadowRoot);
    }
  }
  const visible = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';

  const roleOf = e => {
    const explicit = norm(e.getAttribute('role')).split(' ')[0];
    if (explicit) return explicit;
    const tag = e.tagName;
    if (tag === 'BUTTON') return 'button';
    if (tag === 'A') return e.hasAttribute('href') ? 'link' : '';
    if (tag === 'SELECT') return e.multiple || e.size > 1 ? 'listbox' : 'combobox';
    if (tag === 'TEXTAREA') return 'textbox';
    if (/^H[1-6]$/.test(tag)) return 'heading';
    if (tag === 'IMG') return e.getAttribute('alt') ? 'img' : '';
    if (tag === 'INPUT') {
      if (BUTTONS.includes(e.type)) return 'button';
      return {checkbox: 'checkbox', radio: 'radio', range: 'slider', number: 'spinbutton',
              search: 'searchbox', text: 'textbox', email: 'textbox', tel: 'textbox',
              url: 'textbox'}[e.type] || '';
    }
    return '';
  };
  const textOf = node => {            // textul vizibil, fără conținutul câmpurilor
    let out = '';
    for (const child of node.childNodes) {
      if (child.nodeType === 3) out += child.textContent;
      else if (child.nodeType === 1 && !isField(child) && !/^(SCRIPT|STYLE)$/.test(child.tagName)) {
        if (child.getAttribute('aria-hidden') === 'true') continue;
        out += child.tagName === 'IMG' ? ' ' + (child.getAttribute('alt') || '') + ' '
                                       : ' ' + textOf(child) + ' ';
      }
    }
    return out;
  };
  const labelOf = e => norm(e.labels && e.labels[0] ? textOf(e.labels[0]) : '');
  const nameOf = e => {
    const by = norm(e.getAttribute('aria-labelledby'));
    if (by) {
      const scope = e.getRootNode();
      const text = norm(by.split(' ').map(id => {
        const ref = scope.getElementById && scope.getElementById(id);
        return ref ? textOf(ref) : '';
      }).join(' '));
      if (text) return text;
    }
    const aria = norm(e.getAttribute('aria-label'));
    if (aria) return aria;
    if (labelOf(e)) return labelOf(e);
    if (e.tagName === 'IMG' || e.type === 'image') return norm(e.getAttribute('alt'));
    if (e.tagName === 'INPUT' && BUTTONS.includes(e.type)) return norm(e.value);
    if (['button', 'link', 'tab', 'menuitem', 'option', 'heading', 'checkbox', 'radio', 'switch']
        .includes(roleOf(e))) {
      const text = norm(textOf(e));
      if (text) return text;
    }
    return norm(e.getAttribute('title') || e.getAttribute('placeholder'));
  };

  const locators = [];
  const add = (kind, data, count) => locators.push({kind, ...data, count, unique: count === 1});
  const countCss = sel => roots.reduce((n, r) => n + r.querySelectorAll(sel).length, 0);
  const tag = el.tagName.toLowerCase();
  const field = isField(el);

  const role = roleOf(el);
  const name = clean(nameOf(el));
  if (role && name) {
    add('role', {role, name},
        all.filter(e => roleOf(e) === role && visible(e) && clean(nameOf(e)) === name).length);
  }
  const label = clean(labelOf(el) || el.getAttribute('aria-label'));
  if (label) {
    add('label', {value: label}, all.filter(
      e => clean(labelOf(e) || e.getAttribute('aria-label')) === label).length);
  }
  const text = field ? '' : clean(textOf(el));
  if (text) {
    const same = e => norm(textOf(e)) === text;
    add('text', {value: text}, all.filter(
      e => !/^(SCRIPT|STYLE|HEAD|TITLE)$/.test(e.tagName) && same(e)
           && !Array.from(e.children).some(same)).length);
  }
  for (const attribute of ['data-testid', 'data-test-id', 'data-test', 'data-cy']) {
    const value = el.getAttribute(attribute);
    if (stable(value)) {
      add('testid', {attribute, value}, countCss(`[${attribute}="${CSS.escape(value)}"]`));
      break;
    }
  }
  if (stable(el.id)) add('id', {value: el.id}, countCss('#' + CSS.escape(el.id)));

  const css = [];
  for (const attribute of ['data-index', 'data-id', 'data-source', 'data-player', 'name']) {
    const value = el.getAttribute(attribute);
    if (value && value.length <= 40 && !SECRET.test(value)) {
      css.push(`${tag}[${attribute}="${CSS.escape(value)}"]`);
    }
  }
  const STATE = /^(active|hover|focus|selected|open|closed|paused|playing|visible|hidden)$|(^|-)(active|hover|focus|playing|paused)$/i;
  const classes = Array.from(el.classList).filter(c => stable(c) && !STATE.test(c)).slice(0, 3);
  if (classes.length) css.push(tag + classes.map(c => '.' + CSS.escape(c)).join(''));
  const chosen = css.find(sel => countCss(sel) === 1);
  if (chosen) add('css', {value: chosen}, 1);

  // Calea structurală: ultima alternativă (depinde de structura DOM, nu de ecran).
  const path = [];
  let node = el;
  while (node && node.nodeType === 1) {
    if (stable(node.id) && countCss('#' + CSS.escape(node.id)) === 1) {
      path.unshift('#' + CSS.escape(node.id));
      break;
    }
    let part = node.tagName.toLowerCase();
    const parent = node.parentNode;
    if (parent && parent.children) {
      const twins = Array.from(parent.children).filter(c => c.tagName === node.tagName);
      if (twins.length > 1) part += `:nth-of-type(${twins.indexOf(node) + 1})`;
    }
    path.unshift(part);
    node = node.parentElement;
  }
  const structural = path.join(' > ');
  if (structural && structural !== chosen) {
    add('css', {value: structural, structural: true}, countCss(structural));
  }

  const auth = !!(el.form && el.form.querySelector('input[type=password]'))
    || /password|username|one-time-code|cc-/.test(el.getAttribute('autocomplete') || '');
  return {tag, type: tag === 'input' ? el.type : '', role, auth_field: auth,
          in_shadow_dom: el.getRootNode() !== document, locators};
}
"""

# Instalează ascultătorul în documentul curent. Idempotent; se dezinstalează singur
# dacă gazda răspunde că nu mai înregistrează.
JS_INSTALL = r"""
(binding => {
  const key = '__rec_' + binding;
  if (window[key]) return;
""" + JS_DESCRIBE + r"""
  const TARGETS = 'button, a[href], input, select, textarea, summary, label, [onclick], '
    + '[role=button], [role=link], [role=tab], [role=menuitem], [role=option], [role=switch]';
  const off = () => {
    removeEventListener('pointerdown', down, true);
    removeEventListener('click', click, true);
    delete window[key];
  };
  const send = event => {
    if (!event.isTrusted || event.button > 0) return;       // doar gesturile reale
    let el = event.composedPath()[0];
    if (el && el.nodeType !== 1) el = el.parentElement;
    if (!el || el === document.documentElement) return;
    el = el.closest(TARGETS) || el;
    if (el.tagName === 'INPUT' && el.type === 'password') return;
    if (el.tagName === 'LABEL' && el.control && el.control.type === 'password') return;
    let data;
    try { data = describe(el); } catch (error) { data = {error: String(error && error.name)}; }
    window[binding](data).then(active => { if (!active) off(); }, () => {});
  };
  // La pointerdown: playerele își scot adesea overlay-ul înainte de `click`.
  const down = event => send(event);
  // `detail === 0`: activare din tastatură (Enter / Space), fără pointerdown.
  const click = event => { if (event.detail === 0) send(event); };
  addEventListener('pointerdown', down, true);
  addEventListener('click', click, true);
  window[key] = off;
  window[binding](null).then(active => { if (!active) off(); }, () => {});
})
"""

JS_UNINSTALL = "binding => { const off = window['__rec_' + binding]; if (off) off(); }"

JS_DESCRIBE_ELEMENT = "el => {" + JS_DESCRIBE + "return describe(el); }"
