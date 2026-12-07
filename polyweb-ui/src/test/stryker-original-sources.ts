/**
 * Mutation runs only (vitest.mutate.config.ts). Stryker runs the suite in a
 * sandbox copy, .stryker-tmp/sandbox-<id>/, whose source files it rewrites with
 * mutation switches. Some tests assert on source text (readFileSync on a
 * component or slice), which no longer matches there. This setup file makes a
 * readFileSync call from a test file read the checked-in original next to the
 * sandbox instead; Stryker leaves those untouched. Module loading never goes
 * through it, so the code under test is still the instrumented copy.
 */
import fs from "node:fs"
import { syncBuiltinESMExports } from "node:module"
import { fileURLToPath } from "node:url"

const SANDBOX_SEGMENT = /[\\/]\.stryker-tmp[\\/]sandbox-[^\\/]+(?=[\\/])/
const TEST_FILE_FRAME = /\.(test|spec)\.tsx?:\d+/

const readFileSync = fs.readFileSync

function originalPath(file: unknown): string | null {
  const filePath =
    typeof file === "string" ? file : file instanceof URL ? fileURLToPath(file) : null
  if (filePath === null || !SANDBOX_SEGMENT.test(filePath)) return null
  if (!TEST_FILE_FRAME.test(new Error().stack ?? "")) return null
  const original = filePath.replace(SANDBOX_SEGMENT, "")
  return fs.existsSync(original) ? original : null
}

function readOriginalFileSync(...args: Parameters<typeof fs.readFileSync>) {
  const [file, options] = args
  const original = originalPath(file)
  return original === null
    ? readFileSync(...args)
    : readFileSync(original, options)
}

fs.readFileSync = readOriginalFileSync as typeof fs.readFileSync
// Named imports (`import { readFileSync } from "node:fs"`) see the patch too.
syncBuiltinESMExports()
