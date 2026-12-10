// Gleitzeit UI JavaScript

// Check API status
async function checkAPIStatus() {
    const indicator = document.getElementById('api-status');
    if (!indicator) return;

    try {
        const response = await fetch('/api/health');
        if (response.ok) {
            indicator.style.background = 'var(--success-color)';
        } else {
            indicator.style.background = 'var(--error-color)';
        }
    } catch (error) {
        indicator.style.background = 'var(--error-color)';
    }
}

// Initialize HTMX
document.addEventListener('DOMContentLoaded', function() {
    // Check API status on load and periodically
    checkAPIStatus();
    setInterval(checkAPIStatus, 10000); // Every 10 seconds

    // Configure HTMX if available
    if (typeof htmx !== 'undefined') {
        htmx.config.defaultSwapStyle = 'innerHTML';
        htmx.config.defaultSettleDelay = 100;

        // Handle HTMX events
        document.body.addEventListener('htmx:afterRequest', function(event) {
            // Handle errors
            if (event.detail.xhr.status >= 400) {
                console.error('Request failed:', event.detail);
            }
        });

        // Handle workflow submission
        document.body.addEventListener('htmx:afterSwap', function(event) {
            if (event.detail.target.id === 'workflow-result') {
                // Check if submission was successful
                const result = event.detail.target.innerText;
                if (result.includes('workflow_id')) {
                    // Parse response and redirect
                    try {
                        const data = JSON.parse(result);
                        window.location.href = `/workflows/${data.workflow_id}`;
                    } catch (e) {
                        console.log('Workflow submitted successfully');
                    }
                }
            }
        });
    }
});

// Utility functions
function formatDate(dateString) {
    const date = serverTime(dateString);
    return date.toLocaleString();
}

function formatDuration(seconds) {
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const secs = seconds % 60;

    if (hours > 0) {
        return `${hours}h ${minutes}m ${secs}s`;
    } else if (minutes > 0) {
        return `${minutes}m ${secs}s`;
    } else {
        return `${secs}s`;
    }
}

// Copy to clipboard
// Text to the clipboard. navigator.clipboard exists only on a secure address
// (https, localhost) - over plain http to another host (a LAN address) the old way.
async function writeClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
        try { await navigator.clipboard.writeText(text); return; } catch (e) { /* the old way below */ }
    }
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.cssText = 'position: fixed; top: 0; left: 0; opacity: 0;';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    if (!ok) throw new Error('the browser did not allow copying');
}

function copyToClipboard(text) {
    writeClipboard(text).then(() => {
        const msg = document.createElement('div');
        msg.textContent = 'Copied to clipboard!';
        msg.style.cssText = 'position: fixed; top: 20px; right: 20px; background: var(--success-color); color: white; padding: 10px 20px; border-radius: 5px; z-index: 9999;';
        document.body.appendChild(msg);
        setTimeout(() => msg.remove(), 2000);
    }).catch(e => alert(`Not copied: ${e.message}`));
}

// POST an action (retry, ...) to the UI server; reload on success, show the API's reason otherwise.
async function postAction(url, question) {
    if (question && !confirm(question)) return;
    try {
        const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}});
        const data = await response.json().catch(() => ({}));
        if (response.ok) {
            location.reload();
        } else {
            alert(data.detail || data.error || data.message || `Request failed (${response.status})`);
        }
    } catch (error) {
        alert('Request failed: ' + error);
    }
}

function retryTask(taskId) {
    postAction(`/api/tasks/${taskId}/retry`, 'Retry this task? Its workflow continues from here.');
}

function retryWorkflow(workflowId) {
    postAction(`/api/workflows/${workflowId}/retry`, 'Retry the failed tasks of this workflow?');
}


// POST JSON and return the answer; shows the API's reason and returns null on errors.
async function postJson(url, body) {
    try {
        const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                           body: JSON.stringify(body || {})});
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            alert(data.detail ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail))
                              : `Request failed (${response.status})`);
            return null;
        }
        return data;
    } catch (error) {
        alert('Request failed: ' + error);
        return null;
    }
}

