import { describe, expect, it } from "vitest"
import { keyAllocationLines } from "./creditLimit"
import type { KeyBalance } from "./keyBalances"

function keyWithAllocations(allocations: NonNullable<KeyBalance["allocations"]>): KeyBalance {
  return {
    keyId: "k1",
    label: "SC Primary",
    authMode: "api_key",
    oauthConnected: null,
    balance: null,
    allocations,
  }
}

describe("keyAllocationLines", () => {
  it("formats rate allocations across second, custom, minute, hour, and daily windows via formatPoolRate", () => {
    const key = keyWithAllocations([
      {
        projectId: "p1",
        projectName: "PerSec",
        poolLabel: "Pool",
        budgetLimitUsd: null,
        budgetUsedUsd: "0",
        budgetRemainingUsd: null,
        budgetPeriod: null,
        rateLimit: 5,
        rateWindowSeconds: 1,
      },
      {
        projectId: "p2",
        projectName: "Custom10s",
        poolLabel: "Pool",
        budgetLimitUsd: null,
        budgetUsedUsd: "0",
        budgetRemainingUsd: null,
        budgetPeriod: null,
        rateLimit: 12,
        rateWindowSeconds: 10,
      },
      {
        projectId: "p3",
        projectName: "Hourly",
        poolLabel: "Pool",
        budgetLimitUsd: null,
        budgetUsedUsd: "0",
        budgetRemainingUsd: null,
        budgetPeriod: null,
        rateLimit: 500,
        rateWindowSeconds: 3600,
      },
      {
        projectId: "p4",
        projectName: "Daily",
        poolLabel: "Pool",
        budgetLimitUsd: null,
        budgetUsedUsd: "0",
        budgetRemainingUsd: null,
        budgetPeriod: null,
        rateLimit: 1000,
        rateWindowSeconds: 86400,
      },
    ])

    expect(keyAllocationLines(key)).toEqual([
      "PerSec: 5/s",
      "Custom10s: 12/10s",
      "Hourly: 500/h",
      "Daily: 1000/day",
    ])
  })
})
