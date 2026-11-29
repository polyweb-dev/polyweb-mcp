/**
 * Pure, false-positive-guarded DOM extraction helpers for Polyweb's Bombadil
 * specification. All return values are compact JSON-serializable primitives or
 * plain objects so Bombadil can snapshot them on every state transition.
 */

import {
  DESKTOP_MIN_WIDTH_PX,
  OVERFLOW_TOLERANCE_PX,
  describeElement,
  findClippingAncestor,
  getInspectionRoot,
  getOpenModalDialogs,
  hasHorizontalScrollAncestor,
  isElementVisible,
  isFloatingSurfaceElement,
  isRectInViewport,
  rectsOverlap,
} from "./domGeometry.ts";

export type ClippedControl = {
  control: string;
  reason: string;
};

export type ChromeArtifact = {
  pattern: string;
  snippet: string;
};

export type WaterfallOverlap = {
  row: string;
  detail: string;
};

export type ModalHealth = {
  openDialogs: number;
  visibleBackdrops: number;
  bodyBlockedWhenClosed: boolean;
  mainInertWhenClosed: boolean;
};

const MAX_FINDINGS = 10;

const INTERACTIVE_CONTROL_SELECTOR = [
  "button:not(:disabled)",
  "a[href]",
  'input:not([type="hidden"]):not(:disabled)',
  "select:not(:disabled)",
  "textarea:not(:disabled)",
  '[role="button"]',
  '[role="tab"]',
].join(", ");

const SKIP_TEXT_ANCESTOR_SELECTOR =
  "pre, code, script, style, noscript, template, textarea, input, svg";

const CHROME_ARTIFACT_PATTERNS: ReadonlyArray<{ name: string; regex: RegExp }> = [
  { name: "undefined", regex: /\bundefined\b/ },
  { name: "NaN", regex: /\bNaN\b/ },
  { name: "[object Object]", regex: /\[object Object\]/ },
  { name: "PythonException", regex: /\b(?:RuntimeError|ValueError|TypeError|KeyError|AttributeError)\b/ },
  { name: "PythonTraceback", regex: /Traceback \(most recent call last\)|^\s*Traceback:/m },
];

const ALERT_LEAK_REGEX =
  /\b(?:RuntimeError|ValueError|TypeError|KeyError|AttributeError)\b|Traceback \(most recent call last\)|\[object Object\]|\bundefined\b/;

const LOADING_STATUS_REGEX =
  /\b(?:loading|restoring|signing in|saving|syncing|searching|fetching|wait while)\b/i;

const EXTERNAL_OAUTH_WAIT_TEXT = "Waiting for approval";

/** Counts nested `<main>` or `[role="main"]` landmarks. */
export function nestedMainCount(doc: Document): number {
  return doc.querySelectorAll(
    'main main, [role="main"] main, main [role="main"], [role="main"] [role="main"]',
  ).length;
}

/** Measures horizontal document overflow in whole pixels (0 when none). */
export function horizontalOverflowPx(doc: Document): number {
  const root = doc.documentElement;
  if (!root) return 0;
  return Math.max(0, Math.round(root.scrollWidth - root.clientWidth));
}

/**
 * Detects visible interactive controls clipped by the viewport/ancestors or
 * occluded by unrelated elements on desktop viewports (>= 1024px). When a
 * modal dialog is open, only controls inside that modal are inspected.
 */
export function clippedOrOccludedControls(doc: Document, win: Window): ClippedControl[] {
  if (win.innerWidth < DESKTOP_MIN_WIDTH_PX) return [];
  const root = getInspectionRoot(doc, win);
  if (!root) return [];

  const inModal = root !== doc.body;
  const findings: ClippedControl[] = [];

  for (const el of root.querySelectorAll(INTERACTIVE_CONTROL_SELECTOR)) {
    if (findings.length >= MAX_FINDINGS) break;
    const issue = inspectControl(doc, win, el, inModal);
    if (issue !== null) {
      findings.push({ control: describeElement(el), reason: issue });
    }
  }
  return findings;
}

