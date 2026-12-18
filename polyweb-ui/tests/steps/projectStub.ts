import type { Page, Route } from "@playwright/test"
import { SYSTEM_ADMIN_PERMISSIONS } from "./accountStub"
import {
  recordTraceDetailRequest,
  recordTraceListRequest,
  setExecutionGate,
  traceDetailFailureMessage,
  traceListFailureMessage,
} from "./backendStub"
import {
  ALPHA_PROJECT_ID,
  BETA_PROJECT_ID,
  projectProviders,
  projectTraceDetail,
  projectTraceList,
  projectUsage,
  resetProjectActivityStub,
} from "./projectActivityStub"
import { installProviderConfigRoutes, resetProviderConfigStub } from "./providerConfigStub"
import { installVaultRoutes, resetVaultStub, vaultOwner } from "./vaultStub"

/**
 * In-memory projects backend for project-shell and project API key scenarios.
 *
 * The state lives at module level so two tabs of one browser context share it.
 * Accounts carry no role: system authority is the system permission list of
 * the signed-in account (GET /api/v1/system/access), and project authority is
 * computed from live project role assignments with a fixture copy of the
 * backend's built-in role table (test-side only), served as the project access
 * descriptor (GET /api/v1/projects/{id}/access).
 *
 * Project API keys mirror the backend contract (TASK-000041): issue and rotate
 * answer 201 with the raw key once, the list never carries a raw key, revoke
 * answers 204, rotating an inactive or already rotated key answers
 * 409 {"detail": {"code": "API_KEY_INACTIVE"}}, an omitted `expires_at` on issue
 * means +90 days and an explicit null means no expiration. Stub raw keys are
 * obviously fake (`fs_live_stubprefixNN_FAKE...`).
 *
 * Project reads of U2 (TASK-000047) follow the same membership rule: traces
 * (traces.read), usage and dashboard (usage.read) and the provider view
 * (providers.read) answer 404 for a non-member and 403 without the
 * permission; their data comes from projectActivityStub.ts. POST /search and
 * POST /fetch resolve their `project_id` through the gate installed here.
 */

export const ALPHA_ID = ALPHA_PROJECT_ID
export const BETA_ID = BETA_PROJECT_ID
export const GAMMA_ID = "cccccccc-3333-4333-8333-cccccccccccc"
export const USER_ID = "33333333-3333-4333-8333-333333333333"
const PEER_ID = "44444444-4444-4444-8444-444444444444"

const DAY_MS = 86_400_000
const DEFAULT_LIFETIME_DAYS = 90
const DEFAULT_OVERLAP_SECONDS = 86_400
const MAX_OVERLAP_SECONDS = 604_800
const API_KEY_SCOPES = ["fetch.execute", "search.execute"] as const

/** Fixture copy of the backend's built-in project roles (models/projects.py). */
const ROLE_PERMISSIONS: Record<string, string[]> = {
  project_admin: [
    "project.read",
    "project.archive",
    "members.read",
    "members.manage",
    "roles.assign",
    "settings.read",
    "settings.write",
    "settings.copy",
    "providers.read",
    "providers.configure",
    "providers.supply",
    "credentials.manage_private",
    "tokens.manage",
    "routing.write",
    "traces.read",
    "usage.read",
    "search.execute",
    "fetch.execute",
  ],
  project_member: [
    "project.read",
    "members.read",
    "settings.read",
    "providers.read",
    "traces.read",
    "usage.read",
    "search.execute",
    "fetch.execute",
  ],
  routing_editor: ["project.read", "settings.read", "providers.read", "routing.write"],
  provider_editor: [
    "project.read",
    "settings.read",
    "providers.read",
    "providers.configure",
    "credentials.manage_private",
  ],
  token_manager: ["project.read", "tokens.manage"],
}

interface StubMember {
  user_id: string
  email: string
  status: "active" | "suspended"
  roles: string[]
  version: number
  permissions?: number
}

interface StubApiKey {
  id: string
  project_id: string
  label: string
  prefix: string
  scopes: string[]
  created_by: string
  created_at: string
  expires_at: string | null
  revoked_at: string | null
  last_used_at: string | null
  rotated_from_id: string | null
  /** Insertion order, for a stable newest-first list at equal timestamps. */
  seq: number
}

interface StubProject {
  id: string
  name: string
  status: "active" | "archived"
  members: StubMember[]
  apiKeys: StubApiKey[]
}

interface StubCacheEntry {
  entry_id: string; kind: "search" | "fetch"; label: string; scope: string; provider: string; category: "realtime" | "dynamic" | "semi_static" | "evergreen"
  sub_category: string | null; pinned: boolean; hit_count: number; payload_bytes: number; age_seconds: number; cached_limit: number | null; max_chars: number | null; created_at: string; expires_at: string; last_accessed_at: string
}
const projectCacheEntries: Record<string, StubCacheEntry[]> = {}
/** Hours each usage window spans in a stubbed cache metrics read; `all` reports the longest metrics window. */
const CACHE_WINDOW_HOURS: Readonly<Record<string, number>> = { "24h": 24, "7d": 168, "30d": 720, "90d": 2160, all: 2160 }
function seedProjectCacheEntries(): void {
  for (const key of Object.keys(projectCacheEntries)) delete projectCacheEntries[key]
  projectCacheEntries[ALPHA_ID] = [
    { entry_id: "e1a1b2c3d4e5", kind: "search", label: "python asyncio guide", scope: "project", provider: "tavily", category: "semi_static", sub_category: null, pinned: false, hit_count: 9, payload_bytes: 1024, age_seconds: 120, cached_limit: 5, max_chars: null, created_at: "2026-12-13T10:00:00Z", expires_at: "2026-12-13T11:00:00Z", last_accessed_at: "2026-12-13T10:58:00Z" },
    { entry_id: "e2f6a7b8c9d0", kind: "fetch", label: "https://docs.python.org/3/library/asyncio.html", scope: "project", provider: "exa", category: "evergreen", sub_category: null, pinned: true, hit_count: 6, payload_bytes: 1024, age_seconds: 60, cached_limit: null, max_chars: 4000, created_at: "2026-12-13T10:30:00Z", expires_at: "2026-12-14T10:30:00Z", last_accessed_at: "2026-12-13T10:59:00Z" },
  ]
}

