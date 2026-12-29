// Small progressive enhancements. Every page still works with JavaScript turned off.
(function () {
  'use strict';
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;

  // 1. Confirm-first forms, then double-submit protection. The button isn't disabled (a disabled button's
  //    name/value is left out of the form data); a second submit is simply ignored.
  document.querySelectorAll('form[data-confirm]').forEach((f) =>
    f.addEventListener('submit', (e) => { if (!window.confirm(f.dataset.confirm)) e.preventDefault(); }));
  document.querySelectorAll('form[data-once]').forEach((form) => {
    form.addEventListener('submit', (e) => {
      if (e.defaultPrevented) return;
      if (form.dataset.sent) { e.preventDefault(); return; }
      form.dataset.sent = '1';
      const btn = e.submitter || form.querySelector('[type=submit]');
      if (btn) { btn.setAttribute('aria-busy', 'true'); btn.classList.add('busy'); btn.innerHTML = '<span class="spin" aria-hidden="true"></span> Please wait…'; }
      setTimeout(() => { delete form.dataset.sent; }, 8000);   // in case the page didn't change (e.g. a download)
    });
  });

  // Quick-amount chips fill the amount box of their own form.
  document.querySelectorAll('[data-amount]').forEach((chip) => chip.addEventListener('click', (e) => {
    e.preventDefault();
    const input = chip.closest('form')?.querySelector('[name=amount]');
    if (input) { input.value = chip.dataset.amount; input.focus(); }
  }));

  // 2. Show / hide balance (remembered on this device).
  const toggle = document.getElementById('toggle-balance');
  if (toggle) {
    const amount = document.getElementById('balance-amount');
    const real = amount.cloneNode(true); // keep the markup (small kobo digits), not just the text
    const apply = (hidden) => {
      if (hidden) amount.textContent = '₦ ••••••';
      else amount.replaceChildren(...real.cloneNode(true).childNodes);
      toggle.setAttribute('aria-pressed', String(hidden));
      toggle.setAttribute('aria-label', hidden ? 'Show balance' : 'Hide balance');
    };
    let hidden = false;
    try { hidden = localStorage.getItem('corra.hide') === '1'; } catch (e) { /* storage blocked */ }
    apply(hidden);
    toggle.addEventListener('click', () => { hidden = !hidden; apply(hidden); try { localStorage.setItem('corra.hide', hidden ? '1' : '0'); } catch (e) { /* ignore */ } });
  }

  // 3. Copy buttons.
  document.querySelectorAll('[data-copy]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(btn.dataset.copy); btn.dataset.label = btn.innerHTML; btn.innerHTML = 'Copied'; setTimeout(() => { btn.innerHTML = btn.dataset.label; }, 1500); }
      catch (e) { window.prompt('Copy this:', btn.dataset.copy); }
    });
  });

  // 4. Live account-name check on the transfer form (the server checks again on submit).
  const form = document.getElementById('transfer-form');
  if (form) {
    const bank = form.querySelector('[name=bank_code]');
    const acct = form.querySelector('[name=account_number]');
    const out = document.getElementById('name-result');
    let seq = 0;
    const tick = '<svg width="18" height="18" viewBox="0 0 256 256" aria-hidden="true"><path fill="currentColor" d="M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm45.66,85.66-56,56a8,8,0,0,1-11.32,0l-24-24a8,8,0,0,1,11.32-11.32L112,148.69l50.34-50.35a8,8,0,0,1,11.32,11.32Z"/></svg>';
    const check = async () => {
      out.innerHTML = '';
      if (!bank.value || !/^\d{10}$/.test(acct.value)) return;
      const mine = ++seq;
      out.innerHTML = '<span class="help"><span class="spin" aria-hidden="true"></span> Checking account name…</span>';
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 12000);
      try {
        const res = await fetch('/api/name-enquiry', {
          method: 'POST', signal: ctrl.signal,
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
          body: JSON.stringify({ bank_code: bank.value, account_number: acct.value }),
        });
        const data = await res.json();
        if (mine !== seq) return;                       // user kept typing; ignore stale answers
        out.innerHTML = res.ok
          ? `<div class="verified">${tick}<b>${data.account_name.replace(/[<>&]/g, '')}</b></div>`
          : `<div class="err" role="alert">${(data.error?.message || 'Couldn’t check this account.').replace(/[<>&]/g, '')}</div>`;
      } catch (e) {
        if (mine === seq) out.innerHTML = '<div class="err" role="alert">Couldn’t reach the bank. You can still continue; we check again before sending.</div>';
      } finally { clearTimeout(timer); }
    };
    bank.addEventListener('change', check);
    acct.addEventListener('input', () => { acct.value = acct.value.replace(/\D/g, '').slice(0, 10); check(); });
    check();
  }

  // 5. Offline banner.
  const banner = document.getElementById('offline');
  const sync = () => { if (banner) banner.hidden = navigator.onLine; };
  window.addEventListener('online', sync); window.addEventListener('offline', sync); sync();
})();

