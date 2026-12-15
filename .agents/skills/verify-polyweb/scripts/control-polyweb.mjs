#!/usr/bin/env node
// control-polyweb: drive the Polyweb dashboard the way a user does and capture evidence.
//
// Verification scaffolding owned by .agents/skills/verify-polyweb. It never edits
// product code, never prints secrets, and keeps its auth state outside the repo.
//
//   control-polyweb doctor   [--json] [--no-login] [--stack dev|npd]
//   control-polyweb visit    <route-or-url> [--auth admin|member|none] [--viewport 1440x900] [--out DIR]
//   control-polyweb run      <steps.json | inline-json> [--auth ...] [--viewport ...] [--out DIR] [--keep-going]
//   control-polyweb journey  [--viewports 1440x900,1024x768] [--only a,b] [--no-faults] [--keep-going] [--out DIR]
//   control-polyweb projects [--auth admin|member]
//   control-polyweb cleanup  [--json]
//
// Exit codes: 0 pass, 1 verification failures, 2 usage or config error, 3 doctor failure.

import { createRequire } from "node:module"
import { execFileSync } from "node:child_process"
import { existsSync, mkdirSync, readFileSync, readlinkSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = resolve(SCRIPT_DIR, "../../../..")
const UI_DIR = join(REPO_ROOT, "polyweb-ui")
const VERSION = "1.0.0"

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

function readDotEnv(file) {
  const values = {}
  if (!existsSync(file)) return values
  for (const raw of readFileSync(file, "utf8").split(/\r?\n/)) {
    const line = raw.replace(/^﻿/, "").trim()
    if (line === "" || line.startsWith("#")) continue
    const eq = line.indexOf("=")
    if (eq < 1) continue
    const key = line.slice(0, eq).trim()
    let value = line.slice(eq + 1).trim()
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1)
    }
    values[key] = value
  }
  return values
}

const DOTENV = readDotEnv(join(REPO_ROOT, ".env"))
const setting = (name, fallback) => {
  const value = process.env[name] ?? DOTENV[name]
  return value === undefined || value === "" ? fallback : value
}

const BOOLEAN_FLAGS = new Set(["headed", "json", "no-login", "no-faults", "keep-going", "help", "video"])

function parseArgs(argv) {
  const positional = []
  const flags = {}
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i]
    if (arg.startsWith("--")) {
      const [key, inline] = arg.slice(2).split(/=(.*)/s)
      if (inline !== undefined) flags[key] = inline
      else if (!BOOLEAN_FLAGS.has(key) && i + 1 < argv.length && !argv[i + 1].startsWith("--")) flags[key] = argv[++i]
      else flags[key] = true
    } else positional.push(arg)
  }
  return { positional, flags }
}

function buildConfig(flags) {
  const apiPort = setting("POLYWEB_API_PORT", "8201")
  const uiPort = setting("VITE_PORT", "5174")
  const mockPort = setting("POLYWEB_PROVIDER_MOCK_PORT", "8202")
  const folder = REPO_ROOT.split("/").pop().toLowerCase()
  const wt = /^polyweb_wt_([1-9])$/.exec(folder)
  const stack = flags.stack === "npd" ? "npd" : "dev"
  const project = process.env.POLYWEB_STACK_PROJECT ||
    (wt ? `polyweb-wt${wt[1]}-${stack}` : `${folder.replace(/_/g, "-").replace(/[^a-z0-9-]/g, "")}-${stack}`)
  const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\..*/, "").replace("T", "-")
  return {
    stack,
    composeProject: project,
    apiPort,
    uiPort,
    mockPort,
    apiUrl: String(flags["api-url"] ?? `http://127.0.0.1:${apiPort}`).replace(/\/$/, ""),
    uiUrl: String(flags["base-url"] ?? `http://localhost:${uiPort}`).replace(/\/$/, ""),
    mockUrl: String(flags["mock-url"] ?? `http://127.0.0.1:${mockPort}`).replace(/\/$/, ""),
    stateDir: process.env.POLYWEB_VERIFY_STATE_DIR || join(tmpdir(), "polyweb-verify-state", String(uiPort)),
    outDir: resolve(String(flags.out ?? join(tmpdir(), `polyweb-verify-${stamp}`))),
    runId: stamp.replace("-", "").slice(4),
    password: setting("POLYWEB_DEV_PASSWORD", "PolywebDev123!"),
    accounts: { admin: "admin1@example.com", member: "user1@example.com" },
    settleBudgetMs: Number(flags["settle-ms"] ?? 8000),
    slowMs: Number(flags["slow-ms"] ?? 2000),
    headed: flags.headed === true,
    json: flags.json === true,
    // --video records each signed-in role's page as <out>/video-<role>.webm (PR before/after evidence).
    video: flags.video === true,
    // --timeout-ms raises every default wait (sign-in, navigation, expect) on a slow or loaded host.
    timeoutMs: Number(flags["timeout-ms"] ?? 10_000),
  }
}

// Never printed: the mock admin token is read only to authorize admin calls.
const mockAdminToken = () => setting("POLYWEB_PROVIDER_MOCK_ADMIN_TOKEN", "")

function parseViewport(value) {
  const match = /^(\d{3,4})x(\d{3,4})$/.exec(String(value ?? "1440x900"))
  if (!match) throw new UsageError(`--viewport must look like 1440x900, got ${value}`)
  return { width: Number(match[1]), height: Number(match[2]) }
}

class UsageError extends Error {}

// ---------------------------------------------------------------------------
// Playwright from polyweb-ui (zero extra installs)
// ---------------------------------------------------------------------------

function loadPlaywright() {
  const require = createRequire(join(UI_DIR, "package.json"))
  for (const name of ["@playwright/test", "playwright"]) {
    try {
      const mod = require(name)
      if (mod.chromium) return { chromium: mod.chromium, from: require.resolve(name) }
    } catch {
      // try the next module name
    }
  }
  throw new UsageError("Playwright not found. Run `pnpm install` in polyweb-ui (it ships @playwright/test).")
}

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

const sleep = (ms) => new Promise((done) => setTimeout(done, ms))
const slug = (text) => String(text).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 60) || "step"

async function http(method, url, { headers = {}, body, timeoutMs = 5000 } = {}) {
  const started = Date.now()
  try {
    const response = await fetch(url, { method, headers, body, signal: AbortSignal.timeout(timeoutMs), redirect: "manual" })
    const text = await response.text()
    return { ok: true, status: response.status, type: response.headers.get("content-type") ?? "", text, ms: Date.now() - started }
  } catch (error) {
    return { ok: false, status: 0, error: error.cause?.code ?? error.name ?? String(error), text: "", type: "", ms: Date.now() - started }
  }
}