interface ProjectStubState {
  /** Email of the signed-in account; empty means no memberships resolve. */
  userEmail: string
  /** Account id the signed-in session reports from GET /users/me. */
  accountId: string
  /** System-scope permission list of the signed-in account. */
  systemPermissions: string[]
  projects: StubProject[]
  /** Delay in ms applied to the Alpha members read (rapid-switch scenario). */
  alphaMembersDelayMs: number
  apiKeySeq: number
}

const state: ProjectStubState = {
  userEmail: "",
  accountId: USER_ID,
  systemPermissions: [],
  projects: [],
  alphaMembersDelayMs: 0,
  apiKeySeq: 0,
}

/**
 * Evidence of the API key wire traffic for assertions. Request bodies are the
 * parsed JSON the UI sent; `rawKeys` holds the fake raw keys the stub revealed,
 * newest last, so a scenario can prove a key was shown once and then left the
 * page and the browser storage.
 */
export const apiKeyTraffic: {
  issueBodies: Record<string, unknown>[]
  rotateBodies: Record<string, unknown>[]
  revokedIds: string[]
  rawKeys: string[]
} = { issueBodies: [], rotateBodies: [], revokedIds: [], rawKeys: [] }

export function resetProjectStub(): void {
  state.userEmail = ""
  state.accountId = USER_ID
  state.systemPermissions = []
  resetProjectActivityStub()
  resetProviderConfigStub()
  resetVaultStub()
  seedProjectCacheEntries()
  projectReadTraffic.length = 0
  state.alphaMembersDelayMs = 0
  state.apiKeySeq = 0
  apiKeyTraffic.issueBodies.length = 0
  apiKeyTraffic.rotateBodies.length = 0
  apiKeyTraffic.revokedIds.length = 0
  apiKeyTraffic.rawKeys.length = 0
  state.projects = [
    {
      id: ALPHA_ID,
      name: "Alpha",
      status: "active",
      members: [
        { user_id: USER_ID, email: "", status: "active", roles: ["project_member"], version: 1 },
        {
          user_id: PEER_ID,
          email: "alpha-peer@example.com",
          status: "active",
          roles: ["project_member"],
          version: 1,
        },
      ],
      apiKeys: [],
    },
    { id: BETA_ID, name: "Beta", status: "active", members: [], apiKeys: [] },
  ]
}

/** Point the stub at one signed-in account email and its system permissions. */
export function setProjectStubAccount(
  email: string,
  systemPermissions: readonly string[] = [],
  accountId: string = USER_ID
): void {
  state.userEmail = email
  state.accountId = accountId
  state.systemPermissions = [...systemPermissions]
  for (const project of state.projects) {
    for (const member of project.members) {
      if (member.email === "") {
        member.email = email
        member.user_id = accountId
      }
    }
  }
}

/** Account id of the signed-in session (the owner of persisted playground keys). */
export function projectStubAccountId(): string {
  return state.accountId
}

/** Id of one stub project by its name. */
export function projectStubId(projectName: string): string {
  const project = state.projects.find((p) => p.name === projectName)
  if (project === undefined) throw new Error(`unknown stub project ${projectName}`)
  return project.id
}

/** Grant the signed-in account the system administrator permission set. */
export function setProjectStubSystemAdmin(): void {
  state.systemPermissions = [...SYSTEM_ADMIN_PERMISSIONS]
}

/** Ensure the signed-in account holds exactly these roles in one project. */
export function setProjectStubRoles(projectName: string, roles: string[]): void {
  const project = state.projects.find((p) => p.name === projectName)
  if (project === undefined) return
  const member = project.members.find((m) => m.email === state.userEmail)
  if (member === undefined) {
    project.members.push({
      user_id: state.accountId,
      email: state.userEmail,
      status: "active",
      roles,
      version: 1,
    })
    return
  }
  member.roles = roles
  member.version += 1
}

/** Remove every membership of one account, keeping its stub identity. */
export function clearProjectStubMemberships(email: string): void {
  for (const project of state.projects) {
    project.members = project.members.filter((m) => m.email !== email)
  }
}

/** Rename one stub project (long-name visual scenarios). */
export function renameProjectStub(projectName: string, newName: string): void {
  const project = state.projects.find((p) => p.name === projectName)
  if (project === undefined) throw new Error(`unknown stub project ${projectName}`)
  project.name = newName
}

/** Remove the signed-in account's membership of one project. */
export function removeProjectStubMember(projectName: string, email: string): void {
  const project = state.projects.find((p) => p.name === projectName)
  if (project === undefined) return
  project.members = project.members.filter((m) => m.email !== email)
}

function nextKeyMaterial(): { id: string; prefix: string; raw: string; seq: number } {
  state.apiKeySeq += 1
  const seq = state.apiKeySeq
  const nn = String(seq).padStart(2, "0")
  const prefix = `stubprefix${nn}`
  return {
    id: `dddddddd-0000-4000-8000-${String(seq).padStart(12, "0")}`,
    prefix,
    // 43 characters after the separator, like token_urlsafe(32); plainly fake.
    raw: `fs_live_${prefix}_${"FAKE".repeat(10)}${nn}X`,
    seq,
  }
}