function inspectControl(
  doc: Document,
  win: Window,
  el: Element,
  inModal: boolean,
): string | null {
  if (!isElementVisible(win, el)) return null;
  const rect = el.getBoundingClientRect();
  if (rect.width < 2 || rect.height < 2 || !isRectInViewport(win, rect)) return null;

  if (!hasHorizontalScrollAncestor(win, el)) {
    if (rect.left < -OVERFLOW_TOLERANCE_PX || rect.right > win.innerWidth + OVERFLOW_TOLERANCE_PX) {
      return `clipped-by-viewport(${Math.round(rect.left)}..${Math.round(rect.right)}/${win.innerWidth})`;
    }
    const clipper = findClippingAncestor(win, el, rect);
    if (clipper !== null) return `clipped-by-ancestor(${clipper})`;
  }

  return checkOcclusion({ doc, win, el, rect, inModal });
}

type OcclusionCheckInput = {
  doc: Document;
  win: Window;
  el: Element;
  rect: DOMRect;
  inModal: boolean;
};

function checkOcclusion({ doc, win, el, rect, inModal }: OcclusionCheckInput): string | null {
  const cx = Math.min(Math.max(rect.left + rect.width / 2, 1), win.innerWidth - 1);
  const cy = Math.min(Math.max(rect.top + rect.height / 2, 1), win.innerHeight - 1);
  if (!pointInsideRect(cx, cy, rect)) return null;

  const hit = doc.elementFromPoint(cx, cy);
  if (isBenignHitTarget(hit, el, inModal)) return null;

  return `occluded-by(${describeElement(hit!)})`;
}

function pointInsideRect(x: number, y: number, rect: DOMRect): boolean {
  return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
}

function isBenignHitTarget(hit: Element | null, el: Element, inModal: boolean): boolean {
  if (!hit || hit === el || el.contains(hit) || hit.contains(el)) return true;
  if (!inModal && isFloatingSurfaceElement(hit)) return true;
  return isToastElement(hit);
}

function isToastElement(element: Element): boolean {
  const fixedAncestor = element.closest(".fixed.bottom-4.right-4");
  return fixedAncestor !== null;
}

/** Finds visible buttons with no accessible name (text, aria-label, labelledby, label, title, alt). */
export function emptyAccessibleButtons(doc: Document, win: Window): string[] {
  if (!doc.body) return [];
  const findings: string[] = [];

  for (const el of doc.body.querySelectorAll('button, [role="button"]')) {
    if (findings.length >= MAX_FINDINGS) break;
    if (!isElementVisible(win, el)) continue;
    if (!hasAccessibleName(doc, el)) {
      findings.push(describeElement(el));
    }
  }
  return findings;
}

function hasAccessibleName(doc: Document, el: Element): boolean {
  if ((el.getAttribute("aria-label") ?? "").trim().length > 0) return true;
  if ((el.getAttribute("title") ?? "").trim().length > 0) return true;
  if (hasNonEmptyText(el)) return true;
  if (hasLabelledByText(doc, el) || hasAssociatedLabelText(doc, el)) return true;
  return el.querySelector("img[alt]:not([alt='']), svg[aria-label], svg title") !== null;
}

function hasNonEmptyText(el: Element | null | undefined): boolean {
  return (el?.textContent ?? "").replace(/\s+/g, " ").trim().length > 0;
}

function hasLabelledByText(doc: Document, el: Element): boolean {
  const ids = (el.getAttribute("aria-labelledby") ?? "").trim().split(/\s+/).filter(Boolean);
  for (const id of ids) {
    if (hasNonEmptyText(doc.getElementById(id))) return true;
  }
  return false;
}

function hasAssociatedLabelText(doc: Document, el: Element): boolean {
  if (el instanceof HTMLElement && "labels" in el) {
    const labels = (el as { labels?: NodeListOf<HTMLLabelElement> | null }).labels;
    if (labels) {
      for (const label of labels) {
        if (hasNonEmptyText(label)) return true;
      }
    }
  }
  if (!el.id) return false;
  return hasForLabelText(doc, el.id);
}

function hasForLabelText(doc: Document, id: string): boolean {
  const css = doc.defaultView?.CSS;
  if (typeof css?.escape === "function") {
    for (const label of doc.querySelectorAll(`label[for="${css.escape(id)}"]`)) {
      if (hasNonEmptyText(label)) return true;
    }
    return false;
  }
  for (const label of doc.querySelectorAll("label[for]")) {
    if (label.getAttribute("for") === id && hasNonEmptyText(label)) return true;
  }
  return false;
}