function jsonOf(text) {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

/** "/foo" exact path, "/foo?a=b" exact path+query, "^regex" against path+query. */
function urlMatches(actualUrl, expected) {
  const url = new URL(actualUrl)
  const pathQuery = url.pathname + url.search
  if (expected.startsWith("^")) return new RegExp(expected).test(pathQuery)
  if (expected.includes("?")) return pathQuery === expected
  return url.pathname.replace(/\/+$/, "") === expected.replace(/\/+$/, "") || (expected === "/" && url.pathname === "/")
}

function toNameMatcher(name) {
  if (typeof name !== "string") return name
  const regex = /^\/(.+)\/([a-z]*)$/s.exec(name)
  return regex ? new RegExp(regex[1], regex[2]) : name
}

function pidAlive(pid) {
  try {
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

// ---------------------------------------------------------------------------
// In-page probes (self-contained: serialized into the page)
// ---------------------------------------------------------------------------

/** Visible loading markers that mean the page has not settled yet. */
function loadingMarkersInPage() {
  const LOADING = /^(Loading\b|Restoring your session|Checking your account|Wait while the keys load|Executing\.\.\.|Signing in…|Creating account…|Testing\.\.\.)/
  const found = []
  const visible = (el) => el && el.checkVisibility?.({ checkOpacity: true, checkVisibilityCSS: true }) !== false && el.getClientRects().length > 0
  for (const el of document.querySelectorAll('[aria-busy="true"]')) if (visible(el)) found.push(`aria-busy: ${el.tagName.toLowerCase()} ${(el.textContent || "").trim().slice(0, 40)}`)
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  let node
  let budget = 6000
  while ((node = walker.nextNode()) && budget-- > 0) {
    const text = node.nodeValue.trim()
    if (text.length > 0 && LOADING.test(text) && visible(node.parentElement)) found.push(text.slice(0, 60))
  }
  return found
}

/** DOM invariants. Returns findings: { check, severity, detail }. */
function invariantsInPage() {
  const findings = []
  const vw = document.documentElement.clientWidth
  const vh = window.innerHeight
  const push = (check, detail, severity = "fail") => findings.push({ check, severity, detail })
  const visible = (el) => !!el && el.checkVisibility?.({ checkOpacity: true, checkVisibilityCSS: true }) !== false && el.getClientRects().length > 0
  const describe = (el) => {
    if (!el || !el.tagName) return String(el)
    const tag = el.tagName.toLowerCase()
    const id = el.id ? `#${el.id}` : ""
    const label = el.getAttribute("aria-label") || el.getAttribute("data-testid") || (el.textContent || "").trim().replace(/\s+/g, " ").slice(0, 40)
    return `${tag}${id}${label ? ` "${label}"` : ""}`
  }
  const overflowClips = (cs) => /(hidden|clip)/.test(cs.overflowX) || /(hidden|clip)/.test(cs.overflowY)
  const overflowScrolls = (cs) => /(auto|scroll)/.test(cs.overflowX) || /(auto|scroll)/.test(cs.overflowY)

  // 1. Landmarks: exactly one <main>, never nested.
  const mains = [...document.querySelectorAll('main, [role="main"]')]
  for (const main of mains) if (main.parentElement?.closest('main, [role="main"]')) push("nested-main", `nested landmark ${describe(main)}`)
  if (mains.filter(visible).length > 1) push("nested-main", `${mains.length} main landmarks on the page`)

  // Open dialogs: Base UI dialogs and popovers expose role="dialog" (without aria-modal).
  const dialogs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"]')].filter(visible)
  const modal = dialogs.find((d) => d.getAttribute("aria-modal") === "true") ?? dialogs.at(-1) ?? null
  const inTransientLayer = (el) => !!el.closest('[role="menu"], [role="listbox"], [role="tooltip"], [role="dialog"], [role="alertdialog"], [data-side]')

  // 2. Inactive layers that still paint over and intercept the active content.
  const seenLayers = new Set()
  for (let i = 1; i <= 6; i++) {
    for (let j = 1; j <= 5; j++) {
      const x = (vw * i) / 7
      const y = (vh * j) / 6
      const hit = document.elementFromPoint(x, y)
      for (let a = hit; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
        const cs = getComputedStyle(a)
        const r = a.getBoundingClientRect()
        const large = r.width * r.height > 0.05 * vw * vh
        const positioned = cs.position === "fixed" || cs.position === "absolute"
        // An open modal backdrop (Base UI: data-open + aria-hidden + role=presentation) is active, not a stale layer.
        const inactive =
          !a.hasAttribute("data-open") &&
          (a.hasAttribute("inert") || a.hidden || a.hasAttribute("data-closed") || a.getAttribute("data-state") === "closed" ||
          (positioned && large && (a.getAttribute("aria-hidden") === "true" || (parseFloat(cs.opacity) < 0.05 && cs.pointerEvents !== "none"))))
        if (inactive && large) {
          const key = describe(a)
          if (!seenLayers.has(key)) {
            seenLayers.add(key)
            push("inactive-layer", `inactive layer ${key} intercepts the point (${Math.round(x)},${Math.round(y)})`)
          }
          break
        }
      }
    }
  }

  // 3. Clipped or occluded header, sidebar and toolbar controls.
  const controlSelector = [
    '#primary-sidebar :is(a[href], button, [role="button"], [role="menuitem"])',
    'main :is(button, a[href], [role="tab"], [role="combobox"], [role="switch"], input:not([type="hidden"]), select)',
    '[role="dialog"] :is(button, a[href], [role="tab"], input:not([type="hidden"]))',
  ].join(", ")
  let checked = 0
  for (const control of document.querySelectorAll(controlSelector)) {
    if (checked > 400) break
    if (!visible(control)) continue
    const r = control.getBoundingClientRect()
    if (r.width < 4 || r.height < 4) continue
    if (r.bottom <= 0 || r.top >= vh) continue
    if (modal && !modal.contains(control)) continue
    checked++
    const name = describe(control)
    // Clipping: a hidden/clip ancestor cuts the control's box; scroll containers stop the walk.
    let clipped = false
    let scrolledOut = false
    const cx = Math.min(Math.max(r.left + r.width / 2, 1), vw - 1)
    const cy = Math.min(Math.max(r.top + r.height / 2, 1), vh - 1)
    for (let a = control.parentElement; a && a !== document.documentElement; a = a.parentElement) {
      const cs = getComputedStyle(a)
      if (cs.overflowX === "visible" && cs.overflowY === "visible") continue
      const ar = a.getBoundingClientRect()
      if (cx < ar.left || cx > ar.right || cy < ar.top || cy > ar.bottom) {
        if (overflowScrolls(cs)) scrolledOut = true
        else clipped = true
      } else if (overflowClips(cs) && !overflowScrolls(cs) && (r.left < ar.left - 2 || r.right > ar.right + 2 || r.top < ar.top - 2 || r.bottom > ar.bottom + 2)) {
        clipped = true
      }
      if (clipped || scrolledOut || overflowScrolls(cs)) {
        if (clipped) push("clipped-control", `${name} is cut off by ${describe(a)}`)
        break
      }
    }
    if (clipped || scrolledOut) continue
    if (r.right > vw + 2 || r.left < -2) {
      push("clipped-control", `${name} extends past the viewport (${Math.round(r.left)}..${Math.round(r.right)} of ${vw})`)
      continue
    }
    // Occlusion at the control's center point.
    const hit = document.elementFromPoint(cx, cy)
    if (!hit) continue
    // A disabled or pointer-events:none control is skipped by hit testing, so the hit is its own ancestor: not occluded.
    const inert = control.disabled || control.getAttribute("aria-disabled") === "true" || getComputedStyle(control).pointerEvents === "none"
    const ok = (inert && hit.contains(control)) || hit === control || control.contains(hit) || hit.closest("label")?.control === control || (hit.tagName === "LABEL" && hit.control === control)
    if (!ok && !inTransientLayer(hit)) {
      // A fixed overlay that does not hold the control (the bottom-right toast stack has no
      // role to recognise it by) is transient: report it, but do not fail the step.
      let overlay = null
      for (let a = hit; a && a !== document.body; a = a.parentElement) if (getComputedStyle(a).position === "fixed") overlay = a
      if (overlay && !overlay.contains(control)) push("occluded-by-overlay", `${name} is covered by fixed overlay ${describe(hit)}`, "warn")
      else push("occluded-control", `${name} is covered by ${describe(hit)}`)
    }
  }

  // 4. Unintended horizontal overflow of the document or the main landmark.
  const doc = document.scrollingElement || document.documentElement
  if (doc.scrollWidth > doc.clientWidth + 2) {
    const culprits = []
    for (const el of document.body.querySelectorAll("*")) {
      const r = el.getBoundingClientRect()
      if (r.right <= doc.clientWidth + 2 || r.width === 0) continue
      let contained = false
      // An absolute box escapes every overflow container between it and its containing
      // block (offsetParent), e.g. an `sr-only` header in a scrolling table whose nearest
      // positioned ancestor is <body>. A fixed box escapes all of them.
      const position = getComputedStyle(el).position
      const start = position === "fixed" ? null : position === "absolute" ? el.offsetParent : el.parentElement
      for (let a = start; a && a !== document.body; a = a.parentElement) {
        const cs = getComputedStyle(a)
        if (cs.overflowX !== "visible") {
          contained = true
          break
        }
      }
      if (!contained) culprits.push(el)
    }
    let leaves = culprits.filter((el) => !culprits.some((other) => other !== el && el.contains(other))).slice(0, 5)
    if (leaves.length === 0) {
      // Content (usually unbreakable text) can spill past a box that itself fits; name the
      // innermost visible-overflow boxes whose content runs past the viewport.
      const spill = [...document.body.querySelectorAll("*")].filter((el) => {
        if (getComputedStyle(el).overflowX !== "visible" || el.scrollWidth <= el.clientWidth + 2) return false
        return el.getBoundingClientRect().left + el.scrollWidth > doc.clientWidth + 2
      })
      leaves = spill.filter((el) => !spill.some((other) => other !== el && el.contains(other))).slice(0, 5)
    }
    const where = (el) => { const r = el.getBoundingClientRect(); const pos = getComputedStyle(el).position; return `${describe(el)}${el.classList.contains("sr-only") ? " .sr-only" : ""}${pos !== "static" ? ` (${pos})` : ""} right=${Math.round(r.right)}` }
    push("horizontal-overflow", `document scrollWidth ${doc.scrollWidth} > clientWidth ${doc.clientWidth}; widest: ${leaves.map(where).join("; ") || "(none found outside scroll containers)"}`)
  }
  const main = document.querySelector("main")
  if (main && getComputedStyle(main).overflowX === "visible" && main.scrollWidth > main.clientWidth + 2) {
    push("horizontal-overflow", `main scrollWidth ${main.scrollWidth} > clientWidth ${main.clientWidth}`)
  }

  // 5. Raw values or backend exception names leaking into visible UI chrome.
  const LEAK = /\b(undefined|NaN)\b|\[object Object\]|Invalid Date|Traceback \(most recent call last\)|\b(RuntimeError|KeyError|AttributeError|TypeError|ValueError|IndexError|ValidationError|IntegrityError|OperationalError)\b/
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  let node
  let budget = 20000
  const leaks = new Set()
  while ((node = walker.nextNode()) && budget-- > 0) {
    const text = node.nodeValue
    const match = LEAK.exec(text)
    if (!match) continue
    const parent = node.parentElement
    if (!parent || parent.closest("pre, code, script, style, textarea, [contenteditable]")) continue
    if (!visible(parent)) continue
    const at = match.index
    leaks.add(`"${match[0]}" in ${describe(parent)}: …${text.slice(Math.max(0, at - 40), at + 40).replace(/\s+/g, " ")}…`)
  }
  for (const leak of [...leaks].slice(0, 10)) push("raw-value-leak", leak)

  // 6. Latency waterfall rows: label, track and value cells never overlap; bars stay in their track.
  for (const list of document.querySelectorAll('ol[role="list"][aria-label]')) {
    if (!visible(list)) continue
    const where = list.closest('[role="dialog"]') ? "dialog" : "page"
    for (const li of list.children) {
      const row = li.querySelector(":scope > button") || li
      const cells = [...row.children].filter(visible).slice(0, 3)
      if (cells.length < 3) continue
      const rects = cells.map((cell) => cell.getBoundingClientRect())
      const label = (cells[0].textContent || "").trim().slice(0, 40)
      for (let a = 0; a < 3; a++) {
        for (let b = a + 1; b < 3; b++) {
          const v = Math.min(rects[a].bottom, rects[b].bottom) - Math.max(rects[a].top, rects[b].top)
          const h = Math.min(rects[a].right, rects[b].right) - Math.max(rects[a].left, rects[b].left)
          if (v > 4 && h > 1) push("waterfall-overlap", `${where} "${list.getAttribute("aria-label")}" row "${label}": cells ${a} and ${b} overlap by ${Math.round(h)}px`)
        }
      }
      const track = rects[1]
      for (const bar of cells[1].querySelectorAll("span")) {
        const br = bar.getBoundingClientRect()
        if (br.width > 0 && (br.left < track.left - 1 || br.right > track.right + 1)) {
          push("waterfall-overlap", `${where} "${list.getAttribute("aria-label")}" row "${label}": bar ${Math.round(br.left)}..${Math.round(br.right)} leaves its track ${Math.round(track.left)}..${Math.round(track.right)}`)
        }
      }
      const cs = getComputedStyle(cells[0])
      if (cells[0].scrollWidth > cells[0].clientWidth + 1 && cs.textOverflow !== "ellipsis") {
        push("waterfall-overlap", `${where} "${list.getAttribute("aria-label")}" row "${label}": label overflows its cell`)
      }
      // The label cell nests the provider name and a status badge ("Error", "Partial"); text that
      // spills out of its own box paints under the badge ("Firecrawl requestError"), and text cut by
      // overflow:hidden without an ellipsis reads as a different word ("Brave Search reque").
      for (const inner of cells[0].querySelectorAll("*")) {
        const ics = getComputedStyle(inner)
        if (ics.position === "absolute" || inner.classList.contains("sr-only") || !visible(inner)) continue
        if (inner.scrollWidth <= inner.clientWidth + 1 || inner.clientWidth === 0) continue
        const text = (inner.textContent || "").trim().slice(0, 40)
        if (ics.overflowX === "visible") push("waterfall-overlap", `${where} "${list.getAttribute("aria-label")}" row "${label}": "${text}" spills ${inner.scrollWidth - inner.clientWidth}px past its box into the next label part`)
        else if (ics.textOverflow !== "ellipsis" && inner.children.length === 0) push("waterfall-truncation", `${where} "${list.getAttribute("aria-label")}" row "${label}": "${text}" is cut without an ellipsis`, "warn")
      }
    }
  }
  return { findings, dialogs: dialogs.length, url: location.href, title: document.title }
}

/** Controls without an accessible name, read from Playwright's ARIA snapshot. */
function unnamedControls(ariaText) {
  const out = []
  const re = /^\s*- (button|link|tab|menuitem|switch|combobox|checkbox|radio|option)(\s*\[[^\]]*\])*:?\s*$/
  for (const line of ariaText.split("\n")) if (re.test(line)) out.push(line.trim())
  return out
}

// ---------------------------------------------------------------------------
// Telemetry per page
// ---------------------------------------------------------------------------

const API_PATH = /^\/(api\/|auth\/|users\b|search\b|fetch\b|dashboard\b|stats\b|health\b)/

class Probe {
  constructor(page, config) {
    this.page = page
    this.config = config
    this.events = []
    this.inflight = new Map()
    this.recent = []
    this.origins = new Set([new URL(config.uiUrl).origin, new URL(config.apiUrl).origin])
    page.on("console", (msg) => {
      if (msg.type() !== "error") return
      const text = msg.text()
      // HTTP failures are recorded with status and URL by the response listener.
      if (/^Failed to load resource: the server responded with a status of \d+/.test(text)) return
      this.add({ kind: "console-error", severity: "fail", detail: text.slice(0, 500) })
    })
    page.on("pageerror", (error) => this.add({ kind: "page-exception", severity: "fail", detail: String(error?.stack || error).slice(0, 800) }))
    page.on("request", (request) => this.onRequest(request))
    page.on("requestfinished", (request) => this.onDone(request, null))
    page.on("requestfailed", (request) => this.onDone(request, request.failure()?.errorText ?? "failed"))
    page.on("response", (response) => void this.onResponse(response))
    // Chromium never emits requestfinished/requestfailed for fetches that the
    // previous document still had open when a full navigation replaced it, so
    // those entries would block settle forever. The last main-frame commit before
    // domcontentloaded (which fires for cross-document loads only) is when the new
    // document took over; API entries that started before it belong to the old one.
    this.committedAt = 0
    page.on("framenavigated", (frame) => {
      if (frame === page.mainFrame()) this.committedAt = Date.now()
    })
    page.on("domcontentloaded", () => {
      for (const [request, entry] of this.inflight) if (entry.kind !== "document" && entry.t0 < this.committedAt) this.inflight.delete(request)
    })
  }

  add(event) {
    this.events.push({ t: Date.now(), ...event })
  }

  isApi(url) {
    try {
      const parsed = new URL(url)
      return this.origins.has(parsed.origin) && API_PATH.test(parsed.pathname)
    } catch {
      return false
    }
  }

  onRequest(request) {
    const now = Date.now()
    const url = request.url()
    // Settle tracks API calls and navigations only: Vite module requests can stay
    // open in Chromium's accounting long after the page rendered.
    if (!this.isApi(url) && request.resourceType() !== "document") return
    const isDocument = request.resourceType() === "document"
    this.inflight.set(request, { t0: now, url, method: request.method(), kind: isDocument ? "document" : "api" })
    if (!this.isApi(url)) return
    const key = `${request.method()} ${url} ${request.postData() ?? ""}`
    const duplicate = this.recent.find((entry) => entry.key === key && now - entry.t < 1000)
    if (duplicate) {
      const isGet = request.method() === "GET"
      this.add({
        kind: "duplicate-request",
        severity: isGet ? "warn" : "fail",
        detail: `${request.method()} ${new URL(url).pathname}${new URL(url).search} sent twice within ${now - duplicate.t}ms${isGet ? " (React StrictMode double effects in dev)" : ""}`,
      })
    }
    this.recent.push({ key, t: now })
    this.recent = this.recent.filter((entry) => now - entry.t < 5000)
  }

  onDone(request, failure) {
    const entry = this.inflight.get(request)
    this.inflight.delete(request)
    if (!entry || !this.isApi(entry.url)) return
    const ms = Date.now() - entry.t0
    const path = new URL(entry.url).pathname + new URL(entry.url).search
    if (failure !== null) {
      const aborted = /ERR_ABORTED|aborted/i.test(failure)
      this.add({ kind: aborted ? "aborted-request" : "failed-request", severity: aborted ? "warn" : "fail", method: entry.method, url: path, detail: failure })
    } else if (ms > this.config.slowMs) {
      this.add({ kind: "slow-response", severity: "warn", method: entry.method, url: path, ms, detail: `${entry.method} ${path} took ${ms}ms` })
    }
  }

  async onResponse(response) {
    const status = response.status()
    if (status < 400 || !this.isApi(response.url())) return
    const request = response.request()
    const url = new URL(response.url())
    let snippet = ""
    try {
      snippet = (await response.text()).slice(0, 300)
    } catch {
      snippet = "(body unavailable)"
    }
    this.add({ kind: "http-error", severity: "fail", status, method: request.method(), url: url.pathname + url.search, detail: snippet })
  }

  inflightUrls() {
    return [...this.inflight.values()].map((entry) => `${entry.method} ${entry.url}`)
  }

  since(mark) {
    return this.events.filter((event) => event.t >= mark)
  }
}

function allowed(event, allow) {
  if (event.kind !== "http-error") return false
  return allow.some((rule) => {
    const status = typeof rule === "object" ? rule.status : rule
    const url = typeof rule === "object" ? rule.url : undefined
    const method = typeof rule === "object" ? rule.method : undefined
    const statusOk = status === undefined || status === event.status || (typeof status === "string" && status.endsWith("xx") && String(event.status)[0] === status[0])
    return statusOk && (url === undefined || event.url.includes(url)) && (method === undefined || method === event.method)
  })
}

// ---------------------------------------------------------------------------
// Session: browser, one context per auth role, storage-state reuse
// ---------------------------------------------------------------------------

class Session {
  constructor(config, viewport) {
    this.config = config
    this.viewport = viewport
    this.contexts = new Map()
    this.projects = new Map()
    this.role = null
    this.appliedScenarios = new Set()
  }

  async start() {
    mkdirSync(this.config.stateDir, { recursive: true })
    this.lockFile = join(this.config.stateDir, "driver.lock")
    if (existsSync(this.lockFile)) {
      const pid = Number(readFileSync(this.lockFile, "utf8"))
      if (pid && pid !== process.pid && pidAlive(pid)) {
        throw new UsageError(`another control-polyweb (pid ${pid}) is driving ${this.config.uiUrl}; refusing to double-drive (refresh cookies rotate)`)
      }
    }
    writeFileSync(this.lockFile, String(process.pid))
    mkdirSync(this.config.outDir, { recursive: true })
    const { chromium } = loadPlaywright()
    this.browser = await chromium.launch({ headless: !this.config.headed })
  }

  async stop() {
    for (const [role, entry] of this.contexts) {
      if (role !== "none") await this.saveState(role, entry.context).catch(() => {})
      await entry.context.close().catch(() => {})
      // Playwright finishes writing a video only when its context closes.
      const video = entry.page.video()
      if (video) await video.saveAs(join(this.config.outDir, `video-${role}.webm`)).then(() => video.delete()).catch(() => {})
    }
    // Videos of contexts that closed early (an expired cached session) are not evidence.
    rmSync(join(this.config.outDir, ".video-raw"), { recursive: true, force: true })
    await this.browser?.close().catch(() => {})
    if (this.lockFile && existsSync(this.lockFile) && readFileSync(this.lockFile, "utf8") === String(process.pid)) rmSync(this.lockFile)
  }

  statePath(role) {
    return join(this.config.stateDir, `${role}.storage.json`)
  }

  async saveState(role, context) {
    // The refresh cookie rotates on every restore, so the newest state is always written back.
    await context.storageState({ path: this.statePath(role) })
  }

  get page() {
    return this.contexts.get(this.role).page
  }

  get probe() {
    return this.contexts.get(this.role).probe
  }

  async newContext(storageState) {
    const context = await this.browser.newContext({
      baseURL: this.config.uiUrl,
      viewport: this.viewport,
      ...(storageState ? { storageState } : {}),
      ...(this.config.video ? { recordVideo: { dir: join(this.config.outDir, ".video-raw"), size: this.viewport } } : {}),
    })
    context.setDefaultTimeout(this.config.timeoutMs)
    // Unhandled promise rejections surface as console errors with a fixed prefix.
    await context.addInitScript(() => {
      window.addEventListener("unhandledrejection", (event) => {
        const reason = event.reason
        console.error(`[unhandledrejection] ${reason?.stack || reason?.message || String(reason)}`)
      })
    })
    const page = await context.newPage()
    const probe = new Probe(page, this.config)
    return { context, page, probe }
  }

  async use(role) {
    if (!["admin", "member", "none"].includes(role)) throw new UsageError(`--auth must be admin, member or none, got ${role}`)
    if (this.contexts.has(role)) {
      this.role = role
      return
    }
    if (role === "none") {
      this.contexts.set(role, await this.newContext(null))
      this.role = role
      return
    }
    const cached = this.statePath(role)
    if (existsSync(cached)) {
      const entry = await this.newContext(cached)
      await entry.page.goto("/projects", { waitUntil: "domcontentloaded" })
      const signedIn = await entry.page
        .getByRole("heading", { name: "Projects", exact: true })
        .waitFor({ state: "visible", timeout: this.config.timeoutMs })
        .then(() => true)
        .catch(() => false)
      if (signedIn && !new URL(entry.page.url()).pathname.startsWith("/login")) {
        this.contexts.set(role, entry)
        await this.resolveProjects(role)
        this.role = role
        return
      }
      await entry.context.close()
      rmSync(cached, { force: true })
    }
    const entry = await this.newContext(null)
    try {
      await this.login(entry.page, this.config.accounts[role])
    } catch (error) {
      await entry.context.close().catch(() => {})
      throw error
    }
    this.contexts.set(role, entry)
    await this.saveState(role, entry.context)
    await this.resolveProjects(role)
    this.role = role
  }

  /** The real user path: the Sign in form. */
  async login(page, email) {
    await page.goto("/login", { waitUntil: "domcontentloaded" })
    await page.getByRole("heading", { name: "Sign in", exact: true }).waitFor()
    await page.getByLabel("Email", { exact: true }).fill(email)
    await page.getByLabel("Password", { exact: true }).fill(this.config.password)
    await page.getByRole("button", { name: "Sign in", exact: true }).click()
    const left = await page
      .waitForURL((url) => !url.pathname.startsWith("/login"), { timeout: 15_000 })
      .then(() => true)
      .catch(() => false)
    if (!left) {
      const alert = await page.getByRole("alert").first().textContent({ timeout: 1000 }).catch(() => null)
      throw new Error(`login as ${email} failed${alert ? `: ${alert}` : ""} (seeded password: POLYWEB_DEV_PASSWORD or the seed default; login is rate limited)`)
    }
  }

  /** Map seeded project slugs to their UUIDs from the user's own Projects table. */
  async resolveProjects(role) {
    const page = this.contexts.get(role).page
    if (!new URL(page.url()).pathname.startsWith("/projects")) await page.goto("/projects", { waitUntil: "domcontentloaded" })
    const table = page.getByRole("table", { name: "Projects", exact: true })
    await table.waitFor({ state: "visible", timeout: this.config.timeoutMs }).catch(() => {})
    const links = await table.getByRole("link").evaluateAll((nodes) => nodes.map((node) => ({ name: node.textContent.trim(), href: node.getAttribute("href") })))
    const map = {}
    for (const { name, href } of links) {
      const id = /^\/p\/([^/]+)/.exec(href ?? "")?.[1]
      if (!id) continue
      map[name.split(/\s+/)[0].toLowerCase()] = id
      map[slug(name)] = id
    }
    this.projects.set(role, map)
  }

  expand(text) {
    return String(text).replace(/\{([a-z0-9-]+)\}/g, (whole, key) => {
      if (key === "run") return this.config.runId
      if (key === "vp") return String(this.viewport?.width ?? "")
      const id = this.projects.get(this.role)?.[key]
      if (!id) throw new Error(`placeholder {${key}} is not a project visible to auth "${this.role}" (seeded: alpha, beta, gamma; member user1 sees alpha and beta)`)
      return id
    })
  }

  async setViewport(viewport) {
    this.viewport = viewport
    for (const entry of this.contexts.values()) await entry.page.setViewportSize(viewport)
  }

  async mock(action, scenario) {
    const token = mockAdminToken()
    const headers = token ? { Authorization: `Bearer ${token}` } : {}
    const method = action === "apply" ? "POST" : "DELETE"
    const result = await http(method, `${this.config.mockUrl}/_mock/scenarios/${encodeURIComponent(scenario)}`, { headers })
    if (!result.ok || result.status >= 400) throw new Error(`mock ${action} ${scenario} failed: HTTP ${result.status || result.error}`)
    if (action === "apply") this.appliedScenarios.add(scenario)
    else this.appliedScenarios.delete(scenario)
    writeFileSync(join(this.config.stateDir, "applied-scenarios.json"), JSON.stringify([...this.appliedScenarios]))
  }
}

// ---------------------------------------------------------------------------
// Step execution
// ---------------------------------------------------------------------------

function locate(session, spec, base = null) {
  const page = session.page
  let scope = base ?? page
  if (spec.within) scope = locate(session, spec.within, scope)
  const options = {}
  for (const key of ["exact", "checked", "selected", "expanded", "pressed", "disabled", "level", "includeHidden"]) {
    if (spec[key] !== undefined) options[key] = spec[key]
  }
  const name = spec.name === undefined ? undefined : toNameMatcher(session.expand(spec.name))
  if (name !== undefined) options.name = name
  if (typeof name === "string" && options.exact === undefined) options.exact = true
  let locator
  if (spec.role) locator = scope.getByRole(spec.role, options)
  else if (spec.label) locator = scope.getByLabel(session.expand(spec.label), { exact: spec.exact ?? true })
  else if (spec.placeholder) locator = scope.getByPlaceholder(session.expand(spec.placeholder))
  else if (spec.testId) locator = scope.getByTestId(spec.testId)
  else if (spec.text) locator = scope.getByText(toNameMatcher(session.expand(spec.text)), { exact: spec.exact ?? false })
  else if (spec.css) locator = scope.locator(spec.css)
  else throw new UsageError(`locator needs role, label, placeholder, testId, text or css: ${JSON.stringify(spec)}`)
  if (spec.hasText) locator = locator.filter({ hasText: toNameMatcher(session.expand(spec.hasText)) })
  // Hidden duplicates are common (persisted inactive tab panels render their own copy of a
  // control), so a locator matches visible elements unless the step opts in with includeHidden.
  if (spec.includeHidden !== true) locator = locator.filter({ visible: true })
  if (spec.nth !== undefined) locator = spec.nth === -1 ? locator.last() : locator.nth(spec.nth)
  return locator
}

function stepKind(step) {
  const kinds = ["goto", "click", "fill", "press", "select", "check", "hover", "expect", "expectHidden", "expectUrl", "expectNotUrl", "capture", "mock", "auth", "viewport", "back"]
  const kind = kinds.find((candidate) => step[candidate] !== undefined)
  if (!kind) throw new UsageError(`unknown step: ${JSON.stringify(step)}`)
  return kind
}

function describeStep(kind, step) {
  if (step.label) return step.label
  const value = step[kind]
  if (typeof value === "string") return `${kind} ${value}`
  if (kind === "select") return `select ${value.option} in ${value.combobox}`
  if (kind === "mock") return `mock ${value.apply ? `apply ${value.apply}` : `clear ${value.clear}`}`
  const target = value.name ?? value.label ?? value.text ?? value.testId ?? value.css ?? ""
  return `${kind} ${value.role ?? ""} ${target}`.replace(/\s+/g, " ").trim()
}

async function settle(session, budgetMs) {
  const started = Date.now()
  let quietSince = null
  let loading = []
  while (Date.now() - started < budgetMs) {
    const busy = session.probe.inflight.size
    loading = await session.page.evaluate(loadingMarkersInPage).catch(() => ["(page navigating)"])
    if (busy === 0 && loading.length === 0) {
      quietSince ??= Date.now()
      if (Date.now() - quietSince >= 400) return { ok: true, ms: Date.now() - started }
    } else quietSince = null
    await sleep(100)
  }
  return { ok: false, ms: budgetMs, inflight: session.probe.inflightUrls().slice(0, 10), loading: loading.slice(0, 10) }
}

async function capture(session, name, outDir, options = {}) {
  const page = session.page
  const base = join(outDir, name)
  const artifacts = {}
  const mask = (options.mask ?? []).map((spec) => locate(session, spec))
  await page.screenshot({ path: `${base}.png`, fullPage: options.fullPage ?? false, mask })
  artifacts.screenshot = `${base}.png`
  let unnamed = []
  if (options.aria !== false) {
    const aria = await page.locator("body").ariaSnapshot()
    // Redact anything shaped like a Polyweb project API key or a JWT before it reaches disk.
    const safe = aria.replace(/fs_live_[A-Za-z0-9_-]+/g, "fs_live_<redacted>").replace(/eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/g, "<jwt-redacted>")
    writeFileSync(`${base}.aria.yml`, `# ${page.url()}\n${safe}\n`)
    artifacts.aria = `${base}.aria.yml`
    unnamed = await confirmUnnamed(page, unnamedControls(safe))
  }
  return { artifacts, unnamed }
}

/**
 * Playwright's ARIA snapshot drops accessible names that are very long (for
 * example a card button whose name comes from a long snippet), so a bare
 * `- button:` line is not proof of a missing name. Confirm with Chromium's own
 * accessibility tree: an empty computed name fails, an overlong one warns.
 */
async function confirmUnnamed(page, snapshotLines) {
  if (!snapshotLines.length) return []
  const roles = new Set(["button", "link", "tab", "menuitem", "switch", "combobox", "checkbox", "radio", "option"])
  try {
    const cdp = await page.context().newCDPSession(page)
    const { nodes } = await cdp.send("Accessibility.getFullAXTree")
    await cdp.detach().catch(() => {})
    const out = []
    for (const node of nodes) {
      if (node.ignored || !roles.has(node.role?.value)) continue
      const name = String(node.name?.value ?? "").trim()
      if (!name) out.push({ severity: "fail", check: "empty-accessible-name", detail: `${node.role.value} has no accessible name (Chromium AX tree)` })
      else if (name.length > 250) out.push({ severity: "warn", check: "overlong-accessible-name", detail: `${node.role.value} name is ${name.length} chars: "${name.slice(0, 80)}…"` })
    }
    return out
  } catch {
    return snapshotLines.map((line) => ({ severity: "fail", check: "empty-accessible-name", detail: line }))
  }
}

async function runStep(session, step, ctx) {
  const kind = stepKind(step)
  const value = step[kind]
  const timeout = step.timeout ?? session.config.timeoutMs
  const page = () => session.page
  switch (kind) {
    case "auth":
      await session.use(value)
      return
    case "viewport":
      await session.setViewport(parseViewport(value))
      return
    case "goto": {
      await page().goto(session.expand(value), { waitUntil: "domcontentloaded" })
      await page().waitForLoadState("load", { timeout }).catch(() => {})
      return
    }
    case "back":
      await page().goBack({ waitUntil: "domcontentloaded" })
      return
    case "click":
      await locate(session, value).click({ timeout })
      return
    case "hover":
      await locate(session, value).hover({ timeout })
      return
    case "check":
      await locate(session, value).setChecked(value.value !== false, { timeout })
      return
    case "fill":
      await locate(session, value).fill(session.expand(value.value ?? ""), { timeout })
      return
    case "press":
      if (typeof value === "string") await page().keyboard.press(value)
      else await locate(session, value).press(value.key, { timeout })
      return
    case "select": {
      await locate(session, { role: "combobox", name: value.combobox, within: value.within }).click({ timeout })
      await page().getByRole("option", { name: toNameMatcher(session.expand(value.option)), exact: typeof value.option === "string" && !value.option.startsWith("/") }).click({ timeout })
      return
    }
    case "expect": {
      const locator = locate(session, value)
      if (value.count !== undefined) {
        const deadline = Date.now() + timeout
        let count = await locator.count()
        while (count !== value.count && Date.now() < deadline) {
          await sleep(150)
          count = await locator.count()
        }
        if (count !== value.count) throw new Error(`expected ${value.count} matches, found ${count}`)
        return
      }
      const target = value.nth === undefined ? locator.first() : locator
      await target.waitFor({ state: "visible", timeout })
      if (value.value !== undefined) {
        const expected = session.expand(value.value)
        const deadline = Date.now() + timeout
        let actual = await target.inputValue()
        while (actual !== expected && Date.now() < deadline) {
          await sleep(150)
          actual = await target.inputValue()
        }
        if (actual !== expected) throw new Error(`expected value "${expected}", found "${actual}"`)
      }
      if (value.enabled === true && !(await target.isEnabled())) throw new Error("expected the control to be enabled")
      return
    }
    case "expectHidden":
      await locate(session, value).first().waitFor({ state: "hidden", timeout })
      return
    case "expectUrl":
    case "expectNotUrl": {
      const expected = session.expand(value)
      const want = kind === "expectUrl"
      const deadline = Date.now() + timeout
      while (urlMatches(page().url(), expected) !== want && Date.now() < deadline) await sleep(100)
      if (urlMatches(page().url(), expected) !== want) throw new Error(`URL ${page().url()} ${want ? "does not match" : "still matches"} ${expected}`)
      return
    }
    case "capture": {
      const options = typeof value === "string" ? { name: value } : value
      const result = await capture(session, `${String(ctx.index).padStart(3, "0")}-${slug(options.name)}`, ctx.outDir, options)
      ctx.artifacts = result.artifacts
      ctx.unnamed = result.unnamed
      return
    }
    case "mock":
      if (value.apply) await session.mock("apply", value.apply)
      else await session.mock("clear", value.clear)
      return
    default:
      throw new UsageError(`unsupported step ${kind}`)
  }
}

/** Run steps; each gets settle + telemetry + DOM invariants. Returns step records. */
async function runSteps(session, steps, options) {
  const records = []
  let stopped = false
  for (const step of steps) {
    const kind = stepKind(step)
    const index = options.counter.next++
    const record = { index, section: options.section, viewport: `${session.viewport.width}x${session.viewport.height}`, auth: session.role, kind, label: describeStep(kind, step), ok: true, findings: [] }
    if (stopped && !step.always) {
      record.ok = null
      record.skipped = "an earlier step in this section failed"
      records.push(record)
      continue
    }
    const mark = Date.now()
    const ctx = { index, outDir: options.outDir }
    const started = Date.now()
    try {
      if (!session.contexts.has(session.role) && !["auth", "viewport", "mock"].includes(kind)) await session.use(options.defaultAuth)
      await runStep(session, step, ctx)
    } catch (error) {
      record.error = String(error?.message || error).split("\n")[0].slice(0, 400)
      if (step.optional) record.optionalFailure = true
      else record.ok = false
    }
    if (session.contexts.has(session.role) && !["auth", "viewport", "mock"].includes(kind)) {
      const settled = await settle(session, options.config.settleBudgetMs)
      if (!settled.ok) record.findings.push({ check: "settle-timeout", severity: "fail", detail: `not settled after ${settled.ms}ms; in flight: ${settled.inflight.join(", ") || "none"}; loading: ${settled.loading.join(", ") || "none"}` })
      record.settleMs = settled.ms
      const dom = await session.page.evaluate(invariantsInPage).catch((error) => ({ findings: [{ check: "invariants", severity: "warn", detail: `could not evaluate: ${error.message}` }] }))
      record.findings.push(...dom.findings)
      record.url = session.page.url()
      if (ctx.unnamed?.length) for (const finding of ctx.unnamed) record.findings.push(finding)
      const allow = [...(step.allowHttp ?? []), ...(session.role === "none" ? [{ status: 401, url: "/auth/jwt/refresh" }, { status: 401, url: "/users/me" }] : [])]
      for (const event of session.probe.since(mark)) {
        const { t, ...rest } = event
        if (allowed(event, allow)) record.findings.push({ check: event.kind, ...rest, severity: "allowed" })
        else record.findings.push({ check: event.kind, ...rest })
      }
    }
    record.ms = Date.now() - started
    if (record.findings.some((finding) => finding.severity === "fail")) record.ok = record.ok === false ? false : !step.optional ? false : record.ok
    if (record.ok === false) {
      try {
        const shot = join(options.outDir, `${String(index).padStart(3, "0")}-FAILED-${slug(record.label)}.png`)
        await session.page.screenshot({ path: shot })
        ctx.artifacts = { ...(ctx.artifacts ?? {}), failure: shot }
      } catch {
        // the page may be gone; the record still carries the error
      }
      if (!options.keepGoing) stopped = true
    }
    if (ctx.artifacts) record.artifacts = ctx.artifacts
    records.push(record)
    if (!options.quiet) printStep(record)
  }
  return records
}

function printStep(record) {
  const mark = record.ok === null ? "SKIP" : record.ok ? (record.findings.some((f) => f.severity === "warn") ? "WARN" : " OK ") : "FAIL"
  const where = record.section ? `${record.section} ` : ""
  process.stderr.write(`[${mark}] #${record.index} ${record.viewport} ${where}${record.label}${record.error ? ` — ${record.error}` : ""}\n`)
  for (const finding of record.findings) {
    if (finding.severity === "fail") process.stderr.write(`        ${finding.check}: ${finding.status ? `${finding.status} ${finding.method} ${finding.url} ` : ""}${finding.detail ?? ""}\n`.slice(0, 600))
  }
}

function writeReport(config, command, records, extra = {}) {
  mkdirSync(config.outDir, { recursive: true })
  const failures = records.filter((record) => record.ok === false)
  const warnings = records.flatMap((record) => record.findings.filter((finding) => finding.severity === "warn"))
  const report = {
    tool: "control-polyweb",
    version: VERSION,
    command,
    finishedAt: new Date().toISOString(),
    ui: config.uiUrl,
    api: config.apiUrl,
    mock: config.mockUrl,
    stateDir: config.stateDir,
    summary: { steps: records.length, failed: failures.length, skipped: records.filter((r) => r.ok === null).length, warnings: warnings.length, pass: failures.length === 0 },
    ...extra,
    steps: records,
  }
  writeFileSync(join(config.outDir, "report.json"), JSON.stringify(report, null, 2))
  const lines = [`# control-polyweb ${command}`, "", `- UI: ${config.uiUrl}`, `- Result: ${failures.length === 0 ? "PASS" : "FAIL"} (${records.length} steps, ${failures.length} failed, ${warnings.length} warnings)`, ""]
  for (const record of records) {
    const state = record.ok === null ? "skip" : record.ok ? "ok" : "FAIL"
    lines.push(`- [${state}] #${record.index} ${record.viewport} ${record.section ?? ""} ${record.label}${record.error ? ` — ${record.error}` : ""}`)
    for (const finding of record.findings.filter((f) => f.severity !== "allowed")) lines.push(`  - ${finding.severity} ${finding.check}: ${finding.status ? `${finding.status} ${finding.method} ${finding.url} ` : ""}${String(finding.detail ?? "").slice(0, 300)}`)
    if (record.artifacts) for (const [kind, path] of Object.entries(record.artifacts)) lines.push(`  - ${kind}: ${path}`)
  }
  writeFileSync(join(config.outDir, "summary.md"), `${lines.join("\n")}\n`)
  return report
}

// ---------------------------------------------------------------------------
// The journey: every mapped feature area, desktop viewports
// ---------------------------------------------------------------------------

const r = (role, name, extra = {}) => ({ role, name, ...extra })
const projectNav = { role: "navigation", name: "Project" }
const primaryNav = { role: "navigation", name: "Primary" }
const traceDialog = r("dialog", "Trace detail")
const searchButton = { click: r("button", "Search", { within: { testId: "search-composer" } }) }

function journeySections({ faults }) {
  return [
    {
      name: "auth-workspace",
      steps: [
        { auth: "none" },
        { goto: "/login" },
        { expect: r("heading", "Sign in") },
        { capture: "login" },
        { click: r("link", "Create an account") },
        { expectUrl: "/register" },
        { expect: r("heading", "Create an account") },
        { capture: "register" },
        { goto: "/projects", label: "anonymous protected route redirects to login" },
        { expectUrl: "^/login\\?returnTo=" },
        // The login throttle (src/polyweb/persistence/login_throttle.py: 5 per account+peer,
        // 20 per peer per 15 min, every attempt counts) is shared by every drive on this
        // host, so the failed-login state is proven once per journey, not once per viewport.
        { fill: { label: "Email", value: "nobody@example.com" }, firstViewportOnly: true },
        { fill: { label: "Password", value: "not-the-password" }, firstViewportOnly: true },
        { click: r("button", "Sign in"), allowHttp: [{ status: 400, url: "/auth/jwt/login" }], label: "wrong credentials", firstViewportOnly: true },
        { expect: { role: "alert", hasText: "The email address or the password is not correct." }, firstViewportOnly: true },
        { capture: "login-failed", firstViewportOnly: true },
        { auth: "admin" },
        { goto: "/projects" },
        { expect: r("heading", "Projects") },
        { expect: r("link", "Alpha - Shared team", { within: r("table", "Projects") }) },
        { expect: r("form", "Create project") },
        { capture: "projects" },
        { click: r("link", "Alpha - Shared team", { within: r("table", "Projects") }) },
        { expectUrl: "/p/{alpha}" },
        { expect: r("heading", "Alpha - Shared team") },
        { expect: r("link", "Open playground") },
        { expect: r("link", "API keys", { within: projectNav }) },
        { capture: "project-overview" },
        { goto: "/settings" }, { expectUrl: "/system/providers" },
        { goto: "/usage" }, { expectUrl: "/system/quotas" },
        { goto: "/system/keys" }, { expectUrl: "/account/keys" },
        { goto: "/admin/users" }, { expectUrl: "/projects" },
        { goto: "/providers?tab=keys" }, { expectUrl: "/account/keys" },
        { goto: "/p/{alpha}/settings?tab=keys" }, { expectUrl: "/p/{alpha}/providers" },
        { goto: "/playground" }, { expectUrl: "/p/{alpha}/playground" },
        { goto: "/activity" }, { expectUrl: "/p/{alpha}/activity" },
        { goto: "/" }, { expectUrl: "/p/{alpha}" },
        { goto: "/account" },
        { expect: r("heading", "Account") },
        { click: r("button", "Open user menu") },
        { expect: r("button", "Sign out") },
        { capture: "account-menu" },
        { press: "Escape" },
        { expectHidden: r("button", "Sign out") },
        { auth: "member" },
        { goto: "/p/{alpha}" },
        { expect: r("heading", "Alpha - Shared team") },
        { expect: r("link", "Members", { within: projectNav }) },
        { expectHidden: r("link", "API keys", { within: projectNav }) },
        { expect: r("link", "Projects", { within: primaryNav }) },
        { expectHidden: r("link", "Quotas", { within: primaryNav }) },
        { capture: "member-gates" },
        { goto: "/p/{alpha}/api-keys", label: "member direct URL to API keys" },
        { expectUrl: "/p/{alpha}" },
        { goto: "/system/quotas", label: "member direct URL to Quotas" },
        { expectNotUrl: "/system/quotas" },
      ],
    },
    {
      name: "playground",
      steps: [
        { auth: "admin" },
        { goto: "/p/{alpha}/playground" },
        { expect: r("heading", "Playground") },
        // The Search | Fetch mode is persisted project state, so select Search explicitly.
        { click: r("tab", "Search") },
        { expect: r("tab", "Search", { selected: true }) },
        { click: r("button", "circuit breaker resilience patterns") },
        { expect: { role: "textbox", name: "Search query", value: "circuit breaker resilience patterns" } },
        { select: { combobox: "Provider", option: "Auto" } },
        { ...searchButton, label: "search with Auto routing" },
        { expect: r("region", "Returned results"), timeout: 20_000 },
        { expect: { text: "/Returned results \\(\\d+\\)/" } },
        { capture: "search-auto" },
        { click: r("button", "View details") },
        { expect: traceDialog, timeout: 15_000 },
        { capture: "search-trace-detail" },
        { click: r("button", "Timeline", { within: r("group", "Trace detail views") }) },
        { expect: r("list", "Trace trajectory") },
        { capture: "search-trace-timeline" },
        { press: "Escape" },
        { expectHidden: traceDialog },
        { select: { combobox: "Provider", option: "All providers" } },
        { ...searchButton, label: "search with All providers fan-out" },
        { expect: { text: "/All providers \\(\\d+ fused\\)/" }, timeout: 20_000 },
        { expect: r("list", "Provider latency waterfall") },
        { capture: "search-all-providers" },
        { select: { combobox: "Provider", option: "Tavily" } },
        { ...searchButton, label: "search pinned to Tavily" },
        { expect: r("region", "Returned results"), timeout: 20_000 },
        { capture: "search-tavily" },
        { click: r("tab", "Fetch") },
        { fill: { role: "textbox", name: "URL to fetch", value: "https://example.com/" } },
        { click: r("button", "Fetch"), label: "fetch https://example.com/" },
        { expect: { text: "Parsed markdown" }, timeout: 20_000 },
        { capture: "fetch" },
      ],
    },
    {
      name: "activity",
      steps: [
        { auth: "admin" },
        { goto: "/p/{alpha}/activity" },
        { expect: r("heading", "Activity") },
        { expect: r("table", "Activity") },
        { expect: r("button", "View details", { within: r("table", "Activity"), nth: 0 }) },
        { capture: "activity-list" },
        { click: r("button", "Search", { within: r("group", "Operation") }) },
        { expectUrl: "/p/{alpha}/activity?operation=search" },
        { click: r("button", "Success", { within: r("group", "Outcome") }) },
        { expectUrl: "/p/{alpha}/activity?operation=search&outcome=success" },
        { capture: "activity-filtered" },
        { click: r("button", "All", { within: r("group", "Operation") }) },
        { click: r("button", "All", { within: r("group", "Outcome") }) },
        { expectUrl: "/p/{alpha}/activity" },
        { click: r("button", "/^Show provider responses for /", { nth: 0 }), optional: true },
        { expect: r("button", "/^Hide provider responses for /", { nth: 0, expanded: true }), optional: true },
        { capture: "activity-expanded" },
        { click: r("button", "View details", { within: r("table", "Activity"), nth: 0 }) },
        { expect: traceDialog, timeout: 15_000 },
        { click: r("button", "Timeline", { within: r("group", "Trace detail views") }) },
        { expect: r("list", "Trace trajectory") },
        { capture: "activity-trace-timeline" },
        { press: "Escape" },
        { expectHidden: traceDialog },
        { click: r("button", "Refresh") },
        ...(faults
          ? [
              { mock: { apply: "all-providers-down" } },
              { goto: "/p/{alpha}/playground" },
              { click: r("tab", "Search") },
              { fill: { role: "textbox", name: "Search query", value: "polyweb verify outage probe {run}" } },
              { select: { combobox: "Provider", option: "Auto" } },
              { ...searchButton, label: "search while every provider is down", allowHttp: [{ status: "5xx", url: "/search" }, { status: "4xx", url: "/search" }] },
              { capture: "search-outage" },
              { mock: { clear: "all-providers-down" }, always: true },
              { goto: "/p/{alpha}/activity?outcome=error" },
              { expect: r("table", "Activity") },
              { click: r("button", "View details", { within: r("table", "Activity"), nth: 0 }) },
              { expect: traceDialog, timeout: 15_000 },
              { capture: "activity-error-detail" },
              { press: "Escape" },
            ]
          : []),
      ],
      cleanup: faults ? [{ mock: { clear: "all-providers-down" } }] : [],
    },
    {
      name: "usage-quotas",
      steps: [
        { auth: "admin" },
        { goto: "/p/{alpha}/usage" },
        { expect: r("heading", "Usage") },
        { expect: { text: "Totals by provider" } },
        { expect: r("table", "Usage totals") },
        { capture: "project-usage" },
        { click: r("link", "See every call in Activity") },
        { expectUrl: "/p/{alpha}/activity" },
        { goto: "/system/quotas" },
        { expect: r("heading", "Quotas") },
        { expect: r("heading", "Allowance left") },
        { capture: "quotas" },
        { click: r("button", "/^Credit details for /", { nth: 0 }), optional: true },
        { capture: "quotas-credit-details" },
        { press: "Escape" },
      ],
    },
    {
      name: "providers-vault",
      steps: [
        { auth: "admin" },
        { goto: "/p/{alpha}/providers" },
        { expect: r("heading", "Providers") },
        { expect: r("table", "Search provider order") },
        { capture: "project-providers-search" },
        { click: r("tab", "/^Fetch/", { within: r("tablist", "Provider order operations") }) },
        { expectUrl: "/p/{alpha}/providers?operation=fetch" },
        { expect: r("table", "Fetch provider order") },
        { capture: "project-providers-fetch" },
        { goto: "/system/providers" },
        { expect: r("heading", "Providers") },
        { click: r("button", "Tavily test connection") },
        { expect: r("dialog", "/Test Tavily/") },
        { click: r("button", "Test", { within: r("dialog", "/Test Tavily/") }) },
        { expect: r("button", "Test", { within: r("dialog", "/Test Tavily/"), enabled: true }), timeout: 20_000 },
        { capture: "system-provider-test" },
        { press: "Escape" },
        { goto: "/account/keys" },
        { expect: r("heading", "Keys and pools") },
        { click: r("button", "Pools of dev-tavily") },
        { expect: r("button", "Pools of dev-tavily", { expanded: true }) },
        { capture: "keys-and-pools" },
        { click: r("button", "Actions for dev-tavily") },
        { expect: r("button", "Create pool") },
        { capture: "key-actions-menu" },
        { press: "Escape" },
        { click: r("button", "Add key", { nth: 0 }) },
        { expect: r("dialog", "Add key") },
        { capture: "add-key-dialog" },
        { press: "Escape" },
        { expectHidden: r("dialog", "Add key") },
      ],
    },
    {
      name: "project-admin",
      steps: [
        { auth: "admin" },
        { goto: "/p/{alpha}" },
        { expect: r("heading", "Alpha - Shared team") },
        { expect: r("region", "Usage summary", { nth: 0 }) },
        { capture: "overview" },
        { goto: "/p/{alpha}/settings" },
        { expect: r("heading", "Settings") },
        { click: r("button", "Copy from another project") },
        { expect: r("dialog", "Copy settings") },
        { capture: "settings-copy-dialog" },
        { press: "Escape" },
        { goto: "/p/{alpha}/members" },
        { expect: r("heading", "Members") },
        { expect: r("table", "Members") },
        { expect: { text: "user1@example.com", within: r("table", "Members") } },
        { capture: "members" },
        { goto: "/p/{alpha}/api-keys" },
        { expect: r("heading", "API keys") },
        { fill: { label: "Label", value: "verify-{run}-{vp}" } },
        { click: r("button", "Issue key") },
        { expect: r("dialog", "Your API key is ready"), timeout: 15_000 },
        { capture: { name: "api-key-reveal", aria: false, mask: [{ label: "API key" }, { label: "Claude Code setup" }] } },
        { click: r("button", "Done") },
        { expectHidden: r("dialog", "Your API key is ready") },
        { expect: r("row", "/verify-{run}-{vp}/") },
        { click: r("button", "Actions for verify-{run}-{vp}") },
        { click: r("button", "Revoke key") },
        { expect: r("dialog", "Revoke verify-{run}-{vp}") },
        { click: r("button", "Revoke key", { within: r("dialog", "Revoke verify-{run}-{vp}") }) },
        { expect: { text: "Revoked", within: r("row", "/verify-{run}-{vp}/") } },
        { capture: "api-key-revoked" },
      ],
    },
  ]
}

// ---------------------------------------------------------------------------
// Commands
// ---------------------------------------------------------------------------

async function doctor(config, flags) {
  const checks = []
  const add = (name, ok, detail, level = ok ? "ok" : "fail") => checks.push({ name, level, detail })

  const health = await http("GET", `${config.apiUrl}/health`)
  add("api-health", health.status === 200 && jsonOf(health.text)?.status === "ok", `${config.apiUrl}/health -> ${health.status || health.error} ${health.text.slice(0, 60)}`)
  const openapi = await http("GET", `${config.apiUrl}/openapi.json`)
  const info = jsonOf(openapi.text)?.info
  add("api-build", openapi.status === 200, info ? `${info.title} ${info.version}` : `openapi.json -> ${openapi.status || openapi.error}`, openapi.status === 200 ? "ok" : "warn")

  if (config.stack === "dev") {
    const mock = await http("GET", `${config.mockUrl}/_mock/health`)
    const body = jsonOf(mock.text)
    add("provider-mock", mock.status === 200 && body?.status === "ok" && body?.seeded === true, `${config.mockUrl}/_mock/health -> ${mock.status || mock.error}${body ? ` seeded=${body.seeded} providers=${(body.providers ?? []).length}` : ""}`)
    const scenariosFile = join(config.stateDir, "applied-scenarios.json")
    const stranded = existsSync(scenariosFile) ? JSON.parse(readFileSync(scenariosFile, "utf8")) : []
    add("mock-faults", stranded.length === 0, stranded.length ? `scenarios left applied by an earlier run: ${stranded.join(", ")} (run control-polyweb cleanup)` : "no stranded scenarios", stranded.length ? "fail" : "ok")
  }

  try {
    const rows = execFileSync("docker", ["ps", "--filter", `label=com.docker.compose.project=${config.composeProject}`, "--format", "{{.Label \"com.docker.compose.service\"}}\t{{.Ports}}\t{{.Status}}"], { encoding: "utf8", timeout: 8000 }).trim().split("\n").filter(Boolean)
    const api = rows.find((row) => row.startsWith("api\t"))
    add("stack-owns-api-port", !!api && api.includes(`127.0.0.1:${config.apiPort}->8001`) && /healthy/.test(api), api ? api.replace(/\t/g, " | ") : `no api container in compose project ${config.composeProject} (scripts/linux/stack.sh ${config.stack} up)`)
    if (config.stack === "dev") {
      const mock = rows.find((row) => row.startsWith("provider-mock\t"))
      add("stack-owns-mock-port", !!mock && mock.includes(`127.0.0.1:${config.mockPort}->8212`), mock ? mock.replace(/\t/g, " | ") : `no provider-mock container in ${config.composeProject}`)
    }
  } catch (error) {
    add("stack-owns-api-port", false, `docker ps unavailable (${error.code ?? error.message}); port ownership not verified`, "warn")
  }

  const ui = await http("GET", `${config.uiUrl}/`)
  add("ui-dev-server", ui.status === 200 && ui.text.includes('id="root"'), `${config.uiUrl}/ -> ${ui.status || ui.error}`)
  const vite = await http("GET", `${config.uiUrl}/@vite/client`)
  add("ui-is-vite-dev", vite.status === 200, `@vite/client -> ${vite.status || vite.error}`, vite.status === 200 ? "ok" : "warn")
  const proxy = await http("GET", `${config.uiUrl}/users/me`)
  add("ui-proxies-to-api", proxy.status === 401 && proxy.type.includes("json"), `${config.uiUrl}/users/me -> ${proxy.status || proxy.error} ${proxy.type} (expect 401 JSON from the API)`)
  try {
    const listing = execFileSync("ss", ["-ltnpH"], { encoding: "utf8", timeout: 5000 })
    const line = listing.split("\n").find((row) => row.split(/\s+/)[3]?.endsWith(`:${config.uiPort}`))
    const pid = line ? /pid=(\d+)/.exec(line)?.[1] : undefined
    if (pid) {
      const cwd = readlinkSync(`/proc/${pid}/cwd`)
      const environ = readFileSync(`/proc/${pid}/environ`, "utf8").split("\0")
      const backend = environ.find((entry) => entry.startsWith("VITE_BACKEND_URL="))
      const ours = cwd === UI_DIR
      add("ui-owned-by-this-checkout", ours && !backend, `pid ${pid} cwd ${cwd}${backend ? ` ${backend}` : ""}`, ours ? (backend ? "warn" : "ok") : "fail")
    } else add("ui-owned-by-this-checkout", false, `no listener pid visible for :${config.uiPort}`, "warn")
  } catch {
    add("ui-owned-by-this-checkout", false, "ss or /proc unavailable; UI ownership not verified", "warn")
  }

  if (flags["no-login"] !== true && health.status === 200) {
    const form = new URLSearchParams({ username: config.accounts.admin, password: config.password })
    // Node's fetch (undici) always sends `Sec-Fetch-Mode: cors`. The API counts
    // that as browser evidence (src/polyweb/infrastructure/browser_auth.py), so a
    // bare form login is rejected with 403 "browser request rejected". Send the
    // same browser contract as the dashboard (polyweb-ui/src/shared/api/client.ts):
    // the UI's exact Origin plus `X-Polyweb-Client: browser`. This also proves the
    // UI origin is in POLYWEB_AUTH_BROWSER_ORIGINS.
    const uiOrigin = new URL(config.uiUrl).origin
    const login = await http("POST", `${config.apiUrl}/auth/jwt/login`, { headers: { "Content-Type": "application/x-www-form-urlencoded", Origin: uiOrigin, "X-Polyweb-Client": "browser" }, body: form.toString() })
    const hint = login.status === 403 ? ` (is ${uiOrigin} listed in POLYWEB_AUTH_BROWSER_ORIGINS?)` : ""
    add("seeded-login", login.status === 200 && !!jsonOf(login.text)?.access_token, `${config.accounts.admin} via Origin ${uiOrigin} -> ${login.status || login.error}${login.status === 200 ? "" : ` ${login.text.slice(0, 80)}${hint}`}`)
  }

  try {
    const { chromium, from } = loadPlaywright()
    const exe = chromium.executablePath()
    add("playwright", existsSync(exe), `${from.replace(REPO_ROOT, ".")} chromium ${existsSync(exe) ? "present" : `missing at ${exe} (pnpm exec playwright install chromium in polyweb-ui)`}`)
  } catch (error) {
    add("playwright", false, error.message)
  }

  const lock = join(config.stateDir, "driver.lock")
  const lockPid = existsSync(lock) ? Number(readFileSync(lock, "utf8")) : 0
  add("driver-lock", !(lockPid && pidAlive(lockPid)), lockPid && pidAlive(lockPid) ? `pid ${lockPid} is driving this UI now` : "free", lockPid && pidAlive(lockPid) ? "fail" : "ok")
  const states = ["admin", "member"].map((role) => `${role}:${existsSync(join(config.stateDir, `${role}.storage.json`)) ? "cached" : "none"}`)
  add("auth-state", true, `${config.stateDir} (${states.join(", ")})`)

  const failed = checks.filter((check) => check.level === "fail")
  const result = { ok: failed.length === 0, stack: config.stack, composeProject: config.composeProject, ui: config.uiUrl, api: config.apiUrl, mock: config.mockUrl, checks }
  if (config.json) process.stdout.write(`${JSON.stringify(result, null, 2)}\n`)
  else {
    for (const check of checks) process.stdout.write(`${check.level === "ok" ? " ok " : check.level === "warn" ? "warn" : "FAIL"}  ${check.name.padEnd(26)} ${check.detail}\n`)
    process.stdout.write(`${result.ok ? "doctor: healthy" : `doctor: ${failed.length} check(s) failed`} (${config.composeProject})\n`)
  }
  return result.ok ? 0 : 3
}

async function withSession(config, viewport, body) {
  const session = new Session(config, viewport)
  await session.start()
  try {
    return await body(session)
  } finally {
    await session.stop()
  }
}

async function visit(config, flags, target) {
  if (!target) throw new UsageError("visit needs a route such as /p/{alpha}/activity or a full URL")
  const viewport = parseViewport(flags.viewport)
  const auth = String(flags.auth ?? "admin")
  const steps = [{ auth }, { goto: target }, { capture: `visit-${slug(target)}` }]
  const records = await withSession(config, viewport, (session) => runSteps(session, steps, { config, outDir: config.outDir, counter: { next: 1 }, section: "visit", defaultAuth: auth, keepGoing: true }))
  return finish(config, "visit", records)
}

function readSteps(argument) {
  if (!argument) throw new UsageError("run needs a steps file or inline JSON")
  const text = existsSync(argument) ? readFileSync(argument, "utf8") : argument
  const parsed = jsonOf(text)
  if (parsed === null) throw new UsageError("steps are not valid JSON")
  return Array.isArray(parsed) ? { steps: parsed } : parsed
}

async function run(config, flags, argument) {
  const plan = readSteps(argument)
  const viewport = parseViewport(flags.viewport ?? plan.viewport)
  const auth = String(flags.auth ?? plan.auth ?? "admin")
  const records = await withSession(config, viewport, (session) => runSteps(session, plan.steps, { config, outDir: config.outDir, counter: { next: 1 }, section: plan.section ?? "run", defaultAuth: auth, keepGoing: flags["keep-going"] === true }))
  return finish(config, "run", records)
}

async function journey(config, flags) {
  const viewports = String(flags.viewports ?? "1440x900,1024x768").split(",").map(parseViewport)
  const only = flags.only ? new Set(String(flags.only).split(",")) : null
  const sections = journeySections({ faults: flags["no-faults"] !== true && config.stack === "dev" }).filter((section) => !only || only.has(section.name))
  if (sections.length === 0) throw new UsageError("--only matched no section (auth-workspace, playground, activity, usage-quotas, providers-vault, project-admin)")
  const counter = { next: 1 }
  const records = await withSession(config, viewports[0], async (session) => {
    const all = []
    for (const [viewportIndex, viewport] of viewports.entries()) {
      await session.setViewport(viewport)
      for (const section of sections) {
        mkdirSync(config.outDir, { recursive: true })
        const steps = section.steps.filter((step) => viewportIndex === 0 || !step.firstViewportOnly)
        all.push(...(await runSteps(session, steps, { config, outDir: config.outDir, counter, section: section.name, defaultAuth: "admin", keepGoing: flags["keep-going"] === true })))
        for (const step of section.cleanup ?? []) {
          try {
            await runStep(session, step, { index: 0, outDir: config.outDir })
          } catch {
            // cleanup is best effort; doctor reports stranded scenarios
          }
        }
      }
    }
    return all
  })
  return finish(config, "journey", records, { sections: sections.map((section) => section.name), viewports: viewports.map((v) => `${v.width}x${v.height}`) })
}

function finish(config, command, records, extra) {
  const report = writeReport(config, command, records, extra)
  const line = `${report.summary.pass ? "PASS" : "FAIL"} ${command}: ${report.summary.steps} steps, ${report.summary.failed} failed, ${report.summary.warnings} warnings -> ${config.outDir}/report.json`
  if (config.json) process.stdout.write(`${JSON.stringify(report.summary)}\n`)
  process.stdout.write(`${line}\n`)
  return report.summary.pass ? 0 : 1
}

async function projects(config, flags) {
  const auth = String(flags.auth ?? "admin")
  return withSession(config, parseViewport(flags.viewport), async (session) => {
    await session.use(auth)
    process.stdout.write(`${JSON.stringify(session.projects.get(auth), null, 2)}\n`)
    return 0
  })
}

async function cleanup(config) {
  const done = []
  const scenariosFile = join(config.stateDir, "applied-scenarios.json")
  if (existsSync(scenariosFile)) {
    const token = mockAdminToken()
    for (const scenario of JSON.parse(readFileSync(scenariosFile, "utf8"))) {
      const result = await http("DELETE", `${config.mockUrl}/_mock/scenarios/${encodeURIComponent(scenario)}`, { headers: token ? { Authorization: `Bearer ${token}` } : {} })
      done.push(`cleared mock scenario ${scenario}: HTTP ${result.status || result.error}`)
    }
  }
  const lock = join(config.stateDir, "driver.lock")
  const lockPid = existsSync(lock) ? Number(readFileSync(lock, "utf8")) : 0
  if (lockPid && pidAlive(lockPid)) {
    process.stderr.write(`control-polyweb pid ${lockPid} is still running; leaving ${config.stateDir} in place\n`)
    return 1
  }
  if (existsSync(config.stateDir)) {
    rmSync(config.stateDir, { recursive: true, force: true })
    done.push(`removed auth state ${config.stateDir}`)
  }
  done.push("evidence directories (/tmp/polyweb-verify-*) are kept")
  process.stdout.write(`${done.join("\n")}\n`)
  return 0
}

const USAGE = `control-polyweb ${VERSION} — drive the Polyweb dashboard and capture evidence

  doctor   [--json] [--no-login] [--stack dev|npd]
  visit    <route-or-url> [--auth admin|member|none] [--viewport 1440x900] [--out DIR]
  run      <steps.json | inline-json> [--auth admin] [--viewport 1440x900] [--out DIR] [--keep-going]
  journey  [--viewports 1440x900,1024x768] [--only auth-workspace,playground,activity,usage-quotas,providers-vault,project-admin] [--no-faults] [--keep-going] [--out DIR]
  projects [--auth admin|member]
  cleanup

Common: --base-url URL --api-url URL --mock-url URL --headed --settle-ms 8000 --slow-ms 2000 --json
        --video (visit, run: record <out>/video-<role>.webm) --timeout-ms 10000 (default wait; raise on a loaded host)
Routes accept {alpha} {beta} {gamma} (seeded project ids for the current auth) and {run} (run id).
Evidence defaults to /tmp/polyweb-verify-<timestamp>; auth state lives in /tmp/polyweb-verify-state/<ui-port>.
`

async function main() {
  const [command, ...rest] = process.argv.slice(2)
  const { positional, flags } = parseArgs(rest)
  if (!command || command === "help" || flags.help) {
    process.stdout.write(USAGE)
    return command ? 0 : 2
  }
  const config = buildConfig(flags)
  switch (command) {
    case "doctor":
      return doctor(config, flags)
    case "visit":
      return visit(config, flags, positional[0])
    case "run":
      return run(config, flags, positional[0])
    case "journey":
      return journey(config, flags)
    case "projects":
      return projects(config, flags)
    case "cleanup":
      return cleanup(config)
    default:
      throw new UsageError(`unknown command ${command}\n\n${USAGE}`)
  }
}

main().then(
  (code) => process.exit(code),
  (error) => {
    process.stderr.write(`control-polyweb: ${error instanceof UsageError ? "" : "error: "}${error?.message ?? error}\n`)
    process.exit(error instanceof UsageError ? 2 : 1)
  }
)