// Replays are new runs: open the new run's page
async function replayWorkflow(workflowId, fromTask) {
    const question = fromTask ? `Replay this workflow from task "${fromTask}" as a new run?`
                              : 'Replay this workflow as a new run?';
    if (!confirm(question)) return;
    const data = await postJson(`/api/workflows/${encodeURIComponent(workflowId)}/replay`,
                                fromTask ? {from_task: fromTask} : {});
    if (data) location.href = `/workflows/${encodeURIComponent(data.workflow_id)}`;
}

async function replayTask(taskId) {
    if (!confirm('Run this task again on its own, with the input it received?')) return;
    const data = await postJson(`/api/tasks/${encodeURIComponent(taskId)}/replay`, {});
    if (data) location.href = `/workflows/${encodeURIComponent(data.workflow_id)}`;
}


// ---------------------------------------------------------------- JSON views
// Read-only JSON (CodeMirror): keys and values in their colours, line numbers,
// as tall as the content. Every <pre data-json> becomes such a view when the page
// loads; a page that adds JSON later calls highlightJson(element). A view drawn
// while hidden (a tab, a closed <details>) is redrawn with refreshCodeViews(element);
// opening a <details> does that by itself.
function codeView(element, text) {
    if (typeof CodeMirror === 'undefined') {           // no CodeMirror: plain text
        const pre = document.createElement('pre');
        pre.className = 'code-block';
        pre.textContent = text;
        element.appendChild(pre);
        return null;
    }
    return CodeMirror(element, {
        value: text, mode: {name: 'javascript', json: true},
        readOnly: true, lineNumbers: true, lineWrapping: true, viewportMargin: Infinity,
    });
}

function highlightJson(root) {
    (root || document).querySelectorAll('pre[data-json]').forEach(pre => {
        const holder = document.createElement('div');
        holder.className = 'gz-code' + ['success', 'error'].filter(c => pre.classList.contains(c)).map(c => ' ' + c).join('');
        if (pre.id) holder.id = pre.id;
        pre.replaceWith(holder);
        codeView(holder, pre.textContent);
        try { showEmbeddedJson(holder, JSON.parse(pre.textContent)); } catch (e) { /* not JSON after all */ }
    });
}

