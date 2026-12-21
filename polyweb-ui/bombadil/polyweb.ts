/**
 * Antithesis Bombadil property-based UI specification for Polyweb.
 *
 * Top-level exports are strictly Bombadil `Formula` properties and
 * `ActionGenerator` instances, as required by Bombadil's specification loader.
 */

import { always, eventually, now, type ActionGenerator, type Formula } from "@antithesishq/bombadil";
import {
  actions,
  extract,
  registerCustomAction,
  weighted,
  type ActionTemplate,
} from "@antithesishq/bombadil/browser";
import {
  clicks,
  inputs,
  navigation,
  scroll,
  waitOnce,
} from "@antithesishq/bombadil/browser/defaults/actions";
import {
  DESKTOP_MIN_WIDTH_PX,
  OVERFLOW_TOLERANCE_PX,
  isElementVisible,
} from "./domGeometry.ts";
import {
  activeLoadingIndicator,
  alertBannerLeaks,
  clippedOrOccludedControls,
  emptyAccessibleButtons,
  hiddenPaintedOverlayCount,
  horizontalOverflowPx,
  modalHealthSnapshot,
  nestedMainCount,
  overlapInWaterfall,
  rawChromeArtifacts,
} from "./domProbes.ts";

// Built-in browser correctness properties.
export {
  noConsoleErrors,
  noHttpErrorCodes,
  noUncaughtExceptions,
  noUnhandledPromiseRejections,
} from "@antithesishq/bombadil/browser/defaults/properties";

// Disposable credentials seeded by `scripts/seed_dev.py` (never real secrets).
const SEEDED_ADMIN_EMAIL = "admin1@example.com";
const SEEDED_ADMIN_PASSWORD = "PolywebDev123!";

const DESKTOP_VIEWPORTS: ReadonlyArray<{ width: number; height: number }> = [
  { width: 1024, height: 768 },
  { width: 1280, height: 800 },
  { width: 1440, height: 900 },
  { width: 1600, height: 900 },
];

// Settings-area pages: the sidebar swaps to the Settings navigation there.
// Every other page shows the project selector, project links and a Settings link.
const GLOBAL_NAV_PATHS = new Set([
  "/account",
  "/account/keys",
  "/system/providers",
  "/system/quotas",
  "/system/models",
  "/system/storage",
  "/system/updates",
]);
// System pages that hold the former Cache settings: retrieval policy and capacity in Storage, shared models in Models.
const SYSTEM_CACHE_SURFACES = ["/system/storage", "/system/models"] as const;
const SETTINGS_NAV = 'nav[aria-label="Settings"]';

type AuthRouteState = "login-ready" | "login-pending" | "register" | "authenticated";

type NavConsistency = {
  ok: boolean;
  reason: string | null;
};

type CacheNavState = {
  pathname: string;
  tab: string | null;
  hasSystemCacheLinks: boolean;
  usageHref: string | null;
  settingsHref: string | null;
};

const PROJECT_ROOT_RE = /^(\/p\/[0-9a-f-]{36})(?:\/|$)/i;

function normalizePath(path: string): string {
  const trimmed = path.replace(/\/+$/, "");
  return trimmed === "" ? "/" : trimmed;
}

function linkPathname(anchor: HTMLAnchorElement, origin: string): string | null {
  try {
    return normalizePath(new URL(anchor.href, origin).pathname);
  } catch {
    return null;
  }
}

function shouldSkipNavCheck(doc: Document, win: Window, pathname: string): boolean {
  if (win.innerWidth < DESKTOP_MIN_WIDTH_PX) return true;
  if (pathname === "/login" || pathname === "/register") return true;
  return activeLoadingIndicator(doc, win);
}

function findActiveLinkMismatch(sidebar: Element, pathname: string, origin: string): string | null {
  for (const active of sidebar.querySelectorAll<HTMLAnchorElement>('a[aria-current="page"]')) {
    const target = linkPathname(active, origin);
    if (target !== null && target !== pathname) {
      return `active-link-mismatch(${target}!=${pathname})`;
    }
  }
  return null;
}

