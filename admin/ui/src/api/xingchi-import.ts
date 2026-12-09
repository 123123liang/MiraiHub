/** Xingchi C01 preview parsing. Only JSON structure is checked; the server validates records. */
import type { Translate } from '@/i18n'
import type { ImportParseResult, ImportPreviewRow } from './account-add'

/** Split a validated JSON container while retaining each value's original text. */
function entriesOf(text: string): string[] {
  const body = text.slice(1, -1)
  if (!body.trim()) return []
  const entries: string[] = []
  let start = 0
  let depth = 0
  let quoted = false
  let escaped = false
  for (let index = 0; index < body.length; index += 1) {
    const char = body[index]
    if (quoted) {
      if (escaped) escaped = false
      else if (char === '\\') escaped = true
      else if (char === '"') quoted = false
    } else if (char === '"') quoted = true
    else if (char === '[' || char === '{') depth += 1
    else if (char === ']' || char === '}') depth -= 1
    else if (char === ',' && depth === 0) {
      entries.push(body.slice(start, index).trim())
      start = index + 1
    }
  }
  entries.push(body.slice(start).trim())
  return entries
}

function wrappedArray(text: string, name: string): string {
  // JSON.parse, like the backend decoder, keeps the final duplicate property.
  let value = ''
  for (const entry of entriesOf(text)) {
    const property = /^("(?:\\.|[^"\\])*")\s*:/.exec(entry)
    if (property && JSON.parse(property[1]!) === name) value = entry.slice(property[0].length).trim()
  }
  return value
}

export function parseXingchiImportText(text: string, translate: Translate): ImportParseResult {
  const source = String(text || '')
  const raw = source.trim()
  if (!raw) return { rows: [], items: [], text: '', valid: 0, invalid: 0 }
  const records: Array<{ text: string; line?: number; parseError?: boolean }> = []
  try {
    const value: unknown = JSON.parse(raw)
    if (Array.isArray(value)) {
      for (const item of entriesOf(raw)) records.push({ text: item })
    } else if (value !== null && typeof value === 'object') {
      const object = value as Record<string, unknown>
      const wrapper = ['accounts', 'items'].find((key) => Array.isArray(object[key]))
      if (wrapper) {
        for (const item of entriesOf(wrappedArray(raw, wrapper))) records.push({ text: item })
      }
      else records.push({ text: raw })
    } else records.push({ text: raw })
  } catch {
    for (const [index, line] of source.split(/\r\n|\n|\r/).entries()) {
      const item = line.trim().replace(/,+$/, '')
      if (!item || item === '[' || item === ']') continue
      try {
        JSON.parse(item)
        records.push({ text: item, line: index + 1 })
      } catch {
        records.push({ text: '', line: index + 1, parseError: true })
      }
    }
  }
  const rows: ImportPreviewRow[] = records.map((record, index) => {
    const value: unknown = record.parseError ? null : JSON.parse(record.text)
    const object = value !== null && typeof value === 'object' && !Array.isArray(value)
      ? value as Record<string, unknown>
      : null
    const valid = Boolean(object && !Object.prototype.hasOwnProperty.call(object, '__parse_error__'))
    const stringOf = (keys: string[]): string => {
      for (const key of keys) {
        const value = object?.[key]
        if (typeof value === 'string' && value.trim()) return value.trim()
      }
      return ''
    }
    return {
      index: index + 1,
      name: stringOf(['name', 'nickname', 'display_name']),
      uid: stringOf(['email', 'account', 'uid']),
      authJson: valid ? record.text : '',
      valid,
      reason: record.parseError ? translate('add.import.invalidJson') : valid ? '' : translate('add.import.notObject'),
      selected: valid,
      sourceIndex: index + 1,
      ...(record.line === undefined ? {} : { sourceLine: record.line }),
    }
  })
  const valid = rows.filter((row) => row.valid).length
  return { rows, items: [], text: raw, valid, invalid: rows.length - valid }
}
