import { describe, expect, it } from 'vitest'
import { escapeHtml, escapeRegex, formatDate, formatRelative, toRoman } from '../format'

describe('utils/format', () => {
  it('converts positive integers to Roman numerals and handles non-positive fallback', () => {
    expect(toRoman(1)).toBe('I')
    expect(toRoman(4)).toBe('IV')
    expect(toRoman(9)).toBe('IX')
    expect(toRoman(42)).toBe('XLII')
    expect(toRoman(2026)).toBe('MMXXVI')
    expect(toRoman(0)).toBe('0')
  })

  it('formats dates and relative timestamps cleanly', () => {
    const base = new Date('2026-12-08T12:00:00Z').getTime()
    expect(formatRelative('2026-12-08T11:59:30Z', base)).toBe('just now')
    expect(formatRelative('2026-12-08T11:45:00Z', base)).toBe('15m ago')
    expect(formatRelative('2026-12-08T09:00:00Z', base)).toBe('3h ago')
    expect(formatRelative('2026-12-05T12:00:00Z', base)).toBe('3d ago')
    expect(formatDate('')).toBe('')
    expect(formatDate('not-a-date')).toBe('not-a-date')
  })

  it('escapes HTML and regex metacharacters', () => {
    expect(escapeHtml('<script>"a&b\'</script>')).toBe('&lt;script&gt;&quot;a&amp;b&#39;&lt;/script&gt;')
    expect(new RegExp(escapeRegex('a+b*(c)?')).test('a+b*(c)?')).toBe(true)
  })
})
