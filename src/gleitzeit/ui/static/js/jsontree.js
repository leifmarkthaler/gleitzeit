// A JSON value as a tree, like a browser's console: an object or a list on one
// line with + / - to open and close it; closed, a short preview
// ({de: "Anteriore…", region: Array(1), …} / Array(6) ["a", "b", …]).
// Children are built when opened (a large value stays quick), long objects and
// lists in steps of STEP entries. Hover: the path - as a reference in a
// workflow writes it (procedures.0.region) - and a copy icon for that part.
//
//   const tree = jsonTree(element, value, {open: 1});
//   tree.expandAll();   tree.collapseAll();

(function () {
    const STEP = 200;                 // entries shown at a time
    const LONG_TEXT = 2000;           // a longer string: cut, "show all" beside it
    const EXPAND_BUDGET = 3000;       // Expand all opens at most this many nodes

    const isContainer = v => v !== null && typeof v === 'object';
    const kindOf = v => Array.isArray(v) ? 'array' : isContainer(v) ? 'object' : v === null ? 'null' : typeof v;
    const keyText = k => /^[A-Za-z_$][\w$]*$/.test(k) ? k : JSON.stringify(k);
    const pathOf = (parent, key) => parent === '' ? String(key) : `${parent}.${key}`;

    function make(tag, cls, text) {
        const el = document.createElement(tag);
        if (cls) el.className = cls;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    // a value on one line: a primitive in full (a long text cut), a container as a preview
    function primitive(value) {
        const kind = kindOf(value);
        if (kind === 'string') {
            const el = make('span', 'jt-string');
            const full = JSON.stringify(value);
            if (value.length <= LONG_TEXT) { el.textContent = full; return el; }
            el.textContent = JSON.stringify(value.slice(0, LONG_TEXT)).slice(0, -1) + '…"';
            const more = make('button', 'jt-more', `show all (${value.length.toLocaleString()} characters)`);
            more.type = 'button';
            more.addEventListener('click', e => { e.stopPropagation(); el.textContent = full; more.remove(); });
            const wrap = make('span');
            wrap.append(el, ' ', more);
            return wrap;
        }
        return make('span', `jt-${kind}`, String(value));
    }

    function shortValue(value) {
        if (Array.isArray(value)) return `Array(${value.length})`;
        if (isContainer(value)) return '{…}';
        if (typeof value === 'string') return JSON.stringify(value.length > 24 ? value.slice(0, 24) + '…' : value);
        return String(value);
    }

    function preview(value) {
        const el = make('span', 'jt-preview');
        let text;
        if (Array.isArray(value)) {
            const items = [];
            for (const item of value) {
                if (items.join(', ').length > 60) { items.push('…'); break; }
                items.push(shortValue(item));
            }
            text = `Array(${value.length})` + (value.length ? ` [${items.join(', ')}]` : ' []');
        } else {
            const keys = Object.keys(value), parts = [];
            for (const k of keys) {
                if (parts.join(', ').length > 70) { parts.push('…'); break; }
                parts.push(`${keyText(k)}: ${shortValue(value[k])}`);
            }
            text = keys.length ? `{${parts.join(', ')}}` : '{}';
        }
        el.textContent = text;
        return el;
    }

    // key: null for the whole value; isIndex: the key is a list's index
    function node(key, value, path, depth, state, isIndex = false) {
        const box = make('div', 'jt-node');
        const row = make('div', 'jt-row');
        row.title = path === '' ? 'the whole value' : path;
        box.appendChild(row);
        const container = isContainer(value);
        const size = container ? (Array.isArray(value) ? value.length : Object.keys(value).length) : 0;
        const toggle = make('button', 'jt-toggle');
        toggle.type = 'button';
        if (!container || !size) toggle.classList.add('jt-leaf');
        row.appendChild(toggle);
        if (key !== null) {
            row.appendChild(make('span', isIndex ? 'jt-index' : 'jt-key', isIndex ? key : keyText(key)));
            row.appendChild(make('span', 'jt-colon', ': '));
        }
        if (!container) {
            row.appendChild(primitive(value));
        } else {
            const summary = preview(value);
            row.appendChild(summary);
            const count = make('span', 'jt-count', Array.isArray(value) ? '' : `${size} ${size === 1 ? 'key' : 'keys'}`);
            if (!size) count.hidden = true;
            row.appendChild(count);
            // open, the line says what it is (the console's "Object" / "Array(49)")
            const label = make('span', 'jt-label', Array.isArray(value) ? `Array(${size})` : 'Object');
            label.hidden = true;
            row.insertBefore(label, count);
            box._jt = {value, path, depth, built: false, open: false, toggle, summary, count, label, state};
        }
        const copy = make('button', 'jt-copy');
        copy.type = 'button';
        copy.title = 'Copy this part';
        copy.innerHTML = '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="5.5" y="5.5" width="8" height="8" rx="1.2"/><path d="M10.5 5.5V3.7a1.2 1.2 0 0 0-1.2-1.2H3.7a1.2 1.2 0 0 0-1.2 1.2v5.6a1.2 1.2 0 0 0 1.2 1.2h1.8"/></svg>';
        copy.addEventListener('click', async e => {
            e.stopPropagation();
            try {
                await writeClipboard(typeof value === 'string' ? value : JSON.stringify(value, null, 2));
                copy.classList.add('jt-copied'); copy.title = 'Copied';
            } catch (err) { copy.title = `Not copied: ${err.message}`; }
            setTimeout(() => { copy.classList.remove('jt-copied'); copy.title = 'Copy this part'; }, 1200);
        });
        row.appendChild(copy);
        if (container && size) {
            row.classList.add('jt-openable');
            row.addEventListener('click', e => {
                if (e.target.closest('.jt-copy, .jt-more') || window.getSelection().toString()) return;
                setOpen(box, !box._jt.open);
            });
            setOpen(box, depth < state.openDepth);
        } else if (container) {
            box._jt.open = false;
        }
        return box;
    }

    function addChildren(box, from) {
        const jt = box._jt, value = jt.value;
        const entries = Array.isArray(value) ? value.map((v, i) => [String(i), v]) : Object.entries(value);
        const list = jt.children;
        const end = Math.min(entries.length, from + STEP);
        for (let i = from; i < end; i++) {
            const [k, v] = entries[i];
            list.appendChild(node(k, v, pathOf(jt.path, k), jt.depth + 1, jt.state, Array.isArray(value)));
        }
        if (end < entries.length) {
            const more = make('button', 'jt-more jt-more-row', `show ${Math.min(STEP, entries.length - end)} more (${end.toLocaleString()} of ${entries.length.toLocaleString()})`);
            more.type = 'button';
            more.addEventListener('click', () => { more.remove(); addChildren(box, end); });
            list.appendChild(more);
        }
    }

    function setOpen(box, open) {
        const jt = box._jt;
        if (!jt) return;
        if (open && !jt.built) {
            jt.children = make('div', 'jt-children');
            box.appendChild(jt.children);
            jt.built = true;
            addChildren(box, 0);
        }
        jt.open = open;
        if (jt.children) jt.children.hidden = !open;
        jt.toggle.textContent = open ? '−' : '+';
        jt.toggle.setAttribute('aria-expanded', String(open));
        jt.summary.hidden = open;
        jt.label.hidden = !open;
        box.classList.toggle('jt-open', open);
    }

    window.jsonTree = function (element, value, {open = 1} = {}) {
        const state = {openDepth: open};
        element.innerHTML = '';
        element.classList.add('jt');
        const root = node(null, value, '', 0, state);
        element.appendChild(root);
        return {
            // open level by level, at most EXPAND_BUDGET nodes; returns whether all are open
            expandAll() {
                let queue = [root], opened = 0;
                while (queue.length && opened < EXPAND_BUDGET) {
                    const next = [];
                    for (const box of queue) {
                        if (!box._jt || box.querySelector(':scope > .jt-row > .jt-leaf')) continue;
                        if (!box._jt.open) { setOpen(box, true); opened++; }
                        next.push(...box._jt.children.querySelectorAll(':scope > .jt-node'));
                        if (opened >= EXPAND_BUDGET) break;
                    }
                    queue = next;
                }
                return !queue.length;
            },
            // the top level stays open, everything below closes
            collapseAll() {
                root.querySelectorAll('.jt-node.jt-open').forEach(box => { if (box !== root) setOpen(box, false); });
                setOpen(root, true);
            },
        };
    };
})();
