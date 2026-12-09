import { beforeEach, describe, expect, it, vi } from 'vitest'
import { buildImportSubmission, importAccountsAsync, parseImportSources, type PlatformAddSpec } from '@/api/account-add'
import { http } from '@/api/http'

vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn() }))
beforeEach(() => { vi.clearAllMocks() })

const spec: PlatformAddSpec = { id: 'xingchi', storage_platform: 'xingchi' }
const parse = (text: string) => parseImportSources(text, [], spec)
const submit = (text: string, selected: number[]) =>
  buildImportSubmission(spec, parse(text).rows, selected, text, false, false)

describe('星驰导入预览与选择范围', () => {
  it('现有 HTTP 适配器原样发送选择后的 text 与完整既有 body 形状', async () => {
    const text = '[{"key_id":1},null,{"key_id":2,"balance":0}]'
    vi.mocked(http).mockResolvedValue({ job_id: 'job-import' })
    await importAccountsAsync(submit(text, [3])!)
    expect(http).toHaveBeenCalledWith('POST', '/api/accounts/import-async', {
      body: { storage: 'xingchi', items: [], text: '[{"key_id":2,"balance":0}]', verify: false },
    })
  })
  it.each(['accounts', 'items'])('展开 %s 包装，保留非对象项的原始顺序', (key) => {
    const result = parse(JSON.stringify({ [key]: [{ key_id: 1 }, null, 2, [], { key_id: 3 }] }))
    expect(result.rows.map((row) => [row.index, row.sourceIndex, row.valid])).toEqual([
      [1, 1, true], [2, 2, false], [3, 3, false], [4, 4, false], [5, 5, true],
    ])
    expect(result.valid).toBe(2)
    expect(result.invalid).toBe(3)
    expect(result.rows.filter((row) => !row.valid).every((row) => !row.selected)).toBe(true)
  })

  it('与 C01 一致优先使用 accounts 数组，保留空数组语义', () => {
    expect(parse('{"accounts":[],"items":[{"key_id":1}]}').rows).toEqual([])
    expect(parse('{"accounts":0,"items":[{"key_id":1}]}').valid).toBe(1)
  })

  it('在 JSONL 中原位保留坏行和物理行号，不回显坏行正文', () => {
    const result = parse('\n{"key_id":1}\ninvalid-json\n\nnull\n{"key_id":2},\n')
    expect(result.rows.map((row) => [row.sourceLine, row.valid])).toEqual([[2, true], [3, false], [5, false], [6, true]])
    expect(result.rows[1]!.reason).not.toContain('invalid-json')
    expect(result.rows[1]!.authJson).toBe('')
  })

  it.each(['null', '2', '[]', '[[]]', '[true]'])('拒绝非对象结构 %s', (text) => {
    expect(parse(text).valid).toBe(0)
  })

  it('不将保留的后端坏记录标记判为可提交记录', () => {
    expect(parse('{"__parse_error__":"invalid_json","key_id":1}').rows[0]!.valid).toBe(false)
  })

  it('只发送勾选的完整原文记录，保留外层字段、格式化对象和大整数', () => {
    const first = '{"key_id":1,"balance":0,"group_id":2}'
    const second = '{\n  "key_id":9007199254740993,\n  "status":"disabled",\n  "auth_json":{"round_used":3}\n}'
    const text = '[' + first + ',null,' + second + ']'
    const payload = submit(text, [3, 2])
    expect(payload).toEqual({ storage: 'xingchi', items: [], text: '[' + second + ']', verify: false })
    expect(payload!.text).toContain('9007199254740993')
    expect(payload!.text).not.toContain(first)
  })

  it('文件与粘贴经过同一解析器，发送相同记录', () => {
    const text = '{"items":[{"key_id":1},null,{"key_id":2}]}'
    const pasted = parse(text)
    const files = parseImportSources('', [{ name: 'records.json', size: text.length, text }], spec)
    expect(files.rows.map((row) => [row.valid, row.authJson, row.sourceIndex])).toEqual(
      pasted.rows.map((row) => [row.valid, row.authJson, row.sourceIndex]),
    )
    const filePayload = buildImportSubmission(spec, files.rows, [3], '', true, true)
    expect(filePayload).toEqual({ ...submit(text, [3]), verify: true })
    expect(files.rows.every((row) => row.file === 'records.json')).toBe(true)
  })

  it('多个文件使用全局选择索引，同时保留文件内位置与空文件提示', () => {
    const files = parseImportSources('', [
      { name: 'one.json', size: 1, text: '{"key_id":1}\ninvalid-json' },
      { name: 'empty.json', size: 0, text: '' },
      { name: 'two.json', size: 1, text: '[null,{"key_id":2}]' },
    ], spec)
    expect(files.rows.map((row) => [row.index, row.file, row.sourceIndex])).toEqual([
      [1, 'one.json', 1], [2, 'one.json', 2], [3, 'empty.json', undefined], [4, 'two.json', 1], [5, 'two.json', 2],
    ])
    expect(buildImportSubmission(spec, files.rows, [5], '', true, false)?.text).toBe('[{"key_id":2}]')
  })

  it('选择按预览顺序发送，忽略重复、未知与无效索引；空选择不构造请求', () => {
    const text = '[{"key_id":1},null,{"key_id":2}]'
    expect(submit(text, [3, 1, 3, 2, 99])?.text).toBe('[{"key_id":1},\n{"key_id":2}]')
    expect(submit(text, [])).toBeNull()
    expect(submit(text, [2, 99])).toBeNull()
  })

  it('保留记录字符串中的分隔符与重复包装键的最终值', () => {
    const text = '{"accounts":[{"key_id":1}],"accounts":[{"key_id":2,"group":"a,b:[]{}"}]}'
    const result = parse(text)
    expect(result.valid).toBe(1)
    expect(JSON.parse(result.rows[0]!.authJson).key_id).toBe(2)
  })
})

describe('其它平台既有导入合同', () => {
  it('WorkBuddy 与 CodeBuddy 继续只发送勾选的 items', () => {
    for (const storage of ['workbuddy', 'codebuddy']) {
      const other = { storage_platform: storage }
      const preview = parseImportSources('{"uid":1}\n{"uid":2}', [], other)
      expect(buildImportSubmission(other, preview.rows, [2], '', false, true)).toEqual({
        storage, items: [{ name: '', auth_json: '{"uid":2}' }], text: '', verify: true,
      })
    }
  })

  it('其它 text 平台保留原文粘贴与文件凭证拼接分支', () => {
    const other = { storage_platform: 'qoder' }
    const text = '[{"uid":1},{"uid":2}]'
    const pasted = parseImportSources(text, [], other)
    expect(buildImportSubmission(other, pasted.rows, [2], text, false, false)?.text).toBe(text)
    const files = parseImportSources('', [{ name: 'records.json', size: 1, text }], other)
    expect(buildImportSubmission(other, files.rows, [2], '', true, false)?.text).toBe('{"uid":2}')
  })
})
