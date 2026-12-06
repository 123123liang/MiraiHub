import { describe, expect, it } from 'vitest'
import { FMT_EMPTY, fmtCredit } from '@/utils/format'

describe('fmtCredit 微额显示合同', () => {
  it.each([
    [0, '0'],
    [-0, '-0'],
    [12, '12'],
    [-12, '-12'],
    [118030, '118,030'],
    [118030.125, '118,030.13'],
    [9.55, '9.55'],
    [-9.55, '-9.55'],
    [1.23456, '1.23'],
    [0.01, '0.01'],
    [-0.01, '-0.01'],
    [0.010001, '0.01'],
    [-0.010001, '-0.01'],
  ])('整数与非微额输入 %s 保持原显示', (value, expected) => {
    expect(fmtCredit(value)).toBe(expected)
  })

  it.each([
    [0.000216, '0.000216'],
    [-0.000216, '-0.000216'],
    [0.001, '0.0010'],
    [-0.001, '-0.0010'],
    [0.009, '0.0090'],
    [-0.009, '-0.0090'],
    [0.0099994, '0.009999'],
    [0.00999999, '0.0100'],
    [-0.00999999, '-0.0100'],
    [0.00000001, '0.0000'],
    [-0.00000001, '-0.0000'],
  ])('严格小于 0.01 的非零输入 %s 使用原 4–6 位规则', (value, expected) => {
    expect(fmtCredit(value)).toBe(expected)
  })

  it.each([null, undefined, '', Number.NaN, Infinity, -Infinity, 'invalid', 'NaN', 'Infinity'])
  ('缺失或非有限输入 %s 返回空值占位符', (value) => {
    expect(fmtCredit(value)).toBe(FMT_EMPTY)
  })

  it.each([
    ['0', '0'],
    ['-0.001', '-0.0010'],
    ['0.000216', '0.000216'],
    ['118030', '118,030'],
    [' ', '0'],
    [false, '0'],
    [true, '1'],
  ])('保留原 Number 输入归一规则 %s', (value, expected) => {
    expect(fmtCredit(value)).toBe(expected)
  })
})