// JSON inside a text - an agent's answer ("```json\n[...]\n```", or the text is
// JSON itself): the data, or undefined. Only lists and objects count.
function jsonInText(text) {
    if (typeof text !== 'string' || text.length < 2) return undefined;
    const fence = text.match(/```(?:json)?\s*\n([\s\S]*?)\n?```/);
    const candidates = fence ? [fence[1]] : [text.trim()];
    for (const candidate of candidates) {
        if (!/^[\[{]/.test(candidate.trim())) continue;
        try {
            const value = JSON.parse(candidate);
            if (value !== null && typeof value === 'object') return value;
        } catch (e) { /* not JSON */ }
    }
    return undefined;
}

// Below a JSON view: the JSON found in its text values (two levels deep, at most
// three), each as its own view - the raw text stays as it is above. Not in an
// object the server extracted the JSON from already (`extract: json` puts it
// beside the text as `json` - shown above, once is enough).
function showEmbeddedJson(holder, value) {
    const found = [];
    const visit = (v, path, depth) => {
        if (found.length >= 3 || depth > 2) return;
        if (v !== null && typeof v === 'object' && !Array.isArray(v) && 'json' in v) return;
        if (typeof v === 'string') {
            const data = jsonInText(v);
            if (data !== undefined) found.push([path, data]);
        } else if (v !== null && typeof v === 'object') {
            for (const [k, x] of Object.entries(v)) visit(x, path ? `${path}.${k}` : k, depth + 1);
        }
    };
    visit(value, '', 0);
    for (const [path, data] of found) {
        const label = document.createElement('p');
        label.className = 'muted gz-embedded-label';
        label.textContent = `${path || 'the text'} - JSON in the text:`;
        const box = document.createElement('div');
        box.className = 'gz-code';
        holder.after(label, box);
        holder = box;
        codeView(box, JSON.stringify(data, null, 2));
    }
}

function refreshCodeViews(root) {
    (root || document).querySelectorAll('.CodeMirror').forEach(el => el.CodeMirror && el.CodeMirror.refresh());
}

document.addEventListener('DOMContentLoaded', () => highlightJson(document));
document.addEventListener('toggle', event => refreshCodeViews(event.target), true);   // <details> opened


// ---------------------------------------------------------------- run and task pages
// One time format: local time, UTC on hover. Server timestamps are naive UTC (serverTime).
function when(value) {
    if (!value) return '';
    const d = serverTime(value);
    if (isNaN(d)) return esc(value);
    const p = n => String(n).padStart(2, '0');
    const text = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    return `<span title="${esc(d.toISOString())} UTC">${text}</span>`;
}
// a duration, short: 0.4s, 13s, 2m 1s, 1h 3m
function seconds(s) {
    if (s === null || s === undefined || isNaN(s)) return '';
    if (s < 10) return `${s.toFixed(1)}s`;
    if (s < 60) return `${Math.round(s)}s`;
    const total = Math.round(s);
    if (total < 3600) return total % 60 ? `${Math.floor(total / 60)}m ${total % 60}s` : `${total / 60}m`;
    const m = Math.floor((total % 3600) / 60);
    return m ? `${Math.floor(total / 3600)}h ${m}m` : `${Math.floor(total / 3600)}h`;
}
const badge = status => `<span class="rd-badge ${esc(status)}">${esc((status || 'unknown').replace(/_/g, ' '))}</span>`;
const sizeText = n => n >= 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)} MB` : n >= 1024 ? `${Math.round(n / 1024)} KB` : `${n} B`;
const go = url => { (window.top || window).location.href = url; };       // the whole window, also from an embedded page

// An embedded page (in a list row) tells its parent how tall its content is - the
// content's, not the document's: that never shrinks below the frame's own height.
function reportHeight(id, selector = '.rd') {
    if (window.parent === window) return;
    const content = () => document.querySelector(selector);
    const report = () => window.parent.postMessage(
        {gzRun: id, height: Math.ceil(content().getBoundingClientRect().height) + 8}, location.origin);
    const start = () => new ResizeObserver(report).observe(content());
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
}

// A long view (a result) at a set height, scrolling inside; small icons at its
// top right - expand / collapse, (with `copy`: the text, or an async function
// giving it) copy to the clipboard, (with `link`) open in a tab. The icons stay
// in sight while an expanded view is scrolled.
const GZ_ICONS = {
    expand: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9.5 2.5h4v4M6.5 13.5h-4v-4M13.5 2.5 9 7M2.5 13.5 7 9"/></svg>',
    collapse: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 6.5h-4v-4M2.5 9.5h4v4M9.5 6.5 14 2M6.5 9.5 2 14"/></svg>',
    copy: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="5.5" y="5.5" width="8" height="8" rx="1.2"/><path d="M10.5 5.5V3.7a1.2 1.2 0 0 0-1.2-1.2H3.7a1.2 1.2 0 0 0-1.2 1.2v5.6a1.2 1.2 0 0 0 1.2 1.2h1.8"/></svg>',
    copied: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 8.5 6.5 12 13 4.5"/></svg>',
    tree: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 3h3M5.5 8h3M5.5 13h3M3.5 3v10M3.5 8h2M3.5 13h2M10.5 8h3M10.5 13h3M8.5 3h5"/></svg>',
    text: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 3.5h11M2.5 6.5h8M2.5 9.5h11M2.5 12.5h6"/></svg>',
    raw: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9.5 2H4.5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h7a1 1 0 0 0 1-1V5z"/><path d="M9.5 2v3h3M6 8.5h4M6 11h4"/></svg>',
    open: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9 2.5h4.5V7M13.5 2.5 7.5 8.5M12 9.5v3a1 1 0 0 1-1 1H3.5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h3"/></svg>',
};
// a value as JSON data for the tree: an object or list, or a text that is one
// whole (a model's answer) - else undefined
function jsonOf(value) {
    if (value !== null && typeof value === 'object') return value;
    if (typeof value !== 'string') return undefined;
    const t = value.trim();
    if (!((t.startsWith('{') && t.endsWith('}')) || (t.startsWith('[') && t.endsWith(']')))) return undefined;
    try { return JSON.parse(t); } catch (e) { return undefined; }
}

// JSON as text (default) or as a tree - one choice for every result view, kept in the browser
function gzView() { try { return localStorage.getItem('gz-result-view') === 'tree' ? 'tree' : 'text'; } catch (e) { return 'text'; } }
function setGzView(name) { try { localStorage.setItem('gz-result-view', name); } catch (e) { /* not kept */ } }

// a copy icon: copies `copy` (text, or an async function giving it); a check mark, or "!" with the reason
function gzCopyIcon(button, copy) {
    button.innerHTML = GZ_ICONS.copy;
    button.title = 'Copy to the clipboard';
    button.setAttribute('aria-label', button.title);
    button.addEventListener('click', async () => {
        const show = (icon, title) => {
            button.innerHTML = icon; button.title = title;
            setTimeout(() => { button.innerHTML = GZ_ICONS.copy; button.title = 'Copy to the clipboard'; }, 1500);
        };
        try {
            await writeClipboard(typeof copy === 'function' ? await copy() : copy);
            show(GZ_ICONS.copied, 'Copied');
        } catch (e) {
            show('!', `Not copied: ${e.message}`);
        }
    });
}

// the two view icons, text and tree - the one shown highlighted
const GZ_VIEW_BUTTONS = `<button type="button" class="gz-tool" data-gz-view="text" title="Show as text" aria-label="Show as text">${GZ_ICONS.text}</button><button type="button" class="gz-tool" data-gz-view="tree" title="Show as a tree" aria-label="Show as a tree">${GZ_ICONS.tree}</button><span class="gz-tool-sep"></span>`;
function gzMarkView(container, view) {
    container.querySelectorAll('[data-gz-view]').forEach(b => {
        const on = b.dataset.gzView === view;
        b.classList.toggle('gz-tool-on', on);
        b.setAttribute('aria-pressed', String(on));
    });
}

function collapsible(box, {maxRem = document.body.classList.contains('embedded') ? 24 : 32, link = null, copy = null,
                           tree = undefined, label = ''} = {}) {
    if (!box || box.dataset.collapsible) return;
    box.dataset.collapsible = '1';
    box.classList.add('gz-collapsible', 'gz-collapsed');
    box.style.setProperty('--gz-collapse-h', `${maxRem}rem`);
    const tools = document.createElement('div');
    tools.className = 'gz-tools';
    const treeable = tree !== undefined && tree !== null && typeof tree === 'object' && typeof jsonTree === 'function';
    // label: what the box holds - HTML: the caller escapes what comes from a run (esc) -
    // left in the header strip
    tools.innerHTML = `<span class="gz-tools-label">${label}</span><span class="gz-tools-inner">${treeable ? GZ_VIEW_BUTTONS : ''
        }<button type="button" class="gz-tool" data-gz="toggle"></button>${copy !== null
        ? `<button type="button" class="gz-tool" data-gz="copy" title="Copy to the clipboard" aria-label="Copy to the clipboard">${GZ_ICONS.copy}</button>` : ''}${link
        ? `<a class="gz-tool" href="${esc(link)}" target="_blank" title="Open in a new tab" aria-label="Open in a new tab">${GZ_ICONS.open}</a>` : ''}</span>`;
    box.prepend(tools);
    const toggle = tools.querySelector('[data-gz=toggle]');
    const copyButton = tools.querySelector('[data-gz=copy]');
    if (copyButton) gzCopyIcon(copyButton, copy);
    // text or tree: the tree built when first shown, the other view hidden (CSS: .gz-view-tree)
    const viewButton = tools.querySelector('[data-gz-view]');
    let treeBox = null;
    const showView = name => {
        if (name === 'tree' && !treeBox) {
            treeBox = document.createElement('div');
            treeBox.className = 'gz-tree';
            box.appendChild(treeBox);
            jsonTree(treeBox, tree, {open: 1});
        }
        box.classList.toggle('gz-view-tree', name === 'tree');
        gzMarkView(tools, name);
        if (name === 'text' && typeof refreshCodeViews === 'function') refreshCodeViews(box);
    };
    tools.querySelectorAll('[data-gz-view]').forEach(b => b.addEventListener('click', () => {
        setGzView(b.dataset.gzView);
        showView(b.dataset.gzView);
    }));
    const limit = () => maxRem * parseFloat(getComputedStyle(document.documentElement).fontSize);
    const update = () => {
        if (!box.offsetParent) return;                       // hidden (another tab): measured when shown
        const collapsed = box.classList.contains('gz-collapsed');
        const tall = (collapsed ? box.scrollHeight : box.getBoundingClientRect().height) > limit() + 24;
        box.classList.toggle('gz-collapse-needed', tall);
        toggle.hidden = !tall;
        tools.hidden = !tall && !link && !copyButton && !viewButton && !label;
        toggle.innerHTML = collapsed ? GZ_ICONS.expand : GZ_ICONS.collapse;
        toggle.title = collapsed ? 'Expand - show all' : 'Collapse';
        toggle.setAttribute('aria-label', toggle.title);
    };
    const set = collapsed => {
        box.classList.toggle('gz-collapsed', collapsed);
        update();
        if (typeof refreshCodeViews === 'function') refreshCodeViews(box);
        if (collapsed) box.scrollTop = 0;
        if (collapsed && box.getBoundingClientRect().top < 0) box.scrollIntoView({block: 'start'});
    };
    toggle.addEventListener('click', () => set(!box.classList.contains('gz-collapsed')));
    const sizes = new ResizeObserver(update);
    const watch = () => [...box.children].forEach(c => c !== tools && sizes.observe(c));
    watch();
    new MutationObserver(() => { watch(); update(); }).observe(box, {childList: true});
    sizes.observe(box);
    if (viewButton) showView(gzView());
    update();
}

// A time as "12s ago", "5m ago", "3h ago", "yesterday 14:32", "3d ago" - the exact local
// time (and UTC) on hover. `<span data-ago="...">` elements are kept current by
// refreshAgo(), which a page calls every few seconds.
function agoText(value, now = Date.now()) {
    const d = serverTime(value);
    if (isNaN(d)) return String(value);
    const s = Math.max(0, Math.round((now - d) / 1000));
    const p = n => String(n).padStart(2, '0');
    if (s < 5) return 'just now';
    if (s < 60) return `${s}s ago`;
    if (s < 3570) return `${Math.max(1, Math.round(s / 60))}m ago`;               // to the nearest, as most tools
    const today = new Date(now); today.setHours(0, 0, 0, 0);
    if (s < 6 * 3600 || d >= today) return `${Math.max(1, Math.round(s / 3600))}h ago`;
    const yesterday = new Date(today); yesterday.setDate(today.getDate() - 1);
    if (d >= yesterday) return `yesterday ${p(d.getHours())}:${p(d.getMinutes())}`;
    if (s < 7 * 86400) return `${Math.round((today - new Date(d).setHours(0, 0, 0, 0)) / 86400000)}d ago`;
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function agoSpan(value) {
    if (!value) return '';
    const d = serverTime(value);
    if (isNaN(d)) return esc(value);
    const p = n => String(n).padStart(2, '0');
    const exact = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    return `<span data-ago="${esc(value)}" title="${esc(exact)} (${esc(d.toISOString())} UTC)">${esc(agoText(value))}</span>`;
}
function refreshAgo(root = document) {
    const now = Date.now();
    root.querySelectorAll('[data-ago]').forEach(el => {
        const text = agoText(el.dataset.ago, now);
        if (el.textContent !== text) el.textContent = text;
    });
}

// After a run's status in a list: what stands out in it (the checks of its
// report, kept when it finished) - red for problems, orange for warnings, a
// link to the report. Only after a status that looks clean - "failed" and
// "cancelled" say it already. Nothing for a clean run, or one from before checks.
function checksMark(w) {
    const c = (w && w.checks) || {};
    if (!c.problem && !c.warning) return '';
    if (['failed', 'cancelled'].includes(w.status)) return '';
    const said = [];
    if (c.problem) said.push(`${c.problem} problem${c.problem === 1 ? '' : 's'}`);
    if (c.warning) said.push(`${c.warning} warning${c.warning === 1 ? '' : 's'}`);
    const id = encodeURIComponent(w.workflow_id || w.id || '');
    return `<a class="rl-checks ${c.problem ? 'problem' : 'warning'}" href="/workflows/${esc(id)}#report"
        title="${esc(said.join(' · '))} - the checks in its report" onclick="event.stopPropagation()">⚠</a>`;
}


// ---------------------------------------------------------------- files of runs (core/files.py)

// what a file is, by its type and name - for its icon
function fileKind(f) {
    const m = f.mime || '', ext = (f.name || '').toLowerCase().split('.').pop();
    if (m.startsWith('image/')) return 'image';
    if (m === 'application/pdf') return 'pdf';
    if (/^(csv|tsv|xlsx?|ods|parquet)$/.test(ext)) return 'table';
    if (/^(json|jsonl|xml|ya?ml|toml)$/.test(ext) || /json|xml|yaml/.test(m)) return 'data';
    if (/^(py|js|ts|sh|bash|r|sql|html?|css|java|go|rs|c|cpp|h|rb|ipynb)$/.test(ext)) return 'code';
    if (/^(zip|gz|tgz|tar|bz2|xz|7z)$/.test(ext)) return 'archive';
    if (m.startsWith('audio/')) return 'audio';
    if (m.startsWith('video/')) return 'video';
    if (m.startsWith('text/') || /^(txt|md|log|rst)$/.test(ext)) return 'text';
    return 'other';
}

const FILE_PAGE = '<path d="M4 1.5h5.5L13 5v9.5H4z"/><path d="M9.5 1.5V5H13"/>';
const FILE_ICONS = {
    image: '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/><circle cx="5.8" cy="6.2" r="1.2"/><path d="m2.5 12 3.8-3.8 2.7 2.7 1.8-1.8 2.7 2.7"/>',
    pdf: FILE_PAGE + '<path d="M6 8.5h5M6 10.5h5M6 12.5h3"/>',
    text: FILE_PAGE + '<path d="M6 8.5h5M6 10.5h5M6 12.5h3.5"/>',
    table: '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/><path d="M2 6.2h12M2 9.8h12M6.5 2.5v11"/>',
    data: '<path d="M5.5 2.5c-1.5 0-2 .7-2 2v1.8c0 .9-.6 1.7-1.5 1.7.9 0 1.5.8 1.5 1.7v1.8c0 1.3.5 2 2 2M10.5 2.5c1.5 0 2 .7 2 2v1.8c0 .9.6 1.7 1.5 1.7-.9 0-1.5.8-1.5 1.7v1.8c0 1.3-.5 2-2 2"/>',
    code: '<path d="M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5M9 3l-2 10"/>',
    archive: '<rect x="2" y="2.5" width="12" height="3" rx="1"/><path d="M3 5.5v8h10v-8M6.5 8h3"/>',
    audio: '<path d="M6 12V3.5l7-1.5V10.5"/><circle cx="4.5" cy="12" r="1.5"/><circle cx="11.5" cy="10.5" r="1.5"/>',
    video: '<rect x="2" y="4" width="9" height="8" rx="1.5"/><path d="m11 7 3-2v6l-3-2"/>',
    other: FILE_PAGE,
};
const FILE_LABELS = {image: 'Image', pdf: 'PDF', text: 'Text', table: 'Table', data: 'Data', code: 'Code',
                     archive: 'Archive', audio: 'Audio', video: 'Video', other: 'File'};

const fileIcon = f => { const k = fileKind(f);
    return `<span class="gz-file-icon gz-file-${k}" title="${FILE_LABELS[k]}"><svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">${FILE_ICONS[k]}</svg></span>`; };