/**
 * Scans visible UI chrome outside `<pre>` / `<code>` for leaked JS artifacts
 * (`undefined`, `NaN`, `[object Object]`) and bare Python exceptions.
 */
export function rawChromeArtifacts(doc: Document, win: Window): ChromeArtifact[] {
  if (!doc.body) return [];
  const findings: ChromeArtifact[] = [];
  const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);

  let node = walker.nextNode();
  while (node !== null && findings.length < MAX_FINDINGS) {
    const parent = node.parentElement;
    const text = (node.nodeValue ?? "").trim();
    if (parent && text.length > 0 && isInspectableChromeElement(win, parent)) {
      matchChromeArtifact(text, findings);
    }
    node = walker.nextNode();
  }
  return findings;
}

function isInspectableChromeElement(win: Window, el: Element): boolean {
  if (el.closest(SKIP_TEXT_ANCESTOR_SELECTOR) !== null) return false;
  return isElementVisible(win, el);
}

function matchChromeArtifact(text: string, out: ChromeArtifact[]): void {
  for (const { name, regex } of CHROME_ARTIFACT_PATTERNS) {
    if (regex.test(text)) {
      out.push({ pattern: name, snippet: text.slice(0, 80) });
      return;
    }
  }
}

/** Detects active transient loading indicators (`aria-busy`, spinners, loading `role="status"`). */
export function activeLoadingIndicator(doc: Document, win: Window): boolean {
  if (!doc.body) return false;
  if (hasVisibleMatch(doc.body, win, '[aria-busy="true"], [role="progressbar"]')) return true;
  if (hasVisibleSpinner(doc.body, win)) return true;
  return hasVisibleLoadingStatus(doc.body, win);
}

function hasVisibleMatch(root: Element, win: Window, selector: string): boolean {
  for (const el of root.querySelectorAll(selector)) {
    if (isElementVisible(win, el)) return true;
  }
  return false;
}

function hasVisibleSpinner(root: Element, win: Window): boolean {
  for (const el of root.querySelectorAll(".animate-spin")) {
    if (isElementVisible(win, el) && !isExternalOAuthWait(el)) return true;
  }
  return false;
}

function hasVisibleLoadingStatus(root: Element, win: Window): boolean {
  for (const el of root.querySelectorAll('[role="status"]')) {
    if (!isElementVisible(win, el) || isExternalOAuthWait(el)) continue;
    const text = (el.textContent ?? "").trim();
    if (LOADING_STATUS_REGEX.test(text)) return true;
  }
  return false;
}

function isExternalOAuthWait(el: Element): boolean {
  const modal = el.closest('[data-slot="dialog-content"], [role="dialog"]');
  return modal !== null && (modal.textContent ?? "").includes(EXTERNAL_OAUTH_WAIT_TEXT);
}

/**
 * Counts inactive/hidden layers still visibly painted over the viewport, or
 * orphan dialog backdrops rendered without a corresponding open dialog.
 */
export function hiddenPaintedOverlayCount(doc: Document, win: Window): number {
  if (!doc.body) return 0;
  let count = 0;

  for (const el of doc.body.querySelectorAll(
    '[hidden], [aria-hidden="true"][data-slot="dialog-content"]',
  )) {
    if (isPaintedOverlay(win, el)) count += 1;
  }

  const health = modalHealthSnapshot(doc, win);
  if (health.visibleBackdrops > health.openDialogs) {
    count += health.visibleBackdrops - health.openDialogs;
  }
  return count;
}

function isPaintedOverlay(win: Window, el: Element): boolean {
  const style = win.getComputedStyle(el);
  if (style.display === "none" || style.visibility === "hidden") return false;
  if (Number.parseFloat(style.opacity || "1") <= 0.05) return false;
  if (style.position !== "fixed" && style.position !== "absolute") return false;
  if (style.pointerEvents === "none") return false;
  const rect = el.getBoundingClientRect();
  return rect.width >= 100 && rect.height >= 100 && isRectInViewport(win, rect);
}

/** Inspects any open trace `LatencyWaterfall` for label/track/value or tick overlaps. */
export function overlapInWaterfall(doc: Document, win: Window): WaterfallOverlap[] {
  const list = doc.querySelector('ol[aria-label="Trace trajectory"]');
  if (!list || !isElementVisible(win, list)) return [];

  const overlaps: WaterfallOverlap[] = [];
  checkWaterfallRows(win, list, overlaps);
  checkWaterfallRulerTicks(win, list, overlaps);
  return overlaps;
}