function inspectNavConsistency(doc: Document, win: Window): NavConsistency {
  const pathname = normalizePath(win.location.pathname);
  if (shouldSkipNavCheck(doc, win, pathname)) return { ok: true, reason: null };

  const sidebar = doc.getElementById("primary-sidebar");
  if (!sidebar || !isElementVisible(win, sidebar)) return { ok: true, reason: null };

  if (GLOBAL_NAV_PATHS.has(pathname)) {
    const settingsNav = sidebar.querySelector(SETTINGS_NAV);
    if (!settingsNav || settingsNav.querySelectorAll("a[href]").length === 0) {
      return { ok: false, reason: "settings-nav-missing-links" };
    }
  } else if (sidebar.querySelector(`a[href="/account"]`) === null) {
    return { ok: false, reason: "settings-link-missing" };
  }

  const mismatch = findActiveLinkMismatch(sidebar, pathname, win.location.origin);
  if (mismatch !== null) return { ok: false, reason: mismatch };

  return checkRouteActiveLink(doc, sidebar, pathname, win.location.origin);
}

function checkRouteActiveLink(
  doc: Document,
  sidebar: Element,
  pathname: string,
  origin: string,
): NavConsistency {
  if (doc.querySelector('[role="alert"]') !== null) return { ok: true, reason: null };

  if (GLOBAL_NAV_PATHS.has(pathname)) {
    const matched = hasMatchingActiveLink(sidebar, SETTINGS_NAV, pathname, origin);
    return matched ? { ok: true, reason: null } : { ok: false, reason: `no-active-global-nav(${pathname})` };
  }

  if (pathname.startsWith("/p/")) {
    const projectNav = sidebar.querySelector('nav[aria-label="Project"]');
    if (projectNav && projectNav.querySelectorAll("a[href]").length > 0) {
      const matched = hasMatchingActiveLink(sidebar, 'nav[aria-label="Project"]', pathname, origin);
      if (!matched) {
        return { ok: false, reason: `no-active-project-nav(${pathname})` };
      }
    }
  }

  return { ok: true, reason: null };
}

function hasMatchingActiveLink(
  sidebar: Element,
  navSelector: string,
  pathname: string,
  origin: string,
): boolean {
  const activeLinks = sidebar.querySelectorAll<HTMLAnchorElement>(
    `${navSelector} a[aria-current="page"]`,
  );
  for (const link of activeLinks) {
    if (linkPathname(link, origin) === pathname) return true;
  }
  return false;
}

function findVisibleNavLink(
  doc: Document,
  win: Window,
  selector: string,
  targetPath: string,
): HTMLAnchorElement | null {
  for (const link of doc.querySelectorAll<HTMLAnchorElement>(selector)) {
    if (!isElementVisible(win, link)) continue;
    if (linkPathname(link, win.location.origin) === targetPath) return link;
  }
  return null;
}

function findProjectRoot(doc: Document, win: Window, pathname: string): string | null {
  const fromPath = PROJECT_ROOT_RE.exec(pathname)?.[1];
  if (fromPath) return fromPath;
  for (const link of doc.querySelectorAll<HTMLAnchorElement>('a[href^="/p/"]')) {
    if (!isElementVisible(win, link)) continue;
    const hrefPath = linkPathname(link, win.location.origin);
    const matched = hrefPath ? PROJECT_ROOT_RE.exec(hrefPath)?.[1] : undefined;
    if (matched) return matched;
  }
  return null;
}

function inspectCacheNav(doc: Document, win: Window): CacheNavState {
  const pathname = normalizePath(win.location.pathname);
  const tab = new URLSearchParams(win.location.search).get("tab");
  const hasSystemCacheLinks =
    findVisibleNavLink(doc, win, `#primary-sidebar ${SETTINGS_NAV} a[href]`, "/system/models") !==
    null;
  const projectRoot = findProjectRoot(doc, win, pathname);
  return {
    pathname,
    tab,
    hasSystemCacheLinks,
    usageHref: projectRoot ? `${projectRoot}/usage` : null,
    settingsHref: projectRoot ? `${projectRoot}/settings` : null,
  };
}

async function waitFor<T>(probe: () => T | null, timeoutMs = 2000): Promise<T | null> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const found = probe();
    if (found !== null) return found;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  return null;
}

function findVisibleTab(doc: Document, win: Window, label: string): HTMLElement | null {
  for (const tab of doc.querySelectorAll<HTMLElement>('[role="tab"]')) {
    if (isElementVisible(win, tab) && (tab.textContent ?? "").trim() === label) return tab;
  }
  return null;
}

