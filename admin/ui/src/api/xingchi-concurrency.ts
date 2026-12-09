import { http } from './http'
import type { Translate } from '@/i18n'

export type XingchiConcurrencyField = 'base_inflight' | 'account_inflight'
type JsonObject = Record<string, unknown>

export interface XingchiConcurrencyReceipt extends JsonObject {
  ok?: boolean
}

export interface XingchiConcurrencyView {
  configured: number | null
  persisted: number | 'unset' | null
  reported: number | null
  effective: number | null
  max: number | null
  overrides: number | null
  appliedToAll: boolean | null
  clearedOverrides: number | null
  environment: string[]
  invalidEnvironment: string[]
}

function objectOf(value: unknown): JsonObject {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as JsonObject : {}
}

function positiveInteger(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? value : null
}

function countOf(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null
}

/** Prompt input is validated locally; omitted fields are never filled from a GET receipt. */
export function parseConcurrencyInput(raw: string): number | null {
  if (!raw.trim()) return null
  const value = Number(raw)
  return Number.isInteger(value) && value >= 1 && value <= 50 ? value : null
}

/** Legacy top-level values stay labelled as reported values, never as persisted/effective values. */
export function concurrencyView(receipt: unknown, field: XingchiConcurrencyField): XingchiConcurrencyView {
  const data = objectOf(receipt), configured = objectOf(data.configured), persisted = objectOf(data.persisted)
  const env = objectOf(data.env), environment: string[] = [], invalidEnvironment: string[] = []
  for (const [name, variable, flag] of [
    ['account_inflight', 'XINGCHI_ACCOUNT_INFLIGHT', 'env_override'],
    ['base_inflight', 'XINGCHI_BASE_INFLIGHT', 'base_env_override'],
    ['max_inflight', 'XINGCHI_MAX_INFLIGHT', 'max_env_override'],
  ] as const) {
    const entry = objectOf(env[name])
    if (entry.valid === true || (entry.valid === undefined && data[flag] === true)) environment.push(variable)
    else if (entry.present === true && entry.valid === false) invalidEnvironment.push(variable)
  }
  return {
    configured: positiveInteger(configured[field]),
    persisted: Object.prototype.hasOwnProperty.call(persisted, field) && persisted[field] === null
      ? 'unset' : positiveInteger(persisted[field]),
    reported: positiveInteger(data[field]),
    effective: positiveInteger(data[field === 'base_inflight' ? 'base_effective' : 'account_effective']),
    max: positiveInteger(data.max_inflight),
    overrides: Array.isArray(data.overrides) ? data.overrides.length : null,
    appliedToAll: typeof data.applied_to_all === 'boolean' ? data.applied_to_all : null,
    clearedOverrides: countOf(data.cleared_overrides),
    environment, invalidEnvironment,
  }
}

export function concurrencyReceiptText(receipt: unknown, field: XingchiConcurrencyField, t: Translate): string {
  const view = concurrencyView(receipt, field), unknown = t('page.accounts.concurrencyNotReported')
  const parts = [
    t('page.accounts.concurrencyConfigured', { value: view.configured ?? unknown }),
    t('page.accounts.concurrencyPersisted', { value: view.persisted === 'unset'
      ? t('page.accounts.concurrencyUnset') : view.persisted ?? unknown }),
    t('page.accounts.concurrencyEffective', { value: view.effective ?? unknown }),
    t('page.accounts.concurrencyMax', { value: view.max ?? unknown }),
  ]
  if (view.configured === null && view.reported !== null) parts.push(t('page.accounts.concurrencyLegacyValue', { value: view.reported }))
  if (view.overrides !== null) parts.push(t('page.accounts.concurrencyOverrides', { count: view.overrides }))
  if (view.environment.length) parts.push(t('page.accounts.concurrencyEnvironment', { names: view.environment.join(', ') }))
  if (view.invalidEnvironment.length) parts.push(t('page.accounts.concurrencyInvalidEnvironment', { names: view.invalidEnvironment.join(', ') }))
  return parts.join(' · ')
}

export function concurrencyApplyText(receipt: unknown, field: XingchiConcurrencyField, t: Translate): string {
  const view = concurrencyView(receipt, field), unknown = t('page.accounts.concurrencyNotReported')
  return t('page.accounts.concurrencyApplyReceipt', {
    applied: view.appliedToAll === null ? unknown : t(view.appliedToAll ? 'common.yes' : 'common.no'),
    count: view.clearedOverrides ?? unknown,
  })
}

export function getXingchiConcurrency(signal?: AbortSignal): Promise<XingchiConcurrencyReceipt> {
  return http<XingchiConcurrencyReceipt>('GET', '/api/xingchi/concurrency', { signal })
}

export function saveXingchiBaseConcurrency(value: number, signal?: AbortSignal): Promise<XingchiConcurrencyReceipt> {
  return http<XingchiConcurrencyReceipt>('PUT', '/api/xingchi/concurrency', { body: { base_inflight: value }, signal })
}

/** This is the explicit all-follow action; hard-only callers must use a different contract. */
export function applyXingchiAccountConcurrency(value: number, signal?: AbortSignal): Promise<XingchiConcurrencyReceipt> {
  return http<XingchiConcurrencyReceipt>('PUT', '/api/xingchi/concurrency', {
    body: { account_inflight: value, apply_to_all: true }, signal,
  })
}
