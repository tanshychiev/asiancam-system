/* Same-origin internal tabs. Each frame retains its own form and scroll state. */
(() => {
  'use strict';
  const original = document.getElementById('ac-original-page');
  const bar = document.getElementById('ac-tabs');
  const panels = document.getElementById('ac-tab-panels');
  if (!original || !bar || !panels) return;
  const embedded = window.self !== window.top;
  const company = original.dataset.company || '';
  const globalPage = url => /^\/(?:companies|login|logout|admin)(?:\/|$)/.test(url.pathname);
  const isOutput = url => /(?:^|[\/_-])(?:sample|export|print|download)(?:[\/_-]|$)/i.test(url.pathname) || url.searchParams.has('sample');
  const cleanTitle = value => (value || '').trim().replace(/\s+/g, ' ').slice(0, 80) || 'AsianCam';
  const label = (link) => cleanTitle(link.getAttribute('aria-label') || link.textContent || link.title);
  const ordinaryClick = event => event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
  function closeMenus(){
    document.querySelectorAll('.main-navbar .nav-item.open').forEach(item => {
      item.classList.remove('open');
      item.querySelector('.js-menu-toggle')?.setAttribute('aria-expanded','false');
    });
  }
  if (embedded) {
    let host;
    try { host = window.parent.AsianCamTabs; } catch (_) { return; }
    if (!host) { document.documentElement.classList.remove('ac-embedded'); return; }
    if (!host.checkCompany(company)) return;
    // If login expired, the outer frame will navigate to login on frame load.
    document.addEventListener('click', event => {
      const a = event.target.closest('a[href]');
      if (!a || !ordinaryClick(event) || event.defaultPrevented || a.hasAttribute('download')) return;
      const url = new URL(a.href, location.href);
      if (url.origin !== location.origin) return;
      if (globalPage(url)) { event.preventDefault(); host.navigateGlobal(url.href); return; }
      if (isOutput(url) || a.target !== '_blank') return;
      event.preventDefault(); host.open(url.href, label(a));
    }, true);
    // Protect against accidentally submitting a form from a different selected company.
    document.addEventListener('submit', event => {
      const form = event.target;
      if (!host.checkCompany(company)) { event.preventDefault(); return; }
      if ((form.method || '').toLowerCase() !== 'post') return;
      const url = new URL(form.action, location.href);
      if (url.origin !== location.origin) return;
      if (globalPage(url)) { form.target = '_top'; return; }
      if (!form.querySelector('[name="ac_tab_company"]')) {
        const marker = document.createElement('input');
        marker.type = 'hidden'; marker.name = 'ac_tab_company'; marker.value = company;
        form.append(marker);
      }
    }, true);
    return;
  }
  const tabs = new Map();
  const startKey = location.href;
  let active = startKey;
  let serial = 0;
  function fit(){
    const available = Math.max(240, window.innerHeight - panels.getBoundingClientRect().top - 4);
    tabs.forEach(tab => { if (tab.frame) tab.frame.style.height = `${available}px`; });
  }
  function activate(key){
    if (!tabs.has(key)) return;
    active = key;
    tabs.forEach((tab, k) => {
      const selected = k === key;
      tab.wrapper.classList.toggle('active', selected);
      tab.button.setAttribute('aria-selected', String(selected));
      if (tab.frame) tab.frame.hidden = !selected;
    });
    original.hidden = key !== startKey;
    panels.hidden = key === startKey;
    fit();
  }
  function addTab(key, name, frame){
    const wrapper = document.createElement('div'); wrapper.className='ac-tab';
    const button = document.createElement('button'); button.type='button'; button.setAttribute('role','tab'); button.textContent=name; button.title=name;
    button.addEventListener('click', () => activate(key)); wrapper.append(button);
    if(frame){
      const close = document.createElement('button'); close.type='button'; close.className='ac-tab-close'; close.textContent='×'; close.setAttribute('aria-label',`Close ${name}`);
      close.addEventListener('click', () => {
        if (!window.confirm('Close this tab? Unsaved changes in this tab will be lost.')) return;
        wrapper.remove(); frame.remove(); tabs.delete(key);
        if(active===key) activate([...tabs.keys()].pop() || startKey);
        bar.hidden = tabs.size === 1;
      }); wrapper.append(close);
    }
    bar.append(wrapper); tabs.set(key,{wrapper,button,frame});
  }
  function navigateGlobal(href){
    if(tabs.size>1 && !window.confirm('Leave this workspace? All open internal tabs and unsaved changes will be closed.')) return;
    location.assign(href);
  }
  function checkCompany(value){
    if(value === company) return true;
    alert('The selected company has changed. AsianCam will reload to prevent entries in the wrong company.');
    location.reload(); return false;
  }
  function open(href,name){
    const url = new URL(href, location.href);
    if(url.origin!==location.origin || isOutput(url)) return;
    if(globalPage(url)) { navigateGlobal(url.href); return; }
    closeMenus();
    if(tabs.has(url.href)){ activate(url.href); return; }
    const frame = document.createElement('iframe'); frame.className='ac-tab-frame'; frame.name=`ac-work-${++serial}`;
    frame.title=cleanTitle(name); frame.hidden=true;
    frame.addEventListener('load', () => {
      try {
        const loc = new URL(frame.contentWindow.location.href);
        if(loc.origin !== location.origin || loc.href === 'about:blank') return;
        if(/^\/login(?:\/|$)/.test(loc.pathname)){ location.assign(loc.href); return; }
        const current = frame.contentDocument.getElementById('ac-original-page');
        if(current && !checkCompany(current.dataset.company || '')) return;
        const text = cleanTitle(frame.contentDocument.title || name);
        const tab=tabs.get(url.href);
        if(tab){ tab.button.textContent=text; tab.button.title=text; frame.title=text; }
      } catch (_) { /* Keep native browser protections intact. */ }
    });
    addTab(url.href, cleanTitle(name), frame);
    frame.src=url.href; panels.append(frame); bar.hidden=false; activate(url.href);
  }
  addTab(startKey, cleanTitle(document.title), null);
  window.AsianCamTabs = {open, navigateGlobal, checkCompany};
  document.addEventListener('click', event => {
    const a = event.target.closest('a[href]');
    if (!a || !ordinaryClick(event) || event.defaultPrevented || a.hasAttribute('download')) return;
    const url = new URL(a.href,location.href);
    if(url.origin!==location.origin || isOutput(url)) return;
    if(globalPage(url)){ event.preventDefault(); navigateGlobal(url.href); return; }
    if(a.target !== '_blank') return;
    event.preventDefault(); open(url.href,label(a));
  }, true);
  const logout = document.querySelector('.nav-logout-form');
  logout?.addEventListener('submit',event=>{if(tabs.size>1 && !confirm('Log out and close all open tabs?')) event.preventDefault();});
  window.addEventListener('resize',fit);
})();