function detectAuthRoute(doc: Document, win: Window): AuthRouteState {
  const pathname = normalizePath(win.location.pathname);
  if (pathname === "/register") return "register";
  if (pathname !== "/login") return "authenticated";

  const submit = doc.querySelector<HTMLButtonElement>('form button[type="submit"]');
  const emailInput = doc.querySelector<HTMLInputElement>("#login-email");
  const passwordInput = doc.querySelector<HTMLInputElement>("#login-password");
  if (!submit || !emailInput || !passwordInput) return "login-pending";
  if (submit.disabled || submit.getAttribute("aria-busy") === "true") return "login-pending";
  return "login-ready";
}

function setReactInputValue(input: HTMLInputElement, value: string): void {
  const descriptor = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
  if (descriptor?.set) {
    descriptor.set.call(input, value);
  } else {
    input.value = value;
  }
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

// State extractors evaluated on every captured browser state.
const viewport = extract((state) => ({
  width: state.window.innerWidth,
  height: state.window.innerHeight,
}));

const nestedMains = extract((state) => nestedMainCount(state.document));
const clippedControls = extract((state) =>
  clippedOrOccludedControls(state.document, state.window),
);
const overflowPx = extract((state) => horizontalOverflowPx(state.document));
const emptyButtons = extract((state) => emptyAccessibleButtons(state.document, state.window));
const chromeArtifacts = extract((state) => rawChromeArtifacts(state.document, state.window));
const loadingActive = extract((state) => activeLoadingIndicator(state.document, state.window));
const hiddenOverlays = extract((state) => hiddenPaintedOverlayCount(state.document, state.window));
const waterfallOverlaps = extract((state) => overlapInWaterfall(state.document, state.window));
const bannerLeaks = extract((state) => alertBannerLeaks(state.document, state.window));
const modalHealth = extract((state) => modalHealthSnapshot(state.document, state.window));
const navConsistency = extract((state) => inspectNavConsistency(state.document, state.window));
const cacheNav = extract((state) => inspectCacheNav(state.document, state.window));
const authRoute = extract((state) => detectAuthRoute(state.document, state.window));

// Layout and visual invariants (bounded temporal settling allows brief CSS transitions).
export const noClippedOrOccludedControls: Formula = always(
  now(
    () => viewport.current.width >= DESKTOP_MIN_WIDTH_PX && clippedControls.current.length > 0,
  ).implies(
    eventually(
      () => viewport.current.width < DESKTOP_MIN_WIDTH_PX || clippedControls.current.length === 0,
    ).within(1, "seconds"),
  ),
);

export const noDesktopHorizontalOverflow: Formula = always(
  () =>
    viewport.current.width < DESKTOP_MIN_WIDTH_PX ||
    overflowPx.current <= OVERFLOW_TOLERANCE_PX,
);

export const noNestedMainLandmarks: Formula = always(() => nestedMains.current === 0);

export const noEmptyAccessibleButtons: Formula = always(() => emptyButtons.current.length === 0);

export const noRawChromeArtifacts: Formula = always(() => chromeArtifacts.current.length === 0);

export const noHiddenPaintedOverlays: Formula = always(() => hiddenOverlays.current === 0);

export const noWaterfallOverlap: Formula = always(() => waterfallOverlaps.current.length === 0);

// Temporal liveness invariant: loading indicators must settle within 8 seconds.
export const loadingEventuallySettles: Formula = always(
  now(() => loadingActive.current).implies(
    eventually(() => !loadingActive.current).within(8, "seconds"),
  ),
);

// Domain invariants (bounded temporal settling avoids 1-frame route-transition flakes).
export const routeNavigationConsistent: Formula = always(
  now(() => !navConsistency.current.ok).implies(
    eventually(() => navConsistency.current.ok).within(1, "seconds"),
  ),
);

export const errorBannersAreUserFriendly: Formula = always(() => bannerLeaks.current.length === 0);

export const modalsCleanUpCleanly: Formula = always(() => {
  const health = modalHealth.current;
  return (
    health.visibleBackdrops <= health.openDialogs &&
    !health.bodyBlockedWhenClosed &&
    !health.mainInertWhenClosed
  );
});

// Custom authentication helper actions so exploration immediately enters the dashboard.
const loginAsSeededAdmin = registerCustomAction(
  "loginAsSeededAdmin",
  async (document) => {
    const emailInput = document.querySelector<HTMLInputElement>("#login-email");
    const passwordInput = document.querySelector<HTMLInputElement>("#login-password");
    const submitButton = document.querySelector<HTMLButtonElement>('form button[type="submit"]');
    if (!emailInput || !passwordInput || !submitButton) {
      throw new Error("Login form controls not found on /login");
    }
    emailInput.focus();
    setReactInputValue(emailInput, SEEDED_ADMIN_EMAIL);
    passwordInput.focus();
    setReactInputValue(passwordInput, SEEDED_ADMIN_PASSWORD);
    submitButton.click();
  },
);

const navigateRegisterToLogin = registerCustomAction(
  "navigateRegisterToLogin",
  async (document, window) => {
    const loginLink = document.querySelector<HTMLAnchorElement>('a[href="/login"]');
    if (loginLink) {
      loginLink.click();
    } else {
      window.location.assign("/login");
    }
  },
);

const authenticateBootstrap: ActionGenerator<ActionTemplate> = actions(() => {
  const state = authRoute.current;
  if (state === "login-ready") return [loginAsSeededAdmin()];
  if (state === "login-pending") return ["Wait"];
  if (state === "register") return [navigateRegisterToLogin()];
  return [];
});

const desktopResizes: ActionGenerator<ActionTemplate> = actions(() => {
  const { width, height } = viewport.current;
  return DESKTOP_VIEWPORTS.filter((size) => size.width !== width || size.height !== height).map(
    (size) => ({ SetViewport: { width: size.width, height: size.height } }),
  );
});

const dismissOpenModal: ActionGenerator<ActionTemplate> = actions(() =>
  modalHealth.current.openDialogs > 0 ? [{ PressKey: { code: 27 } }] : [],
);

const openSystemCacheSurface = registerCustomAction(
  "openSystemCacheSurface",
  async (document, window, path: string) => {
    const settingsSelector = `#primary-sidebar ${SETTINGS_NAV} a[href]`;
    let link = findVisibleNavLink(document, window, settingsSelector, path);
    if (!link) {
      // Outside Settings the system pages sit behind the sidebar's Settings link.
      const settings = findVisibleNavLink(document, window, "#primary-sidebar a[href]", "/account");
      if (settings) {
        settings.click();
        link = await waitFor(() => findVisibleNavLink(document, window, settingsSelector, path));
      }
    }
    if (link) link.click();
  },
);

const openProjectCachingTab = registerCustomAction(
  "openProjectCachingTab",
  async (document, window, sectionPath: string, tabLabel: string) => {
    const projectNavSelector = '#primary-sidebar nav[aria-label="Project"] a[href]';
    if (normalizePath(window.location.pathname) !== sectionPath) {
      let link = findVisibleNavLink(document, window, projectNavSelector, sectionPath);
      if (!link) {
        const rootPath = PROJECT_ROOT_RE.exec(sectionPath)?.[1];
        const entry = rootPath ? findVisibleNavLink(document, window, 'a[href^="/p/"]', rootPath) : null;
        if (entry) {
          entry.click();
          link = await waitFor(() => findVisibleNavLink(document, window, projectNavSelector, sectionPath));
        }
      }
      if (link) link.click();
    }
    if (tabLabel) {
      const tab = await waitFor(() => findVisibleTab(document, window, tabLabel));
      if (tab && tab.getAttribute("aria-selected") !== "true") {
        tab.click();
      }
    }
  },
);

const visitCachingSurfaces: ActionGenerator<ActionTemplate> = actions(() => {
  if (modalHealth.current.openDialogs > 0 || loadingActive.current) return [];
  const nav = cacheNav.current;
  const targets: ActionTemplate[] = [];
  if (nav.hasSystemCacheLinks) {
    for (const path of SYSTEM_CACHE_SURFACES) {
      if (nav.pathname !== path) targets.push(openSystemCacheSurface(path));
    }
  }
  if (nav.usageHref !== null && nav.pathname !== nav.usageHref) {
    targets.push(openProjectCachingTab(nav.usageHref, ""));
  }
  if (nav.settingsHref !== null && !(nav.pathname === nav.settingsHref && nav.tab === "caching")) {
    targets.push(openProjectCachingTab(nav.settingsHref, "Caching"));
  }
  return targets;
});

const isAuthenticated = () => authRoute.current === "authenticated";

export const polywebActions: ActionGenerator<ActionTemplate> = weighted([
  [100, authenticateBootstrap],
  [52, clicks.when(isAuthenticated)],
  [18, inputs.when(isAuthenticated)],
  [12, visitCachingSurfaces.when(isAuthenticated)],
  [10, scroll.when(isAuthenticated)],
  [6, dismissOpenModal.when(isAuthenticated)],
  [5, desktopResizes.when(isAuthenticated)],
  [4, navigation.when(isAuthenticated)],
  [3, waitOnce.when(isAuthenticated)],
]);