// Print buttons and confirm-before-submit forms (kept out of inline handlers so the CSP can block inline script).
document.querySelectorAll("[data-print]").forEach((b) => b.addEventListener("click", () => window.print()));
document.querySelectorAll("[data-back]").forEach((a) =>
  a.addEventListener("click", (e) => { if (history.length > 1) { e.preventDefault(); history.back(); } }));

// Opening animation: tap to skip, and remove it from the page when it finishes so it never blocks clicks.
(() => {
  const splash = document.querySelector("[data-splash]");
  if (!splash) return;
  const done = () => splash.classList.add("done");
  splash.addEventListener("animationend", (e) => { if (e.target === splash) done(); });
  setTimeout(done, 3600); // safety net if animations are throttled (background tab); the intro can't be skipped by tapping
})();

// "See all" links that open a collapsed list on the same page.
document.querySelectorAll("[data-reveal]").forEach((a) => a.addEventListener("click", (e) => {
  const target = document.getElementById(a.dataset.reveal);
  if (!target) return;
  e.preventDefault(); target.open = !target.open; a.textContent = target.open ? "Hide" : "See all";
}));

// Services: filter the tiles as you type (the form still works without JavaScript).
(() => {
  const form = document.querySelector("form[data-filter]");
  if (!form) return;
  const input = form.querySelector("input"), root = document.getElementById(form.dataset.filter), none = document.getElementById("no-match");
  input.addEventListener("input", () => {
    const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
    let shown = 0;
    root.querySelectorAll("[data-group]").forEach((group) => {
      let inGroup = 0;
      group.querySelectorAll("[data-words]").forEach((tile) => {
        const ok = words.every((w) => tile.dataset.words.includes(w));
        tile.hidden = !ok; if (ok) inGroup++;
      });
      group.hidden = inGroup === 0; shown += inGroup;
    });
    if (none) none.hidden = shown > 0;
  });
  form.addEventListener("submit", (e) => e.preventDefault());
})();

// Share an invite: the phone's share sheet where there is one, otherwise copy the link.
document.querySelectorAll("[data-share]").forEach((btn) => btn.addEventListener("click", async () => {
  const data = { title: "Join me on Corra", text: btn.dataset.shareText, url: btn.dataset.share };
  try {
    if (navigator.share) { await navigator.share(data); return; }
    await navigator.clipboard.writeText(`${data.text} ${data.url}`);
    const old = btn.innerHTML; btn.textContent = "Link copied"; setTimeout(() => { btn.innerHTML = old; }, 1600);
  } catch (e) { /* the person closed the share sheet */ }
}));

