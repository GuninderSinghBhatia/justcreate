/** Images smaller than this (rendered, CSS px) get no button: icons, avatars, spacers. */
const MIN_SIZE = 150;
const INSET = 8;

/** The image under a point, also when the site lays a transparent element over it. */
function imageAt(target: EventTarget | null, x: number, y: number): HTMLImageElement | null {
  if (target instanceof HTMLImageElement) return target;
  for (const el of document.elementsFromPoint(x, y).slice(0, 6)) {
    if (el instanceof HTMLImageElement) return el;
  }
  return null;
}

function big(img: HTMLImageElement) {
  const r = img.getBoundingClientRect();
  return r.width >= MIN_SIZE && r.height >= MIN_SIZE && Boolean(img.currentSrc || img.src);
}

/**
 * A "Save" button over the top-right corner of the image under the pointer. It lives in a closed
 * shadow root on <html>, outside the page's links and click handlers, and only acts on real clicks.
 */
export function installHoverButton(onSave: (img: HTMLImageElement) => void) {
  const host = document.createElement('justcreate-hover');
  host.style.cssText = 'all: initial; position: fixed; top: 0; left: 0; z-index: 2147483647;';
  const root = host.attachShadow({ mode: 'closed' });
  root.innerHTML = `
    <style>
      button {
        position: fixed; display: none; align-items: center; gap: 6px;
        padding: 6px 10px; border: 0; border-radius: 999px; cursor: pointer;
        background: rgba(17, 17, 17, 0.88); color: #fff; box-shadow: 0 2px 8px rgba(0,0,0,0.25);
        font: 600 12px/1 system-ui, -apple-system, 'Segoe UI', sans-serif; letter-spacing: 0.01em;
      }
      button:hover { background: #000; }
      button:focus-visible { outline: 2px solid #fff; outline-offset: 2px; }
      button[data-shown] { display: inline-flex; }
      svg { width: 12px; height: 12px; }
    </style>
    <button type="button" aria-label="Save image to JustCreate">
      <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <path d="M8 2v9M4 7l4 4 4-4M3 14h10" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
      <span>Save</span>
    </button>`;
  const button = root.querySelector('button')!;
  const label = root.querySelector('span')!;

  let enabled = false;
  let current: HTMLImageElement | null = null;
  let frame = 0;
  let last: { target: EventTarget | null; x: number; y: number } | null = null;

  const hide = () => {
    current = null;
    button.removeAttribute('data-shown');
  };

  const place = (img: HTMLImageElement) => {
    const r = img.getBoundingClientRect();
    button.setAttribute('data-shown', '');
    const width = button.offsetWidth;
    const left = Math.min(Math.max(r.right - width - INSET, r.left + INSET), innerWidth - width - INSET);
    const top = Math.min(Math.max(r.top + INSET, INSET), innerHeight - button.offsetHeight - INSET);
    button.style.left = `${left}px`;
    button.style.top = `${top}px`;
  };

  const update = () => {
    frame = 0;
    if (!enabled || !last) return;
    const { target, x, y } = last;
    if (target === host) return; // over the button itself
    const img = imageAt(target, x, y);
    if (img && big(img)) {
      if (img !== current) label.textContent = 'Save';
      current = img;
      place(img);
    } else {
      hide();
    }
  };

  document.addEventListener(
    'mousemove',
    (e) => {
      last = { target: e.target, x: e.clientX, y: e.clientY };
      frame ||= requestAnimationFrame(update);
    },
    { capture: true, passive: true },
  );
  addEventListener('scroll', hide, { capture: true, passive: true });
  addEventListener('blur', hide);

  for (const type of ['mousedown', 'mouseup', 'pointerdown', 'pointerup']) {
    button.addEventListener(type, (e) => e.stopPropagation());
  }
  button.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (!e.isTrusted || !current) return; // a page script can't press it for the user
    label.textContent = 'Saving…';
    onSave(current);
  });

  return {
    setEnabled(on: boolean) {
      enabled = on;
      if (on && !host.isConnected) document.documentElement.append(host);
      if (!on) hide();
    },
  };
}