// a type for records that have none (input files recorded before they kept it)
function guessMime(name) {
    const ext = (name || '').toLowerCase().split('.').pop();
    return {png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp',
            svg: 'image/svg+xml', pdf: 'application/pdf', json: 'application/json', xml: 'application/xml',
            csv: 'text/csv', txt: 'text/plain', md: 'text/plain', html: 'text/html', yaml: 'text/plain',
            yml: 'text/plain'}[ext] || 'application/octet-stream';
}

const fileUrl = (f, download = false) =>
    `/files/${encodeURIComponent(f.sha256)}?name=${encodeURIComponent(f.name)}${download ? '&download=true' : ''}`;

// a file shown in place: an image, a PDF, text / CSV / XML / JSON (as text or a tree)
async function showFilePreview(box, f, title = `${f.task} · ${f.name}`, onClose = null) {
    const head = `<div class="rd-file-head"><h3 class="rd-file-title">${esc(title)}</h3>${onClose ?
        '<button class="btn btn-secondary btn-sm rd-file-close" title="Close the preview">Close</button>' : ''}</div>`;
    if (onClose) box.addEventListener('click', event => {
        if (event.target.closest('.rd-file-close')) onClose();
    });
    if (f.stored === false) { box.innerHTML = `${head}<p class="rd-muted">Not stored: ${esc(f.reason || '')}</p>`; return; }
    const url = fileUrl(f), mime = f.mime || '';
    if (mime.startsWith('image/')) {
        box.innerHTML = `${head}<img class="rd-file-image" src="${url}" alt="${esc(f.name)}">`;
    } else if (mime === 'application/pdf') {
        box.innerHTML = `${head}<iframe class="rd-file-pdf" src="${url}" title="${esc(f.name)}"></iframe>`;
    } else if (mime.startsWith('text/') || /json|xml|yaml|csv/.test(mime)) {
        if ((f.size || 0) > 5 * 1024 * 1024) {
            box.innerHTML = `${head}<p class="rd-muted">Too large to show here (${sizeText(f.size)}) - <a href="${url}" target="_blank" rel="noopener">open it</a>.</p>`;
            return;
        }
        box.innerHTML = `${head}<p class="rd-muted">Loading…</p>`;
        const text = await (await fetch(url)).text();
        let tree, shown = text;
        if (mime.includes('json')) { try { tree = JSON.parse(text); shown = JSON.stringify(tree, null, 2); } catch (e) { tree = undefined; } }
        else if (mime.includes('xml')) shown = prettyXml(text);
        box.innerHTML = `${head}<div class="gz-code rd-file-text"></div>`;
        const code = box.querySelector('.rd-file-text');
        codeView(code, shown);
        collapsible(code, {link: url, copy: text, tree, label: esc(f.name)});
    } else {
        box.innerHTML = `${head}<p class="rd-muted">No preview for ${esc(mime || 'this type')} -
            <a href="${fileUrl(f, true)}">download it</a>.</p>`;
    }
}

