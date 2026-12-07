#!/usr/bin/env node
// Writes polyweb-ui/stryker.shard.json: stryker.config.json with "mutate" narrowed
// to one shard and the reports moved to coverage/stryker/<shard>/. Used by
// .woodpecker/ui-mutation.yaml, whose matrix runs each shard as its own workflow.
//
// Incremental mode is on: Stryker reads coverage/stryker/<shard>/incremental.json
// (the shard's previous report, which scripts/ci/fetch_baseline.py downloads),
// retests only mutants whose source or covering tests changed, and writes the
// file again for the next run. Without the file it retests every mutant.
//
// Usage: node scripts/ci/stryker-shard.mjs <shard> [ui-dir]
import fs from "node:fs"
import path from "node:path"

// Roughly equal source sizes. "rest" is everything the others leave out, so a
// new directory is always mutated somewhere.
export const SHARDS = {
  "features-core": ["src/features/{quota,projects,activity}/**/*.{ts,tsx}"],
  "domains-shared": ["src/{domains,shared}/**/*.{ts,tsx}"],
  rest: [
    "src/**/*.{ts,tsx}",
    "!src/features/{quota,projects,activity}/**",
    "!src/{domains,shared}/**",
  ],
}

export function shardConfig(config, shard) {
  const globs = SHARDS[shard]
  if (!globs) {
    throw new Error(`Unknown shard "${shard}"; expected one of ${Object.keys(SHARDS).join(", ")}`)
  }
  // Keep the base config's exclusions (tests, src/test, main.tsx) in every shard.
  const exclusions = config.mutate.filter((glob) => glob.startsWith("!"))
  return {
    ...config,
    mutate: [...globs, ...exclusions],
    htmlReporter: { ...config.htmlReporter, fileName: `coverage/stryker/${shard}/index.html` },
    jsonReporter: { ...config.jsonReporter, fileName: `coverage/stryker/${shard}/mutation.json` },
    incremental: true,
    incrementalFile: `coverage/stryker/${shard}/incremental.json`,
  }
}

function main([shard, uiDir = "polyweb-ui"]) {
  const base = JSON.parse(fs.readFileSync(path.join(uiDir, "stryker.config.json"), "utf8"))
  const config = shardConfig(base, shard)
  fs.writeFileSync(path.join(uiDir, "stryker.shard.json"), `${JSON.stringify(config, null, 2)}\n`)
  console.log(`Stryker shard ${shard}: ${config.mutate.join(" ")}`)
}

if (import.meta.url === `file://${process.argv[1]}`) {
  main(process.argv.slice(2))
}
