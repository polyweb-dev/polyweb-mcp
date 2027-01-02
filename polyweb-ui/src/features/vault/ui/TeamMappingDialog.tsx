import { useState } from "react"
import type { FormEvent } from "react"
import { providerIdentity } from "@/domains/providers"
import {
  createVaultTeam,
  linkVaultKeyTeam,
  listVaultTeams,
  unlinkVaultKeyTeam,
  type VaultKey,
  type VaultTeam,
} from "@/domains/vault"
import { ApiError } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { FormActions } from "@/shared/ui/FormActions"
import { LoadingRows } from "@/shared/ui/LoadingRows"
import { Modal } from "@/shared/ui/Modal"
import { ProviderDialogTitle } from "@/shared/ui/ProviderDialogTitle"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"

const CREATE_NEW_VALUE = "__new__"

function teamErrorMessage(error: unknown): string {
  if (error instanceof ApiError && error.status === 403) {
    return "System pool management permission is required to map ScrapeCreators teams."
  }
  if (error instanceof ApiError && error.status === 409) {
    return "A team with that name already exists. Select it from the list."
  }
  return "The team mapping could not be saved. Try again."
}

function teamOptions(teams: readonly VaultTeam[]) {
  return [
    ...teams.map((team) => ({ value: team.id, label: team.label })),
    { value: CREATE_NEW_VALUE, label: "Create a new team…" },
  ]
}

interface TeamFormBodyProps {
  item: VaultKey
  teams: readonly VaultTeam[]
  selected: string
  onSelect: (value: string) => void
  newLabel: string
  onNewLabel: (value: string) => void
  submitted: boolean
  pending: boolean
}

function renderTeamFields({
  item,
  teams,
  selected,
  onSelect,
  newLabel,
  onNewLabel,
  submitted,
  pending,
}: TeamFormBodyProps) {
  const creating = selected === CREATE_NEW_VALUE || teams.length === 0
  const labelError = submitted && creating && newLabel.trim() === "" ? "Enter a team name" : undefined
  return (
    <div className="space-y-4">
      <p className="text-[13px] text-[var(--muted)]">
        Keys mapped to the same ScrapeCreators team share one prepaid credit balance while keeping
        separate per-key limits and status.
      </p>
      {item.team_pool_label && (
        <p className="text-[13px] text-[var(--text)]">
          Current team: <strong>{item.team_pool_label}</strong>
        </p>
      )}
      {teams.length > 0 && (
        <Field id="sc-team-select" label="Team">
          <Select
            id="sc-team-select"
            value={selected}
            onValueChange={onSelect}
            options={teamOptions(teams)}
            disabled={pending}
          />
        </Field>
      )}
      {creating && (
        <TextField
          id="sc-team-label"
          label="New team name"
          type="text"
          value={newLabel}
          onChange={onNewLabel}
          placeholder="e.g. Alpha team"
          disabled={pending}
          error={labelError ?? null}
        />
      )}
    </div>
  )
}

function resolveTeamSelection(selected: string | null, teams: readonly VaultTeam[]): string {
  if (selected !== null) return selected
  return teams[0]?.id ?? CREATE_NEW_VALUE
}

async function resolveTargetTeamId(input: {
  creating: boolean
  newLabel: string
  selected: string
  providerType: string
}): Promise<string> {
  if (!input.creating) return input.selected
  return (await createVaultTeam(input.newLabel.trim(), input.providerType)).id
}

export function TeamMappingDialog({
  item,
  onClose,
  onSaved,
}: {
  item: VaultKey
  onClose: () => void
  onSaved: (notice: string) => void
}) {
  const resource = useScopedResource({
    scopeKey: `vault-teams:${item.provider_type}:${item.id}`,
    load: (signal) => listVaultTeams(item.provider_type, signal),
  })
  const [selected, setSelected] = useState<string | null>(item.team_pool_id ?? null)
  const [newLabel, setNewLabel] = useState("")
  const [pending, setPending] = useState(false)
  const [submitted, setSubmitted] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const teams = resource.status === "ready" ? resource.data : []
  const effectiveSelection = resolveTeamSelection(selected, teams)
  const creating = effectiveSelection === CREATE_NEW_VALUE || teams.length === 0

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setSubmitted(true)
    if (creating && newLabel.trim() === "") return
    setPending(true)
    setError(null)
    try {
      const targetId = await resolveTargetTeamId({
        creating,
        newLabel,
        selected: effectiveSelection,
        providerType: item.provider_type,
      })
      await linkVaultKeyTeam(item.id, targetId)
      onSaved("Team mapping saved")
    } catch (failure) {
      setError(teamErrorMessage(failure))
    } finally {
      setPending(false)
    }
  }

  async function unlink() {
    setPending(true)
    setError(null)
    try {
      await unlinkVaultKeyTeam(item.id)
      onSaved("Removed from team")
    } catch (failure) {
      setError(teamErrorMessage(failure))
    } finally {
      setPending(false)
    }
  }

  return (
    <Modal
      isOpen
      onClose={onClose}
      title={<ProviderDialogTitle providerId={providerIdentity(item.provider_type).id} title={`Team mapping · ${item.label}`} />}
      maxWidth="lg"
    >
      <form noValidate onSubmit={(event) => void save(event)} className="space-y-4">
        {resource.status === "loading" && <LoadingRows label="Loading teams…" rows={2} />}
        {resource.status === "error" && (
          <p role="alert" className="fs-field-error">
            {teamErrorMessage(resource.error)}
          </p>
        )}
        {resource.status === "ready" &&
          renderTeamFields({
            item,
            teams,
            selected: effectiveSelection,
            onSelect: setSelected,
            newLabel,
            onNewLabel: setNewLabel,
            submitted,
            pending,
          })}
        {error && <p role="alert" className="fs-field-error">{error}</p>}
        <FormActions>
          {item.team_pool_id && (
            <Button type="button" variant="outline" size="form" disabled={pending} onClick={() => void unlink()}>
              Remove from team
            </Button>
          )}
          <Button type="button" variant="outline" size="form" onClick={onClose}>Cancel</Button>
          <Button type="submit" size="form" pending={pending} disabled={resource.status !== "ready"}>
            Save team
          </Button>
        </FormActions>
      </form>
    </Modal>
  )
}
