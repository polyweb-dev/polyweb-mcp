/**
 * Pure DOM visibility, modal-layer, and rectangle geometry helpers for Bombadil
 * extractors. Everything here operates strictly on the passed `Document` and
 * `Window` without side effects or Node.js dependencies.
 */

export const DESKTOP_MIN_WIDTH_PX = 1024;
export const OVERFLOW_TOLERANCE_PX = 1;
export const CLIP_TOLERANCE_PX = 4;

const OPEN_MODAL_SELECTOR =
  '[role="dialog"][aria-modal="true"]:not([data-closed]), [data-slot="dialog-content"]:not([data-closed])';

const FLOATING_LAYER_SELECTOR = [
  '[role="dialog"]',
  '[role="menu"]',
  '[role="listbox"]',
  '[role="tooltip"]',
  '[data-slot="dialog-content"]',
  '[data-slot="dialog-overlay"]',
  '[data-slot="popover-content"]',
  '[data-base-ui-portal]',
].join(", ");

export function isElementVisible(win: Window, element: Element): boolean {
  if (element.hasAttribute("hidden")) return false;
  if (element.closest('[hidden], [inert], [aria-hidden="true"]')) return false;
  const style = win.getComputedStyle(element);
  if (style.display === "none" || style.visibility === "hidden") return false;
  if (Number.parseFloat(style.opacity || "1") <= 0.01) return false;
  const rect = element.getBoundingClientRect();
  if (rect.width < 1 || rect.height < 1) return false;
  return !isScreenReaderOnly(rect, style);
}

export function isScreenReaderOnly(rect: DOMRect, style: CSSStyleDeclaration): boolean {
  if (rect.width <= 1 && rect.height <= 1 && style.overflow === "hidden") {
    return true;
  }
  return style.clip === "rect(0px, 0px, 0px, 0px)" || style.clipPath === "inset(50%)";
}

export function isRectInViewport(win: Window, rect: DOMRect): boolean {
  return (
    rect.bottom > 0 &&
    rect.top < win.innerHeight &&
    rect.right > 0 &&
    rect.left < win.innerWidth
  );
}

export function rectsOverlap(a: DOMRect, b: DOMRect, tolerancePx = 1): boolean {
  return (
    a.left < b.right - tolerancePx &&
    a.right > b.left + tolerancePx &&
    a.top < b.bottom - tolerancePx &&
    a.bottom > b.top + tolerancePx
  );
}

export function getOpenModalDialogs(doc: Document, win: Window): Element[] {
  const result: Element[] = [];
  for (const el of doc.querySelectorAll(OPEN_MODAL_SELECTOR)) {
    if (isElementVisible(win, el)) {
      result.push(el);
    }
  }
  return result;
}

export function getInspectionRoot(doc: Document, win: Window): Element | null {
  const modals = getOpenModalDialogs(doc, win);
  if (modals.length > 0) {
    return modals[modals.length - 1] ?? null;
  }
  return doc.body;
}

export function isFloatingSurfaceElement(element: Element): boolean {
  return element.closest(FLOATING_LAYER_SELECTOR) !== null;
}

export function hasHorizontalScrollAncestor(win: Window, element: Element): boolean {
  let parent = element.parentElement;
  while (parent && parent !== element.ownerDocument.documentElement) {
    const style = win.getComputedStyle(parent);
    const scrollable = style.overflowX === "auto" || style.overflowX === "scroll";
    if (scrollable && parent.scrollWidth > parent.clientWidth + 1) {
      return true;
    }
    parent = parent.parentElement;
  }
  return false;
}

export function findClippingAncestor(
  win: Window,
  element: Element,
  rect: DOMRect,
): string | null {
  let parent = element.parentElement;
  while (parent && parent !== element.ownerDocument.documentElement) {
    const style = win.getComputedStyle(parent);
    if (isClippingStyle(style.overflowX) && isHorizontallyClipped(parent, rect)) {
      return describeElement(parent);
    }
    parent = parent.parentElement;
  }
  return null;
}

function isClippingStyle(overflow: string): boolean {
  return overflow === "hidden" || overflow === "clip";
}

function isHorizontallyClipped(ancestor: Element, childRect: DOMRect): boolean {
  const ancestorRect = ancestor.getBoundingClientRect();
  if (ancestorRect.width < 1 || ancestorRect.height < 1) return false;
  return (
    childRect.left < ancestorRect.left - CLIP_TOLERANCE_PX ||
    childRect.right > ancestorRect.right + CLIP_TOLERANCE_PX
  );
}

export function describeElement(element: Element): string {
  const tag = element.tagName.toLowerCase();
  const id = element.id ? `#${element.id}` : "";
  const label = (element.getAttribute("aria-label") ?? element.textContent ?? "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 40);
  return label ? `${tag}${id}("${label}")` : `${tag}${id}`;
}