/**
 * Seed one existing key in a project, created by the signed-in account.
 * `expiresInDays` null means no expiration; `lastUsedMinutesAgo` null means
 * never used.
 */
export function seedProjectStubApiKey(
  projectName: string,
  label: string,
  options: { expiresInDays?: number | null; lastUsedMinutesAgo?: number | null } = {}
): void {
  const project = state.projects.find((p) => p.name === projectName)
  if (project === undefined) throw new Error(`unknown stub project ${projectName}`)
  const material = nextKeyMaterial()
  const now = Date.now()
  const createdAt = now - 2 * DAY_MS + material.seq * 1000
  const expiresInDays = options.expiresInDays === undefined ? 30 : options.expiresInDays
  const lastUsed = options.lastUsedMinutesAgo === undefined ? 5 : options.lastUsedMinutesAgo
  project.apiKeys.push({
    id: material.id,
    project_id: project.id,
    label,
    prefix: material.prefix,
    scopes: [...API_KEY_SCOPES],
    created_by: USER_ID,
    created_at: new Date(createdAt).toISOString(),
    expires_at: expiresInDays === null ? null : new Date(now + expiresInDays * DAY_MS).toISOString(),
    revoked_at: null,
    last_used_at: lastUsed === null ? null : new Date(now - lastUsed * 60_000).toISOString(),
    rotated_from_id: null,
    seq: material.seq,
  })
}

/** Release latch of the held Alpha members response (rapid-switch scenario). */
let alphaMembersRelease: (() => void) | null = null

/** Hold the Alpha members response open until released by the test. */
export function holdProjectStubMembers(projectName: string): void {
  if (projectName === "Alpha") state.alphaMembersDelayMs = -1
}

/** Release a held members response; a no-op when none is held. */
export function releaseProjectStubMembers(): void {
  alphaMembersRelease?.()
  alphaMembersRelease = null
}

/** Delay the Alpha members response for the rapid-switch scenario. */
export function delayProjectStubMembers(projectName: string, ms: number): void {
  if (projectName === "Alpha") state.alphaMembersDelayMs = ms
}

function projectOf(url: URL): StubProject | null {
  const match = /^\/api\/v1\/projects\/([0-9a-f-]{36})(\/.*)?$/.exec(url.pathname)
  if (match === null) return null
  return state.projects.find((p) => p.id === match[1]) ?? null
}

function memberOf(project: StubProject): StubMember | null {
  return (
    project.members.find(
      (m) => m.email === state.userEmail && m.status === "active"
    ) ?? null
  )
}

function permissionsOf(member: StubMember | null): string[] {
  if (member === null) return []
  const permissions = new Set<string>()
  for (const role of member.roles) {
    for (const permission of ROLE_PERMISSIONS[role] ?? []) permissions.add(permission)
  }
  if (member.permissions !== undefined && !member.roles.includes("project_admin")) {
    for (const [bit, action] of MEMBER_BITS) {
      if ((member.permissions & bit) !== 0) permissions.add(action)
      else permissions.delete(action)
    }
  }
  return [...permissions].sort()
}

function defaultProjectOwner(project: StubProject): { user_id: string; email: string } | null {
  const member = memberOf(project)
  return member?.roles.includes("project_admin") ? { user_id: member.user_id, email: member.email } : null
}

function projectPermissions(project: StubProject, member: StubMember): string[] {
  const permissions = new Set(permissionsOf(member))
  const owner = vaultOwner(project.id, defaultProjectOwner(project))
  if (member.user_id === owner?.user_id) permissions.add("providers.supply")
  else permissions.delete("providers.supply")
  return [...permissions].sort()
}

const MEMBER_BITS: ReadonlyArray<readonly [number, string]> = [
  [1, "search.execute"], [2, "fetch.execute"], [4, "traces.read"], [8, "usage.read"],
  [16, "settings.write"], [32, "settings.copy"], [64, "providers.configure"], [128, "tokens.manage"],
]

function memberWire(project: StubProject, member: StubMember): Record<string, unknown> {
  const admin = member.roles.includes("project_admin")
  const owner = vaultOwner(project.id, defaultProjectOwner(project))
  return {
    project_id: project.id, user_id: member.user_id, email: member.email, status: member.status,
    roles: [...member.roles].sort(), version: member.version,
    role: admin ? "admin" : "developer",
    permissions: (member.permissions ?? (admin ? 255 : 15)) | (owner?.user_id === member.user_id ? 32768 : 0),
    provider_owner: owner?.user_id === member.user_id,
    account_active: true,
  }
}

function applyMemberChange(member: StubMember, change: Record<string, unknown>): void {
  if (change.status === "active" || change.status === "suspended") member.status = change.status
  if (change.role === "admin" || change.role === "project_admin") member.roles = ["project_admin"]
  if (change.role === "developer" || change.role === "project_member") member.roles = ["project_member"]
  if (typeof change.permissions === "number") member.permissions = change.permissions & 255
  member.version += 1
}

function lastAdminConflict(project: StubProject, changes: Array<{ member: StubMember; change: Record<string, unknown> }>): boolean {
  return !project.members.some((member) => {
    const change = changes.find((entry) => entry.member === member)?.change
    const role = change?.role ?? (member.roles.includes("project_admin") ? "admin" : "developer")
    return (change?.status ?? member.status) === "active" && (role === "admin" || role === "project_admin")
  })
}

