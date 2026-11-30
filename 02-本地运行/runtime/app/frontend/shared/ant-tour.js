/* Ant Design 5.x style interactive Tour (spotlight popover walkthrough) */

let activeCleanup = null;

export function closeAntTour() {
  if (typeof activeCleanup === 'function') {
    activeCleanup();
    activeCleanup = null;
  }
}

function isVisibleElement(el) {
  if (!el || !el.isConnected) return false;
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 4 && rect.height > 4;
}

function resolveTarget(target) {
  if (!target) return null;
  if (typeof target === 'function') {
    const el = target();
    return isVisibleElement(el) ? el : null;
  }
  const selectors = String(target).split(',').map((s) => s.trim()).filter(Boolean);
  for (const sel of selectors) {
    const nodes = document.querySelectorAll(sel);
    for (const node of nodes) {
      if (isVisibleElement(node)) return node;
    }
  }
  return null;
}

export function startAntTour({ storageKey = null, steps = [], force = false } = {}) {
  if (!force && storageKey) {
    try {
      if (localStorage.getItem(storageKey) === 'done') return false;
    } catch { /* ignore storage restrictions */ }
  }
  closeAntTour();
  if (!Array.isArray(steps) || !steps.length) return false;

  const markDone = () => {
    if (!storageKey) return;
    try { localStorage.setItem(storageKey, 'done'); } catch { /* ignore */ }
  };

  let index = 0;
  const root = document.createElement('div');
  root.className = 'ant-tour-root';
  root.setAttribute('role', 'dialog');
  root.setAttribute('aria-modal', 'true');
  root.innerHTML = `
    <svg class="ant-tour-mask" aria-hidden="true">
      <defs>
        <mask id="ant-tour-cutout-mask">
          <rect x="0" y="0" width="100%" height="100%" fill="white"></rect>
          <rect class="ant-tour-cutout" x="0" y="0" width="0" height="0" rx="8" ry="8" fill="black"></rect>
        </mask>
      </defs>
      <rect x="0" y="0" width="100%" height="100%" fill="rgba(0,0,0,0.38)" mask="url(#ant-tour-cutout-mask)"></rect>
    </svg>
    <div class="ant-tour-spotlight" aria-hidden="true"></div>
    <div class="ant-tour-popover">
      <div class="ant-tour-head">
        <strong class="ant-tour-title"></strong>
        <button type="button" class="ant-tour-close" aria-label="关闭引导">✕</button>
      </div>
      <p class="ant-tour-desc"></p>
      <div class="ant-tour-foot">
        <div class="ant-tour-dots"></div>
        <div class="ant-tour-actions">
          <button type="button" class="ant-tour-skip">跳过</button>
          <button type="button" class="hs-button ant-tour-prev" hidden>上一步</button>
          <button type="button" class="hs-button primary ant-tour-next">下一步</button>
        </div>
      </div>
    </div>
  `;
  document.body.append(root);

  const cutout = root.querySelector('.ant-tour-cutout');
  const spotlight = root.querySelector('.ant-tour-spotlight');
  const popover = root.querySelector('.ant-tour-popover');
  const titleNode = root.querySelector('.ant-tour-title');
  const descNode = root.querySelector('.ant-tour-desc');
  const dotsNode = root.querySelector('.ant-tour-dots');
  const prevBtn = root.querySelector('.ant-tour-prev');
  const nextBtn = root.querySelector('.ant-tour-next');
  const skipBtn = root.querySelector('.ant-tour-skip');
  const closeBtn = root.querySelector('.ant-tour-close');
  const maskSvg = root.querySelector('.ant-tour-mask');

  let activeTarget = null;
  let validSteps = [];

  function collectValidSteps() {
    validSteps = steps.filter((step) => Boolean(step.beforeShow) || Boolean(resolveTarget(step.target)));
  }

  function positionPopover() {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const pad = 6;
    if (activeTarget && isVisibleElement(activeTarget)) {
      const r = activeTarget.getBoundingClientRect();
      const x = r.left - pad;
      const y = r.top - pad;
      const w = Math.max(0, r.width + pad * 2);
      const h = Math.max(0, r.height + pad * 2);
      cutout.setAttribute('x', String(x));
      cutout.setAttribute('y', String(y));
      cutout.setAttribute('width', String(w));
      cutout.setAttribute('height', String(h));
      spotlight.style.display = 'block';
      spotlight.style.left = `${x}px`;
      spotlight.style.top = `${y}px`;
      spotlight.style.width = `${w}px`;
      spotlight.style.height = `${h}px`;

      const popRect = popover.getBoundingClientRect();
      const popW = popRect.width || 288;
      const popH = popRect.height || 148;
      let left = r.left + r.width / 2 - popW / 2;
      left = Math.max(12, Math.min(vw - popW - 12, left));
      const spaceBelow = vh - (y + h);
      let top = spaceBelow >= popH + 18
        ? y + h + 12
        : y - popH - 12;
      top = Math.max(12, Math.min(vh - popH - 12, top));
      popover.style.left = `${Math.round(left)}px`;
      popover.style.top = `${Math.round(top)}px`;
    } else {
      cutout.setAttribute('width', '0');
      cutout.setAttribute('height', '0');
      spotlight.style.display = 'none';
      const popRect = popover.getBoundingClientRect();
      popover.style.left = `${Math.round((vw - (popRect.width || 288)) / 2)}px`;
      popover.style.top = `${Math.round((vh - (popRect.height || 148)) / 2)}px`;
    }
  }

  function renderStep() {
    const step = validSteps[index];
    if (!step) {
      finish();
      return;
    }
    if (typeof step.beforeShow === 'function') {
      try { step.beforeShow(); } catch { /* ignore */ }
    }
    activeTarget = resolveTarget(step.target);
    if (!activeTarget && index < validSteps.length - 1) {
      index += 1;
      renderStep();
      return;
    }
    if (activeTarget) {
      const tr = activeTarget.getBoundingClientRect();
      if (tr.top < 72 || tr.bottom > window.innerHeight - 24) {
        activeTarget.scrollIntoView({ behavior: 'auto', block: 'center', inline: 'nearest' });
      }
    }
    titleNode.textContent = step.title || '';
    descNode.textContent = step.description || '';
    dotsNode.innerHTML = validSteps.map((_, i) => `<span class="${i === index ? 'is-active' : ''}"></span>`).join('');
    prevBtn.hidden = index === 0;
    const isLast = index >= validSteps.length - 1;
    nextBtn.textContent = isLast ? '开始使用' : '下一步';
    skipBtn.hidden = isLast;
    window.requestAnimationFrame(positionPopover);
    window.setTimeout(positionPopover, 260);
  }

  function finish() {
    markDone();
    closeAntTour();
  }

  const onKeyDown = (event) => {
    if (event.key === 'Escape') finish();
    else if (event.key === 'ArrowRight') {
      if (index < validSteps.length - 1) { index += 1; renderStep(); } else finish();
    } else if (event.key === 'ArrowLeft' && index > 0) {
      index -= 1; renderStep();
    }
  };
  const onViewportChange = () => positionPopover();

  prevBtn.addEventListener('click', () => { if (index > 0) { index -= 1; renderStep(); } });
  nextBtn.addEventListener('click', () => {
    if (index < validSteps.length - 1) { index += 1; renderStep(); }
    else finish();
  });
  skipBtn.addEventListener('click', finish);
  closeBtn.addEventListener('click', finish);
  maskSvg.addEventListener('click', finish);
  window.addEventListener('resize', onViewportChange);
  window.addEventListener('scroll', onViewportChange, true);
  document.addEventListener('keydown', onKeyDown);

  activeCleanup = () => {
    window.removeEventListener('resize', onViewportChange);
    window.removeEventListener('scroll', onViewportChange, true);
    document.removeEventListener('keydown', onKeyDown);
    root.remove();
  };

  collectValidSteps();
  if (!validSteps.length) {
    closeAntTour();
    return false;
  }
  renderStep();
  return true;
}