function checkWaterfallRows(win: Window, list: Element, out: WaterfallOverlap[]): void {
  let prevRect: DOMRect | null = null;
  for (const item of list.children) {
    if (out.length >= MAX_FINDINGS) return;
    if (!isElementVisible(win, item)) continue;
    const itemRect = item.getBoundingClientRect();
    if (prevRect && prevRect.bottom > itemRect.top + 1) {
      out.push({ row: describeElement(item), detail: "row-vertical-overlap" });
    }
    prevRect = itemRect;
    checkWaterfallRowCells(item, out);
  }
}

function checkWaterfallRowCells(item: Element, out: WaterfallOverlap[]): void {
  const rowContainer = item.firstElementChild?.tagName === "BUTTON" ? item.firstElementChild : item;
  const cells = Array.from(rowContainer.children);
  if (cells.length < 3) return;
  const [label, track, value] = cells;
  if (!label || !track || !value) return;
  const labelRect = label.getBoundingClientRect();
  const trackRect = track.getBoundingClientRect();
  const valueRect = value.getBoundingClientRect();

  if (rectsOverlap(labelRect, trackRect, 1)) {
    out.push({ row: describeElement(label), detail: "label-overlaps-track" });
  }
  if (rectsOverlap(trackRect, valueRect, 1)) {
    out.push({ row: describeElement(label), detail: "track-overlaps-value" });
  }
  if (rectsOverlap(labelRect, valueRect, 1)) {
    out.push({ row: describeElement(label), detail: "label-overlaps-value" });
  }
}

function checkWaterfallRulerTicks(win: Window, list: Element, out: WaterfallOverlap[]): void {
  const rulerRow = list.parentElement?.querySelector(".sticky.top-0");
  if (!rulerRow || !isElementVisible(win, rulerRow)) return;

  const ticks = Array.from(rulerRow.querySelectorAll("span.tnum")).filter((el) =>
    isElementVisible(win, el),
  );
  for (let i = 1; i < ticks.length && out.length < MAX_FINDINGS; i += 1) {
    recordTickOverlap(ticks[i - 1], ticks[i], out);
  }
}

function recordTickOverlap(
  prev: Element | undefined,
  curr: Element | undefined,
  out: WaterfallOverlap[],
): void {
  if (!prev || !curr) return;
  if (rectsOverlap(prev.getBoundingClientRect(), curr.getBoundingClientRect(), 0)) {
    out.push({
      row: `ruler(${prev.textContent ?? ""}/${curr.textContent ?? ""})`,
      detail: "ruler-tick-overlap",
    });
  }
}

/** Returns visible `[role="alert"]` banners that leak raw JS/Python exception text. */
export function alertBannerLeaks(doc: Document, win: Window): string[] {
  if (!doc.body) return [];
  const leaks: string[] = [];
  for (const el of doc.body.querySelectorAll('[role="alert"]')) {
    if (leaks.length >= MAX_FINDINGS) break;
    if (!isElementVisible(win, el)) continue;
    const text = (el.textContent ?? "").replace(/\s+/g, " ").trim();
    if (ALERT_LEAK_REGEX.test(text)) {
      leaks.push(text.slice(0, 120));
    }
  }
  return leaks;
}

/** Captures dialog/backdrop/interactivity health for modal cleanup invariants. */
export function modalHealthSnapshot(doc: Document, win: Window): ModalHealth {
  const openDialogs = getOpenModalDialogs(doc, win).length;
  let visibleBackdrops = 0;
  for (const el of doc.querySelectorAll('[data-slot="dialog-overlay"]:not([data-closed])')) {
    if (!el.closest("[hidden]") && isPaintedOverlay(win, el)) visibleBackdrops += 1;
  }
  const hasClosingModal = doc.querySelector('[data-slot="dialog-content"][data-closed]') !== null;
  const closed = openDialogs === 0 && !hasClosingModal;
  const bodyStyle = doc.body ? win.getComputedStyle(doc.body) : null;
  const mainEl = doc.querySelector("main");

  return {
    openDialogs,
    visibleBackdrops,
    bodyBlockedWhenClosed: closed && bodyStyle?.pointerEvents === "none",
    mainInertWhenClosed: closed && mainEl !== null && mainEl.hasAttribute("inert"),
  };
}