async function json(route: Route, body: unknown, status = 200): Promise<void> {
  await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) })
}

async function empty(route: Route, status: number): Promise<void> {
  await route.fulfill({ status, body: "" })
}

async function conflict(route: Route, code: string, message: string): Promise<void> {
  await json(route, { detail: { code, message } }, 409)
}

function projectWire(project: StubProject): Record<string, unknown> {
  return {
    id: project.id,
    account_id: "00000000-0000-4000-8000-000000000001",
    name: project.name,
    slug: project.name.toLowerCase(),
    status: project.status,
    created_by: USER_ID,
    created_at: "2026-01-01T00:00:00Z",
    version: 1,
  }
}

function keyStatus(key: StubApiKey, now: number): "active" | "expired" | "revoked" {
  if (key.revoked_at !== null) return "revoked"
  if (key.expires_at !== null && Date.parse(key.expires_at) <= now) return "expired"
  return "active"
}

function keyWire(key: StubApiKey, now: number): Record<string, unknown> {
  return {
    id: key.id,
    project_id: key.project_id,
    label: key.label,
    prefix: key.prefix,
    scopes: [...key.scopes].sort(),
    created_by: key.created_by,
    created_at: key.created_at,
    expires_at: key.expires_at,
    revoked_at: key.revoked_at,
    last_used_at: key.last_used_at,
    rotated_from_id: key.rotated_from_id,
    status: keyStatus(key, now),
  }
}

async function oneTime(route: Route, body: Record<string, unknown>): Promise<void> {
  await route.fulfill({
    status: 201,
    contentType: "application/json",
    headers: { "Cache-Control": "no-store" },
    body: JSON.stringify(body),
  })
}

function readBody(route: Route): Record<string, unknown> | null {
  const raw = route.request().postData()
  if (raw === null || raw === "") return {}
  try {
    const parsed: unknown = JSON.parse(raw)
    return parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null
  } catch {
    return null
  }
}

/** Resolve an explicit `expires_at`: null stays null, a string must be a future instant. */
function explicitExpiry(value: unknown, now: number): { ok: true; value: string | null } | { ok: false } {
  if (value === null) return { ok: true, value: null }
  if (typeof value !== "string") return { ok: false }
  const at = Date.parse(value)
  if (Number.isNaN(at) || at <= now) return { ok: false }
  return { ok: true, value: new Date(at).toISOString() }
}

async function handleIssue(route: Route, project: StubProject, held: string[]): Promise<void> {
  const body = readBody(route)
  if (body === null) return json(route, { detail: "invalid body" }, 422)
  apiKeyTraffic.issueBodies.push(body)
  const label = typeof body.label === "string" ? body.label : ""
  if (label.length < 1 || label.length > 100) return json(route, { detail: "invalid label" }, 422)
  const scopes =
    body.scopes === undefined ? [...API_KEY_SCOPES] : Array.isArray(body.scopes) ? body.scopes : null
  if (
    scopes === null ||
    scopes.length === 0 ||
    scopes.some((s) => typeof s !== "string" || !(API_KEY_SCOPES as readonly string[]).includes(s))
  ) {
    return json(route, { detail: "invalid scopes" }, 422)
  }
  if (scopes.some((s) => !held.includes(s as string))) return empty(route, 403)
  if (project.status === "archived") {
    return conflict(route, "PROJECT_ARCHIVED", "archived projects cannot issue API keys")
  }
  const now = Date.now()
  let expiresAt: string | null
  if (!("expires_at" in body)) {
    expiresAt = new Date(now + DEFAULT_LIFETIME_DAYS * DAY_MS).toISOString()
  } else {
    const resolved = explicitExpiry(body.expires_at, now)
    if (!resolved.ok) return json(route, { detail: "expires_at must be in the future" }, 422)
    expiresAt = resolved.value
  }
  const material = nextKeyMaterial()
  const key: StubApiKey = {
    id: material.id,
    project_id: project.id,
    label,
    prefix: material.prefix,
    scopes: [...new Set(scopes as string[])].sort(),
    created_by: USER_ID,
    created_at: new Date(now).toISOString(),
    expires_at: expiresAt,
    revoked_at: null,
    last_used_at: null,
    rotated_from_id: null,
    seq: material.seq,
  }
  project.apiKeys.push(key)
  apiKeyTraffic.rawKeys.push(material.raw)
  return oneTime(route, { ...keyWire(key, now), key: material.raw })
}