// Animated tab bar. Tapping a tab plays that icon's little animation straight away, and remembers which tab you
// came from. The next page then slides the coral pill from the old tab to the new one and plays the animation again,
// so the motion carries across the page load. Nothing plays for people who ask their device for reduced motion.
(() => {
  const bar = document.querySelector("[data-tabs]");
  if (!bar || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const spring = "cubic-bezier(.34,1.56,.64,1)", ease = "cubic-bezier(.2,.8,.2,1)";
  const q = (a, s) => a.querySelector(s);
  const play = {
    home: (a) => {
      q(a, ".roof").animate([{ transform: "translateY(-7px)", opacity: 0 }, { transform: "translateY(1px)", opacity: 1, offset: 0.6 }, { transform: "none" }], { duration: 520, easing: ease });
      q(a, ".body").animate([{ transform: "none" }, { transform: "scale(1.08,.86)", offset: 0.55 }, { transform: "scale(.96,1.06)", offset: 0.8 }, { transform: "none" }], { duration: 560, easing: ease });
      q(a, ".door").animate([{ transform: "scaleY(0)", transformOrigin: "50% 100%" }, { transform: "scaleY(1)", transformOrigin: "50% 100%" }], { duration: 380, delay: 200, easing: spring, fill: "backwards" });
    },
    pay: (a) => {
      const swap = (dx) => [{ transform: "none" }, { transform: `translateX(${dx}px)`, opacity: 0, offset: 0.4 }, { transform: `translateX(${-dx}px)`, opacity: 0, offset: 0.41 }, { transform: "none", opacity: 1 }];
      q(a, ".a1").animate(swap(5), { duration: 560, easing: ease });
      q(a, ".a2").animate(swap(-5), { duration: 560, delay: 90, easing: ease });
    },
    card: (a) => {
      q(a, ".flip").animate([{ transform: "perspective(60px) rotateY(0deg)" }, { transform: "perspective(60px) rotateY(180deg) scale(1.1)", offset: 0.5 }, { transform: "perspective(60px) rotateY(360deg)" }], { duration: 650, easing: ease });
      q(a, ".chip").animate([{ opacity: 1 }, { opacity: 0, offset: 0.3 }, { opacity: 0, offset: 0.7 }, { opacity: 1 }], { duration: 650 });
    },
    save: (a) => {
      q(a, ".coin").animate([{ transform: "translateY(-8px)", opacity: 0 }, { transform: "translateY(-2px)", opacity: 1, offset: 0.3 }, { transform: "translateY(6px)", opacity: 1, offset: 0.55 }, { transform: "translateY(7px) scale(.3)", opacity: 0 }], { duration: 620, easing: "ease-in" });
      q(a, ".pig").animate([{ transform: "none" }, { transform: "none", offset: 0.5 }, { transform: "rotate(-10deg) translateY(1px)", offset: 0.65 }, { transform: "rotate(7deg)", offset: 0.82 }, { transform: "none" }], { duration: 720, easing: ease });
    },
    me: (a) => {
      q(a, ".head").animate([{ transform: "none" }, { transform: "translateY(-5px) scale(1.15)", offset: 0.45 }, { transform: "translateY(1px)", offset: 0.75 }, { transform: "none" }], { duration: 560, easing: ease });
      q(a, ".sh").animate([{ transform: "none" }, { transform: "scale(1.12,.8)", transformOrigin: "50% 100%", offset: 0.45 }, { transform: "none" }], { duration: 560, easing: ease });
    },
  };
  const animate = (a) => {
    try {
      play[a.dataset.k](a);
      q(a, "svg").animate([{ transform: "none" }, { transform: "translateY(-3px)", offset: 0.4 }, { transform: "none" }], { duration: 420, easing: ease });
    } catch (e) { /* an old browser without the Web Animations API: the tab still works */ }
  };
  const pill = q(bar, ".tab-pill");
  const active = Number(bar.dataset.active);
  const links = [...bar.querySelectorAll("a[data-k]")];

  links.forEach((a) => a.addEventListener("click", () => {
    animate(a);
    try { sessionStorage.setItem("corra-tab", JSON.stringify({ from: active, to: Number(a.dataset.i), at: Date.now() })); } catch (e) { /* private mode */ }
  }));

  // Arrived here by tapping a tab? Slide the pill over from where we came from, and finish the animation.
  let came = null;
  try { came = JSON.parse(sessionStorage.getItem("corra-tab") || "null"); sessionStorage.removeItem("corra-tab"); } catch (e) { /* ignore */ }
  if (came && came.to === active && Date.now() - came.at < 4000) {
    pill.style.setProperty("--i", came.from);
    pill.getBoundingClientRect();                     // let the browser draw it at the old tab first
    pill.classList.add("glide");
    pill.style.setProperty("--i", active);
    animate(links[active]);
  } else {
    requestAnimationFrame(() => pill.classList.add("glide"));
  }
})();
