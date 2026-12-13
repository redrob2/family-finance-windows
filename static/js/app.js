// Small page helpers (no inline scripts: the content security policy forbids them).

(function () {
  const root = document.documentElement;
  try {
    const saved = localStorage.getItem('theme');
    if (saved === 'light' || saved === 'dark') root.dataset.theme = saved;
  } catch (e) { /* storage blocked: follow the system */ }

  // Behaviors for one part of the page; run again on content swapped in place
  // (the spending charts' click-to-drill)
  function initScope(scope) {
    // "Are you sure?" on buttons with data-confirm
    scope.querySelectorAll('[data-confirm]').forEach((el) => {
      el.addEventListener('click', (ev) => {
        if (!confirm(el.dataset.confirm)) ev.preventDefault();
      });
    });

    // Buttons that start a slow request show they're working and can't be double-clicked
    scope.querySelectorAll('form').forEach((form) => {
      form.addEventListener('submit', (ev) => {
        const btn = ev.submitter;
        if (btn && btn.dataset.busy) {
          // Let the button's own name/value still be submitted
          setTimeout(() => { btn.disabled = true; btn.textContent = btn.dataset.busy; }, 0);
        }
      });
    });

    // Bar sizes come from data attributes (inline styles are blocked by the CSP)
    scope.querySelectorAll('[data-width]').forEach((el) => {
      el.style.width = `${Math.max(0, Math.min(100, parseFloat(el.dataset.width) || 0))}%`;
    });
    scope.querySelectorAll('[data-left]').forEach((el) => {
      el.style.left = `${Math.max(0, Math.min(100, parseFloat(el.dataset.left) || 0))}%`;
    });

    // Selects that apply as soon as they change (year pickers and the like)
    scope.querySelectorAll('select[data-autosubmit]').forEach((sel) => {
      sel.addEventListener('change', () => (sel.form.requestSubmit ? sel.form.requestSubmit() : sel.form.submit()));
    });
    // Chart tooltips: any element with data-tip
    const tip = document.querySelector('.viz-tooltip');
    if (tip) {
    scope.querySelectorAll('svg.viz, .viz-rows').forEach((svg) => {
      const cursor = svg.querySelector('.viz-cursor');
      svg.addEventListener('pointermove', (ev) => {
        const hit = ev.target.closest('[data-tip]');
        if (!hit) { tip.hidden = true; return; }
        tip.textContent = hit.dataset.tip;
        tip.hidden = false;
        const pad = 14;
        let x = ev.clientX + pad;
        const y = ev.clientY + pad;
        if (x + tip.offsetWidth > window.innerWidth - 8) x = ev.clientX - tip.offsetWidth - pad;
        tip.style.left = `${x}px`;
        tip.style.top = `${y}px`;
        svg.classList.add('hovering');
        if (cursor && hit.dataset.x) {
          cursor.setAttribute('cx', hit.dataset.x);
          cursor.setAttribute('cy', hit.dataset.y);
        }
      });
      svg.addEventListener('pointerleave', () => {
        tip.hidden = true;
        svg.classList.remove('hovering');
      });
    });
    }
  }
  window.ffInitScope = initScope;

  document.addEventListener('DOMContentLoaded', () => {
    // Light / dark toggle
    const toggle = document.querySelector('.theme-toggle');
    if (toggle) {
      toggle.addEventListener('click', () => {
        const dark = root.dataset.theme
          ? root.dataset.theme === 'dark'
          : matchMedia('(prefers-color-scheme: dark)').matches;
        root.dataset.theme = dark ? 'light' : 'dark';
        try { localStorage.setItem('theme', root.dataset.theme); } catch (e) { /* ignore */ }
      });
    }

    // Side menu: on a wide screen the button hides or shows the pane (remembered
    // in a cookie so the page is drawn right the first time); on a phone it
    // slides in over the page.
    const navToggle = document.querySelector('.nav-toggle');
    const body = document.body;
    const scrim = document.querySelector('.sidebar-scrim');
    const narrow = () => matchMedia('(max-width: 900px)').matches;
    const syncToggle = () => {
      if (!navToggle) return;
      const shown = narrow() ? body.classList.contains('sidebar-open') : !body.classList.contains('sidebar-hidden');
      navToggle.setAttribute('aria-expanded', shown ? 'true' : 'false');
    };
    const closeDrawer = () => {
      body.classList.remove('sidebar-open');
      if (scrim) scrim.hidden = true;
      syncToggle();
    };
    if (navToggle) {
      navToggle.addEventListener('click', () => {
        if (narrow()) {
          const open = body.classList.toggle('sidebar-open');
          if (scrim) scrim.hidden = !open;
          if (open) { const first = document.querySelector('#nav a'); if (first) first.focus(); }
        } else {
          const hidden = body.classList.toggle('sidebar-hidden');
          const secure = location.protocol === 'https:' ? '; Secure' : '';
          document.cookie = `ff_sidebar=${hidden ? 'hidden' : 'shown'}; Path=/; Max-Age=31536000; SameSite=Strict${secure}`;
        }
        syncToggle();
      });
      if (scrim) scrim.addEventListener('click', closeDrawer);
      document.addEventListener('keydown', (ev) => {
        if (ev.key === 'Escape' && body.classList.contains('sidebar-open')) { closeDrawer(); navToggle.focus(); }
      });
      matchMedia('(max-width: 900px)').addEventListener('change', closeDrawer);
      syncToggle();
    }

    // Installable app (Android "Install app"): a service worker that never
    // stores your data, only shows a notice when the server can't be reached
    if ('serviceWorker' in navigator && location.protocol === 'https:') {
      navigator.serviceWorker.register('/sw.js').catch(() => { /* not installable here; the site still works */ });
    }

    // A checkbox can hide fields it replaces (e.g. a known employer formula)
    document.querySelectorAll('[data-hides]').forEach((box) => {
      const target = document.getElementById(box.dataset.hides);
      if (!target) return;
      const update = () => { target.hidden = box.checked; };
      box.addEventListener('change', update);
      update();
    });

    // "Tick all" box for a list of checkboxes with the same name
    document.querySelectorAll('[data-check-all]').forEach((all) => {
      const form = all.closest('form');
      const boxes = () => form.querySelectorAll(`input[type="checkbox"][name="${all.dataset.checkAll}"]`);
      all.addEventListener('change', () => boxes().forEach((b) => { b.checked = all.checked; }));
    });

    // ✨ Suggest a value for a planning field (button or right-click)
    const aiForm = document.querySelector('form[data-ai-fields]');
    if (aiForm && aiForm.dataset.aiFields) {
      const fields = new Set(aiForm.dataset.aiFields.split(','));
      const csrf = document.querySelector('meta[name="csrf-token"]');
      let menu = null;
      const closeMenu = () => { if (menu) { menu.remove(); menu = null; } };
      document.addEventListener('click', closeMenu);
      document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeMenu(); });

      const formValues = () => {
        const out = {};
        new FormData(aiForm).forEach((v, k) => { if (k !== 'csrf_token' && typeof v === 'string') out[k] = v; });
        return out;
      };

      const suggest = async (input) => {
        const holder = input.closest('label') || input;
        let box = holder.nextElementSibling;
        if (!box || !box.classList.contains('ai-suggest')) {
          box = document.createElement('div');
          box.className = 'ai-suggest';
          holder.after(box);
        }
        box.replaceChildren(Object.assign(document.createElement('p'), { className: 'muted small', textContent: 'Asking Claude…' }));
        try {
          const resp = await fetch(aiForm.dataset.aiUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf ? csrf.content : '' },
            body: JSON.stringify({ field: input.name, values: formValues() }),
          });
          const data = await resp.json();
          box.replaceChildren();
          if (!resp.ok) {
            box.append(Object.assign(document.createElement('p'), { className: 'up small', textContent: data.error || 'Something went wrong.' }));
            return;
          }
          const head = document.createElement('div');
          head.className = 'ai-suggest-head';
          head.append(Object.assign(document.createElement('strong'), { textContent: `Suggested: ${data.value}` }),
            Object.assign(document.createElement('span'), { className: `tag conf-${data.confidence}`, textContent: data.confidence }));
          box.append(head, Object.assign(document.createElement('p'), { className: 'small', textContent: data.explanation }));
          if (data.sources && data.sources.length) {
            const list = document.createElement('p');
            list.className = 'small muted';
            list.append('Sources: ');
            data.sources.forEach((s, i) => {
              const a = Object.assign(document.createElement('a'), { href: s.url, textContent: s.title, target: '_blank', rel: 'noopener noreferrer' });
              list.append(a, i < data.sources.length - 1 ? ' · ' : '');
            });
            box.append(list);
          }
          const row = document.createElement('div');
          row.className = 'row wrap';
          const use = Object.assign(document.createElement('button'), { type: 'button', className: 'btn small primary', textContent: 'Use this' });
          const no = Object.assign(document.createElement('button'), { type: 'button', className: 'btn small', textContent: 'Dismiss' });
          use.addEventListener('click', () => { input.value = data.value; input.classList.add('ai-filled'); box.remove(); input.focus(); });
          no.addEventListener('click', () => box.remove());
          row.append(use, no, Object.assign(document.createElement('span'), { className: 'muted small', textContent: 'Remember to Save.' }));
          box.append(row);
        } catch (err) {
          box.replaceChildren(Object.assign(document.createElement('p'), { className: 'up small', textContent: "Couldn't reach the app. Try again." }));
        }
      };

      aiForm.querySelectorAll('input[name]').forEach((input) => {
        if (!fields.has(input.name)) return;
        const btn = Object.assign(document.createElement('button'), {
          type: 'button', className: 'ai-btn', textContent: '✨', title: 'Suggest a value with Claude',
        });
        btn.setAttribute('aria-label', 'Suggest a value with Claude');
        btn.addEventListener('click', (e) => { e.preventDefault(); suggest(input); });
        // Input and button share one row
        const wrap = document.createElement('span');
        wrap.className = 'ai-wrap';
        input.replaceWith(wrap);
        wrap.append(input, btn);
        input.addEventListener('contextmenu', (e) => {
          if (e.shiftKey) return; // Shift + right-click: the browser's own menu
          e.preventDefault();
          closeMenu();
          menu = document.createElement('div');
          menu.className = 'ai-menu';
          const item = Object.assign(document.createElement('button'), { type: 'button', textContent: '✨ Suggest with AI' });
          item.addEventListener('click', () => { closeMenu(); suggest(input); });
          menu.append(item);
          menu.style.left = `${e.pageX}px`;
          menu.style.top = `${e.pageY}px`;
          document.body.append(menu);
          item.focus();
        });
      });
    }

    // Example questions fill the question box
    document.querySelectorAll('[data-fill]').forEach((chip) => {
      chip.addEventListener('click', () => {
        const box = document.querySelector(`[name="${chip.dataset.fill}"]`);
        if (box) { box.value = chip.textContent.trim(); box.focus(); }
      });
    });

    document.querySelectorAll('[data-print]').forEach((btn) => {
      btn.addEventListener('click', () => window.print());
    });

    // Receipt photos: shrunk in the browser before upload. Phone photos are
    // several MB; Claude reads ~2000px fine, and HEIC becomes JPEG on the way.
    document.querySelectorAll('input[type="file"][data-shrink]').forEach((input) => {
      const max = parseInt(input.dataset.shrink, 10) || 2000;
      const submit = input.form && input.form.querySelector('button[type="submit"]');
      input.addEventListener('change', async () => {
        if (!window.DataTransfer || !window.createImageBitmap || !input.files.length) return;
        if (submit) submit.disabled = true;
        const out = new DataTransfer();
        for (const file of input.files) {
          try {
            const bmp = await createImageBitmap(file, { imageOrientation: 'from-image' });
            const scale = Math.min(1, max / Math.max(bmp.width, bmp.height));
            const canvas = document.createElement('canvas');
            canvas.width = Math.round(bmp.width * scale);
            canvas.height = Math.round(bmp.height * scale);
            canvas.getContext('2d').drawImage(bmp, 0, 0, canvas.width, canvas.height);
            const blob = await new Promise((done) => canvas.toBlob(done, 'image/jpeg', 0.85));
            out.items.add(blob ? new File([blob], `${file.name.replace(/\.\w+$/, '')}.jpg`, { type: 'image/jpeg' }) : file);
          } catch (e) {
            out.items.add(file); // the server says if it can't use it
          }
        }
        input.files = out.files;
        if (submit) submit.disabled = false;
      });
    });

    // Passkeys: sign in (data-passkey="signin") and add one (data-passkey="register")
    const b64u = {
      bytes: (s) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((s.length + 3) % 4)), (c) => c.charCodeAt(0)),
      text: (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''),
    };
    const csrfToken = () => { const m = document.querySelector('meta[name="csrf-token"]'); return m ? m.content : ''; };
    const postJSON = async (url, body) => {
      const resp = await fetch(url, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
        body: JSON.stringify(body || {}),
      });
      let data = {};
      try { data = await resp.json(); } catch (e) { /* not JSON */ }
      if (!resp.ok || data.error) throw new Error(data.error || 'Something went wrong. Reload the page and try again.');
      return data;
    };
    const credentialJSON = (cred) => {
      if (typeof cred.toJSON === 'function') return cred.toJSON();
      const r = cred.response;
      const response = { clientDataJSON: b64u.text(r.clientDataJSON) };
      if (r.attestationObject) {
        response.attestationObject = b64u.text(r.attestationObject);
        if (r.getTransports) response.transports = r.getTransports();
      } else {
        response.authenticatorData = b64u.text(r.authenticatorData);
        response.signature = b64u.text(r.signature);
        if (r.userHandle) response.userHandle = b64u.text(r.userHandle);
      }
      return { id: cred.id, rawId: b64u.text(cred.rawId), type: cred.type, response,
               clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
               authenticatorAttachment: cred.authenticatorAttachment || undefined };
    };
    const passkeyMessage = (err) => (err && (err.name === 'NotAllowedError' || err.name === 'AbortError')
      ? 'The passkey request was cancelled or timed out.' : (err && err.message) || 'That didn\'t work. Try again.');
    document.querySelectorAll('[data-passkey]').forEach((el) => {
      const box = el.closest('.passkey-box, form, section') || document;
      const errorEl = box.querySelector('[data-passkey-error]');
      const showError = (msg) => { if (errorEl) { errorEl.textContent = msg; errorEl.hidden = !msg; } };
      if (!window.PublicKeyCredential) {
        showError("This browser doesn't support passkeys.");
        if (el.tagName === 'BUTTON') el.disabled = true;
        return;
      }
      if (el.dataset.passkey === 'signin') {
        el.addEventListener('click', async () => {
          showError('');
          el.disabled = true;
          try {
            const opts = await postJSON(el.dataset.options, {});
            const publicKey = Object.assign({}, opts, {
              challenge: b64u.bytes(opts.challenge),
              allowCredentials: (opts.allowCredentials || []).map((c) => Object.assign({}, c, { id: b64u.bytes(c.id) })),
            });
            const cred = await navigator.credentials.get({ publicKey });
            const done = await postJSON(el.dataset.verify, { credential: credentialJSON(cred) });
            window.location.assign(done.redirect || '/');
          } catch (err) {
            showError(passkeyMessage(err));
            el.disabled = false;
          }
        });
      } else if (el.dataset.passkey === 'register') {
        el.addEventListener('submit', async (ev) => {
          ev.preventDefault();
          showError('');
          const button = el.querySelector('button[type="submit"]');
          if (button) button.disabled = true;
          try {
            const pw = el.querySelector('[name="current_password"]');
            const opts = await postJSON(el.dataset.options, { current_password: pw ? pw.value : '' });
            const publicKey = Object.assign({}, opts, {
              challenge: b64u.bytes(opts.challenge),
              user: Object.assign({}, opts.user, { id: b64u.bytes(opts.user.id) }),
              excludeCredentials: (opts.excludeCredentials || []).map((c) => Object.assign({}, c, { id: b64u.bytes(c.id) })),
            });
            const cred = await navigator.credentials.create({ publicKey });
            const name = el.querySelector('[name="name"]');
            const done = await postJSON(el.dataset.verify, { credential: credentialJSON(cred), name: name ? name.value : '' });
            window.location.assign(done.redirect || window.location.href);
          } catch (err) {
            showError(err && err.name === 'InvalidStateError' ? 'This device already has a passkey for your account.' : passkeyMessage(err));
            if (button) button.disabled = false;
          }
        });
      }
    });

    // Spending charts: click a slice, bar, line, legend entry or row to open what's
    // inside it. Other views of the Spending page load in place (the old one stays
    // dimmed meanwhile) and Back returns to the level before; anything else, like
    // a merchant's transactions, opens normally.
    const spend = document.getElementById('spending-root');
    const isSpending = (url) => {
      try {
        const u = new URL(url, location.href);
        return u.origin === location.origin && u.pathname === '/spending';
      } catch (e) { return false; }
    };
    const loadSpending = async (url, push) => {
      spend.classList.add('loading');
      try {
        const resp = await fetch(url, { credentials: 'same-origin' });
        const doc = new DOMParser().parseFromString(await resp.text(), 'text/html');
        const fresh = doc.getElementById('spending-root');
        if (!resp.ok || !fresh) { window.location.assign(url); return; }
        spend.replaceChildren(...fresh.childNodes);
        document.title = doc.title;
        if (push) history.pushState({ spending: true }, '', url);
        initScope(spend);
        const top = spend.getBoundingClientRect().top;
        if (top < 0) window.scrollBy(0, top - 64);
      } catch (e) {
        window.location.assign(url);
      } finally {
        spend.classList.remove('loading');
      }
    };
    document.addEventListener('click', (ev) => {
      if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      const el = ev.target.closest('[data-href], a[href]');
      if (!el) return;
      const url = el.dataset.href || el.getAttribute('href');
      if (spend && spend.contains(el) && isSpending(url)) {
        ev.preventDefault();
        loadSpending(url, true);
      } else if (el.dataset.href) {
        ev.preventDefault();
        window.location.assign(url);
      }
    });
    if (spend) {
      spend.addEventListener('submit', (ev) => {
        const form = ev.target;
        if ((form.getAttribute('method') || 'get').toLowerCase() !== 'get' || !isSpending(form.action)) return;
        ev.preventDefault();
        const url = new URL(form.action, location.href);
        url.search = new URLSearchParams(new FormData(form)).toString();
        loadSpending(url.toString(), true);
      });
      window.addEventListener('popstate', () => { if (isSpending(location.href)) loadSpending(location.href, false); });
    }

    initScope(document);
  });
})();