async function handleRotate(
  route: Route,
  project: StubProject,
  keyId: string,
  held: string[]
): Promise<void> {
  const old = project.apiKeys.find((k) => k.id === keyId)
  if (old === undefined) return empty(route, 404)
  const body = readBody(route)
  if (body === null) return json(route, { detail: "invalid body" }, 422)
  apiKeyTraffic.rotateBodies.push(body)
  if (old.scopes.some((s) => !held.includes(s))) return empty(route, 403)
  if (project.status === "archived") {
    return conflict(route, "PROJECT_ARCHIVED", "archived projects cannot issue API keys")
  }
  const now = Date.now()
  const hasSuccessor = project.apiKeys.some((k) => k.rotated_from_id === old.id)
  if (keyStatus(old, now) !== "active" || hasSuccessor) {
    return conflict(route, "API_KEY_INACTIVE", "only an active, not yet rotated API key can be rotated")
  }
  const overlap = body.overlap_seconds === undefined ? DEFAULT_OVERLAP_SECONDS : body.overlap_seconds
  if (
    typeof overlap !== "number" ||
    !Number.isInteger(overlap) ||
    overlap < 0 ||
    overlap > MAX_OVERLAP_SECONDS
  ) {
    return json(route, { detail: "invalid overlap_seconds" }, 422)
  }
  let expiresAt: string | null
  if ("expires_at" in body) {
    const resolved = explicitExpiry(body.expires_at, now)
    if (!resolved.ok) return json(route, { detail: "expires_at must be in the future" }, 422)
    expiresAt = resolved.value
  } else if (old.expires_at === null) {
    expiresAt = null
  } else {
    const lifetime = Date.parse(old.expires_at) - Date.parse(old.created_at)
    expiresAt = new Date(now + lifetime).toISOString()
  }
  const material = nextKeyMaterial()
  const replacement: StubApiKey = {
    id: material.id,
    project_id: project.id,
    label: old.label,
    prefix: material.prefix,
    scopes: [...old.scopes],
    created_by: USER_ID,
    created_at: new Date(now).toISOString(),
    expires_at: expiresAt,
    revoked_at: null,
    last_used_at: null,
    rotated_from_id: old.id,
    seq: material.seq,
  }
  project.apiKeys.push(replacement)
  if (overlap === 0) {
    old.revoked_at = new Date(now).toISOString()
  } else {
    const overlapEnd = now + overlap * 1000
    const bounded =
      old.expires_at === null ? overlapEnd : Math.min(Date.parse(old.expires_at), overlapEnd)
    old.expires_at = new Date(bounded).toISOString()
  }
  apiKeyTraffic.rawKeys.push(material.raw)
  return oneTime(route, { ...keyWire(replacement, now), key: material.raw })
}

/** Pages (tabs) that registered the project routes. */
const installedPages = new WeakSet<Page>()

/** Whether this tab already serves the project routes. */
export function isProjectStubInstalled(page: Page): boolean {
  return installedPages.has(page)
}

/** Resolve one POST /search or /fetch `project_id` like the backend. */
function executionGate(
  projectId: string,
  permission: "search.execute" | "fetch.execute"
): { status: 200; projectName: string } | { status: 403 | 404 } {
  const project = state.projects.find((p) => p.id === projectId) ?? null
  const member = project === null ? null : memberOf(project)
  if (project === null || member === null) return { status: 404 }
  if (!permissionsOf(member).includes(permission)) return { status: 403 }
  return { status: 200, projectName: project.name }
}

/**
 * Resolve one project read: the uniform 404 for an unknown project or a
 * non-member, 403 without the permission, otherwise the project.
 */
function readableProject(
  url: URL,
  permission: string
): { ok: true; project: StubProject } | { ok: false; status: 403 | 404 } {
  const project = projectOf(url)
  const member = project === null ? null : memberOf(project)
  if (project === null || member === null) return { ok: false, status: 404 }
  if (!permissionsOf(member).includes(permission)) return { ok: false, status: 403 }
  return { ok: true, project }
}

/**
 * Install the project routes after the default backend stub so they override
 * its answers for every tab that registers them. `systemAccess: false` keeps
 * the backend stub's system access read (setStubbedSystemPermissions), for
 * scenarios that add project membership to the default session.
 */