// XML indented for reading - one element per line; an element with text in it
// (a paragraph with <italic> inside) stays on one line, as written. Not XML: as it is.
function prettyXml(text) {
    let doc;
    try { doc = new DOMParser().parseFromString(text, 'application/xml'); } catch (e) { return text; }
    if (doc.getElementsByTagName('parsererror').length) return text;
    const serializer = new XMLSerializer(), lines = [];
    const decl = text.match(/^\s*<\?xml[^>]*\?>/);
    if (decl) lines.push(decl[0].trim());
    const quote = v => v.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
    const open = el => `<${el.nodeName}${Array.from(el.attributes).map(a => ` ${a.name}="${quote(a.value)}"`).join('')}`;
    const walk = (node, depth) => {
        const pad = '  '.repeat(depth);
        if (node.nodeType === Node.ELEMENT_NODE) {
            const kids = Array.from(node.childNodes).filter(k => !(k.nodeType === Node.TEXT_NODE && !k.nodeValue.trim()));
            const hasText = kids.some(k => k.nodeType === Node.TEXT_NODE || k.nodeType === Node.CDATA_SECTION_NODE);
            if (!kids.length) lines.push(`${pad}${open(node)}/>`);
            else if (hasText) lines.push(pad + serializer.serializeToString(node).replace(/ xmlns(:\w+)?="[^"]*"/g, (m) => node.getAttributeNode(m.trim().split('=')[0]) ? m : ''));
            else {
                lines.push(`${pad}${open(node)}>`);
                kids.forEach(k => walk(k, depth + 1));
                lines.push(`${pad}</${node.nodeName}>`);
            }
        } else if (node.nodeType === Node.TEXT_NODE) {
            if (node.nodeValue.trim()) lines.push(pad + serializer.serializeToString(node).trim());
        } else {
            lines.push(pad + serializer.serializeToString(node));      // a comment, a DOCTYPE, an instruction
        }
    };
    Array.from(doc.childNodes).forEach(n => walk(n, 0));
    return lines.join('\n');
}