export async function installProjectStub(
  page: Page,
  options: { systemAccess?: boolean } = {}
): Promise<void> {
  const serveSystemAccess = options.systemAccess ?? true
  installedPages.add(page)
  setExecutionGate(executionGate)
  if (serveSystemAccess) {
    await page.unroute((url) => url.pathname === "/api/v1/system/access").catch(() => {})
  }
  await page
    .unroute(
      (url) =>
        url.pathname === "/api/v1/projects" || url.pathname.startsWith("/api/v1/projects/")
    )
    .catch(() => {})

  if (serveSystemAccess) {
    await page.route(
      (url) => url.pathname === "/api/v1/system/access",
      (route) => {
        if (route.request().method() !== "GET") return route.fallback()
        return json(route, {
          rollout_state: "preview",
          permissions: [...state.systemPermissions].sort(),
        })
      }
    )
  }

  // Grants and capacity use the installation-wide list, including archived
  // projects, rather than just the signed-in account's memberships.
  await page.route((url) => url.pathname === "/api/v1/system/projects", (route) => {
    if (route.request().method() !== "GET") return route.fallback()
    const includeArchived = new URL(route.request().url()).searchParams.get("include_archived") === "true"
    return json(route, state.projects.filter((project) => includeArchived || project.status !== "archived").map(projectWire))
  })

  await page.route((url) => url.pathname === "/api/v1/projects", (route) => {
    const method = route.request().method()
    if (method === "GET") {
      const readable = state.projects.filter((p) => memberOf(p) !== null)
      return json(route, readable.map(projectWire))
    }
    if (method === "POST") {
      // The backend authorizes creation with the system-scoped project.create.
      if (!state.systemPermissions.includes("project.create")) {
        return empty(route, 403)
      }
      const body = readBody(route) ?? {}
      const rawEmail =
        typeof body.initial_admin_email === "string" ? body.initial_admin_email.trim() : ""
      const rawUserId =
        typeof body.initial_admin_user_id === "string" ? body.initial_admin_user_id.trim() : ""
      // The backend schema allows at most one admin identifier.
      if (rawEmail !== "" && rawUserId !== "") {
        return json(
          route,
          { detail: "at most one of initial_admin_user_id or initial_admin_email must be set" },
          422
        )
      }
      // Omitting both identifiers defaults the initial administrator to the
      // authenticated creator; the creator is always a project_admin member,
      // even when another admin is named explicitly.
      const creatorId = state.accountId
      const creatorEmail = state.userEmail
      const members: StubMember[] = [
        { user_id: creatorId, email: creatorEmail, status: "active", roles: ["project_admin"], version: 1 },
      ]
      if (rawEmail !== "") {
        if (rawEmail.toLowerCase() === creatorEmail.toLowerCase()) {
          // Explicit self-administration: the creator is already listed.
        } else if (rawEmail.toLowerCase() === "alpha-peer@example.com") {
          members.push({
            user_id: PEER_ID,
            email: "alpha-peer@example.com",
            status: "active",
            roles: ["project_admin"],
            version: 1,
          })
        } else {
          // Unknown or inactive addresses fail like an unknown user id.
          return json(route, {}, 400)
        }
      } else if (rawUserId !== "") {
        if (rawUserId !== creatorId) {
          return json(route, {}, 400)
        }
      }
      const created: StubProject = {
        id: GAMMA_ID,
        name: String(body.name ?? "New project"),
        status: "active",
        members,
        apiKeys: [],
      }
      // Replace a previous Gamma creation so repeated submits stay deterministic.
      state.projects = state.projects.filter((p) => p.id !== GAMMA_ID)
      state.projects.push(created)
      return json(route, projectWire(created), 201)
    }
    return route.fallback()
  })

  // Any other project resource: the uniform 404 for an unknown project or a
  // non-member, otherwise a 404 for a sub-resource U1 does not stub.
  await page.route(
    (url) => url.pathname.startsWith("/api/v1/projects/"),
    (route) => {
      const url = new URL(route.request().url())
      const project = projectOf(url)
      if (project === null || memberOf(project) === null) return empty(route, 404)
      if (/^\/api\/v1\/projects\/[0-9a-f-]{36}$/.test(url.pathname) && route.request().method() === "GET") {
        return json(route, projectWire(project))
      }
      return empty(route, 404)
    }
  )

  await page.route(
    (url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/access$/.test(url.pathname),
    (route) => {
      const url = new URL(route.request().url())
      const project = projectOf(url)
      const member = project === null ? null : memberOf(project)
      if (project === null || member === null) return empty(route, 404)
      return json(route, {
        project_id: project.id,
        permissions: projectPermissions(project, member),
        roles: [...member.roles].sort(),
        policy_revision: member.version,
      })
    }
  )

  await page.route(
    (url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/members$/.test(url.pathname),
    async (route) => {
      const url = new URL(route.request().url())
      const project = projectOf(url)
      const member = project === null ? null : memberOf(project)
      if (project === null || member === null) return empty(route, 404)
      const method = route.request().method()
      if (method === "POST") {
        if (!permissionsOf(member).includes("members.manage")) return empty(route, 403)
        const input = readBody(route) ?? {}
        if (typeof input.email !== "string" || !input.email.includes("@")) return json(route, { detail: "Invalid email" }, 400)
        if (project.members.some((entry) => entry.email === input.email)) return conflict(route, "MEMBER_EXISTS", "Member already exists")
        const added: StubMember = {
          user_id: `dddddddd-4444-4444-8444-${String(project.members.length + 1).padStart(12, "0")}`,
          email: input.email, status: "active",
          roles: [input.initial_role === "project_admin" ? "project_admin" : "project_member"], version: 1,
        }
        project.members.push(added)
        return json(route, memberWire(project, added), 201)
      }
      if (method !== "GET") return route.fallback()
      if (!permissionsOf(member).includes("members.read")) return empty(route, 403)
      if (project.name === "Alpha" && state.alphaMembersDelayMs === -1) {
        await new Promise<void>((resolve) => {
          alphaMembersRelease = resolve
        })
      } else if (project.name === "Alpha" && state.alphaMembersDelayMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, state.alphaMembersDelayMs))
      }
      return json(
        route,
        project.members.map((m) => memberWire(project, m))
      )
    }
  )

  await page.route(
    (url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/members\/[^/]+(?:\/roles\/[^/]+)?$/.test(url.pathname),
    (route) => {
      const url = new URL(route.request().url())
      const project = projectOf(url)
      const actor = project === null ? null : memberOf(project)
      if (project === null || actor === null) return empty(route, 404)
      if (!permissionsOf(actor).includes("members.manage")) return empty(route, 403)
      const parts = url.pathname.split("/")
      const method = route.request().method()
      const input = readBody(route) ?? {}
      if (parts[6] === "bulk" && method === "PATCH") {
        if (!Array.isArray(input.changes)) return empty(route, 400)
        const changes = input.changes.map((change: Record<string, unknown>) => ({
          member: project.members.find((entry) => entry.user_id === change.user_id), change,
        }))
        if (changes.some((entry) => entry.member === undefined)) return empty(route, 404)
        const valid = changes as Array<{ member: StubMember; change: Record<string, unknown> }>
        if (lastAdminConflict(project, valid)) return conflict(route, "LAST_ADMIN", "A project must keep an active admin")
        for (const entry of valid) applyMemberChange(entry.member, entry.change)
        return json(route, valid.map((entry) => memberWire(project, entry.member)))
      }
      const target = project.members.find((entry) => entry.user_id === parts[6])
      if (!target) return empty(route, 404)
      if (parts[7] === "roles" && (method === "PUT" || method === "DELETE")) {
        if (!permissionsOf(actor).includes("roles.assign")) return empty(route, 403)
        const role = parts[8]
        if (method === "PUT" && !target.roles.includes(role)) target.roles.push(role)
        if (method === "DELETE") target.roles = target.roles.filter((item) => item !== role)
        target.version += 1
        return empty(route, 204)
      }
      if (method === "PATCH" || method === "DELETE") {
        const change = method === "DELETE" ? { status: "suspended" } : input
        if (lastAdminConflict(project, [{ member: target, change }])) return conflict(route, "LAST_ADMIN", "A project must keep an active admin")
        if (method === "DELETE") {
          project.members.splice(project.members.indexOf(target), 1)
          return empty(route, 204)
        }
        applyMemberChange(target, input)
        return json(route, memberWire(project, target))
      }
      return empty(route, 404)
    }
  )

  await page.route((url) => url.pathname === "/api/v1/permissions/project-catalog", (route) => {
    if (route.request().method() !== "GET") return empty(route, 404)
    return json(route, {
      permissions: [
        { key: "search", bit: 1, action: "search.execute", group: "Requests", developer_toggle: true, label: "Run searches", description: "Send search requests in the playground." },
        { key: "fetch", bit: 2, action: "fetch.execute", group: "Requests", developer_toggle: true, label: "Fetch pages", description: "Fetch web pages in the playground." },
        { key: "traces", bit: 4, action: "traces.read", group: "Insight", developer_toggle: true, label: "View activity", description: "Open request traces." },
        { key: "usage", bit: 8, action: "usage.read", group: "Insight", developer_toggle: true, label: "View usage", description: "See request counts." },
        { key: "settings_write", bit: 16, action: "settings.write", group: "Configuration", developer_toggle: true, label: "Edit project settings", description: "Change the trace and routing settings." },
        { key: "settings_copy", bit: 32, action: "settings.copy", group: "Configuration", developer_toggle: true, label: "Copy settings", description: "Copy settings from another project." },
        { key: "providers_configure", bit: 64, action: "providers.configure", group: "Configuration", developer_toggle: true, label: "Change provider order", description: "Change the Search order and the Fetch order. Turn operations on or off." },
        { key: "tokens", bit: 128, action: "tokens.manage", group: "API keys", developer_toggle: true, label: "Manage API keys", description: "Create, rotate, and revoke project API keys." },
        { key: "provider_owner", bit: 32768, action: "providers.supply", group: "Ownership", developer_toggle: false, label: "Provider owner", description: "Supply provider capacity for the project." },
      ],
      presets: [
        { key: "read_only", label: "Read only", permissions: 12 },
        { key: "standard", label: "Standard", permissions: 15 },
        { key: "full_developer", label: "Full developer", permissions: 255 },
      ],
    })
  })

  await page.route(
    (url) =>
      /^\/api\/v1\/projects\/[0-9a-f-]{36}\/api-keys(\/[0-9a-f-]{36}(\/rotate)?)?$/.test(
        url.pathname
      ),
    async (route) => {
      const url = new URL(route.request().url())
      const project = projectOf(url)
      const member = project === null ? null : memberOf(project)
      if (project === null || member === null) return empty(route, 404)
      const held = permissionsOf(member)
      if (!held.includes("tokens.manage")) return empty(route, 403)
      const method = route.request().method()
      const match = /\/api-keys(?:\/([0-9a-f-]{36})(\/rotate)?)?$/.exec(url.pathname)
      const keyId = match?.[1]
      const isRotate = match?.[2] !== undefined
      if (keyId === undefined) {
        if (method === "GET") {
          const now = Date.now()
          const newestFirst = [...project.apiKeys].sort(
            (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.seq - a.seq
          )
          return json(route, newestFirst.map((key) => keyWire(key, now)))
        }
        if (method === "POST") return handleIssue(route, project, held)
        return empty(route, 405)
      }
      if (isRotate) {
        if (method !== "POST") return empty(route, 405)
        return handleRotate(route, project, keyId, held)
      }
      if (method !== "DELETE") return empty(route, 405)
      const key = project.apiKeys.find((k) => k.id === keyId)
      if (key === undefined) return empty(route, 404)
      if (key.revoked_at === null) key.revoked_at = new Date().toISOString()
      apiKeyTraffic.revokedIds.push(keyId)
      return empty(route, 204)
    }
  )

  // Activity list: newest first, filters and an opaque project-bound cursor.
  await page.route(
    (url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/traces$/.test(url.pathname),
    (route) => {
      if (route.request().method() !== "GET") return route.fallback()
      const url = new URL(route.request().url())
      const access = readableProject(url, "traces.read")
      if (!access.ok) return empty(route, access.status)
      recordTraceListRequest(url.search)
      const failure = traceListFailureMessage()
      if (failure !== null) return json(route, { detail: failure }, 500)
      const answer = projectTraceList(access.project.id, url.searchParams)
      return json(route, answer.body, answer.status)
    }
  )

  // Activity detail: 404 for an unknown trace or a trace of another project.
  await page.route(
    (url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/traces\/[^/]+$/.test(url.pathname),
    (route) => {
      if (route.request().method() !== "GET") return route.fallback()
      const url = new URL(route.request().url())
      const access = readableProject(url, "traces.read")
      if (!access.ok) return empty(route, access.status)
      const traceId = decodeURIComponent(url.pathname.split("/").pop() ?? "")
      recordTraceDetailRequest(traceId)
      const failure = traceDetailFailureMessage(traceId)
      if (failure !== null) return json(route, { detail: failure }, 500)
      const detail = projectTraceDetail(access.project.id, traceId)
      if (detail === null) return json(route, { detail: "Trace not found" }, 404)
      return json(route, detail)
    }
  )

  // Project usage and the project dashboard share one wire shape.
  await page.route(
    (url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/(usage|dashboard)$/.test(url.pathname),
    (route) => {
      if (route.request().method() !== "GET") return route.fallback()
      const url = new URL(route.request().url())
      const access = readableProject(url, "usage.read")
      if (!access.ok) return empty(route, access.status)
      projectReadTraffic.push(url.pathname)
      return json(route, projectUsage(access.project.id, url.searchParams))
    }
  )

  // Project provider view (effective operations per provider type).
  await page.route(
    (url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/providers$/.test(url.pathname),
    (route) => {
      if (route.request().method() !== "GET") return route.fallback()
      const url = new URL(route.request().url())
      const access = readableProject(url, "providers.read")
      if (!access.ok) return empty(route, access.status)
      projectReadTraffic.push(url.pathname)
      return json(route, projectProviders(access.project.id))
    }
  )

  // Project cache metrics, entries, delete/pin, purge, and cleanup (S5).
  await page.route((url) => /^\/api\/v1\/projects\/[0-9a-f-]{36}\/cache(\/.*)?$/.test(url.pathname), (route) => {
    const url = new URL(route.request().url()), method = route.request().method()
    const access = readableProject(url, method === "GET" ? "settings.read" : "settings.write")
    if (!access.ok) return empty(route, access.status)
    const list = (projectCacheEntries[access.project.id] ??= []), sub = url.pathname.replace(/^\/api\/v1\/projects\/[0-9a-f-]{36}\/cache/, "")
    if (sub === "/metrics" && method === "GET") {
      const bytes = list.reduce((sum, item) => sum + item.payload_bytes, 0)
      // `?window=` (unified Usage dashboard) wins over the legacy `?window_hours=`.
      const window = url.searchParams.get("window")
      const hours = window === null ? Number(url.searchParams.get("window_hours") ?? "24") : (CACHE_WINDOW_HOURS[window] ?? 24)
      return json(route, {
        ...(window === null ? {} : { window }), window_hours: hours, total_lookups: 20, total_hits: 15, total_misses: 5, total_bypasses: 0, hit_rate: 0.75,
        hits_by_tier: { exact: 15 }, estimated_savings_usd: "0.06", quota_calls_avoided: 15, avg_hit_latency_ms: 14, avg_miss_latency_ms: 210, speedup_factor: 15.0,
        storage_entries: list.length, storage_bytes: bytes, max_cache_bytes: 536_870_912, head_hit_share: 0.7, one_hit_tail_ratio: 0.2,
        categories: [{ category: "semi_static", entries: list.length, pinned_entries: list.filter((e) => e.pinned).length, payload_bytes: bytes, hits: 15, misses: 5, hit_rate: 0.75, avg_ttl_seconds: 3600 }],
        timeline: [{ bucket_start: "2026-12-13T10:00:00Z", exact_hits: 15, semantic_hits: 0, bm25_hits: 0, hybrid_hits: 0, url_hits: 0, misses: 5, bypasses: 0, hit_rate: 0.75, savings_usd: "0.06" }],
        active_backend: "sqlite", active_retrieval_mode: "exact_only", active_scope: "project", generated_at: "2026-12-13T11:00:00Z",
      })
    }
    if (sub === "/entries" && method === "GET") return json(route, { items: [...list], total: list.length })
    const entryMatch = /^\/entries\/([^/]+)$/.exec(sub)
    if (entryMatch) {
      const entryId = decodeURIComponent(entryMatch[1] ?? ""), idx = list.findIndex((item) => item.entry_id === entryId)
      if (idx === -1) return empty(route, 404)
      if (method === "DELETE") { list.splice(idx, 1); return json(route, { entry_id: entryId, deleted: true }) }
      if (method === "PATCH") { const pinned = Boolean((readBody(route) ?? {}).pinned); list[idx].pinned = pinned; return json(route, { entry_id: entryId, pinned }) }
    }
    if ((sub === "/cleanup" && method === "POST") || (sub === "" && method === "DELETE")) {
      const purged = method === "DELETE" ? list.length : 0
      if (method === "DELETE") list.length = 0
      return json(route, { expired_removed: 0, evicted_removed: 0, purged_removed: purged, vector_removed: 0, freed_bytes: 0, remaining_entries: list.length, remaining_bytes: 0, ran_at: "2026-12-13T11:05:00Z" })
    }
    return empty(route, 404)
  })

  // U3 provider configuration: credentials, bindings, settings and copy, and
  // the system credential, pool and allocation routes (providerConfigStub.ts).
  await installProviderConfigRoutes(page, {
    access(projectId) {
      const project = state.projects.find((p) => p.id === projectId) ?? null
      const member = project === null ? null : memberOf(project)
      if (project === null || member === null) return null
      return { id: project.id, name: project.name, permissions: projectPermissions(project, member) }
    },
    systemPermissions: () => [...state.systemPermissions],
  })
  await installVaultRoutes(page, {
    projects: () => state.projects.filter((project) =>
      memberOf(project) !== null &&
      vaultOwner(project.id, defaultProjectOwner(project))?.user_id === state.accountId
    ).map(({ id, name }) => ({ id, name })),
    access: (id) => {
      const project = state.projects.find((item) => item.id === id)
      return project !== undefined && memberOf(project) !== null
    },
    account: () => ({ user_id: state.accountId, email: state.userEmail }),
    owner: (projectId) => {
      const project = state.projects.find((item) => item.id === projectId)
      return project ? defaultProjectOwner(project) : null
    },
    member: (projectId, userId) => {
      const member = state.projects.find((item) => item.id === projectId)?.members.find((item) => item.user_id === userId)
      return member ? { user_id: member.user_id, email: member.email, activeAdmin: member.status === "active" && member.roles.includes("project_admin") } : null
    },
  })
}

/** Paths of the project usage, dashboard and provider reads, in order. */
export const projectReadTraffic: string[] = []
