/**
 * Pure formatting and escaping utilities shared across dashboard views.
 * Replaces ~20 ad-hoc local duplicates of Roman numerals, date/relative
 * formatters, and HTML/regex escapers.
 */

const ROMAN_PAIRS: readonly [number, string][] = [
  [1000, 'M'],
  [900, 'CM'],
  [500, 'D'],
  [400, 'CD'],
  [100, 'C'],
  [90, 'XC'],
  [50, 'L'],
  [40, 'XL'],
  [10, 'X'],
  [9, 'IX'],
  [5, 'V'],
  [4, 'IV'],
  [1, 'I'],
]

export function toRoman(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return String(n)
  let rem = Math.min(Math.floor(n), 3999)
  let out = ''
  for (const [val, sym] of ROMAN_PAIRS) {
    while (rem >= val) {
      out += sym
      rem -= val
    }
  }
  return out
}

export function formatDate(
  iso?: string | null,
  options: Intl.DateTimeFormatOptions = { year: 'numeric', month: 'short', day: 'numeric' },
  locale = 'en-GB'
): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleDateString(locale, options)
}

export function formatMsgTimestamp(tsSeconds?: number | null, locale = 'en-GB'): string {
  if (tsSeconds == null || !Number.isFinite(tsSeconds)) return ''
  const d = new Date(tsSeconds * 1000)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleDateString(locale, { month: 'short', day: 'numeric' })
}

export function formatRelative(iso?: string | null, nowMs = Date.now()): string {
  if (!iso) return ''
  const t = new Date(iso).getTime()
  if (Number.isNaN(t)) return iso
  const diffSec = Math.round((nowMs - t) / 1000)
  if (diffSec < 60) return 'just now'
  const diffMin = Math.floor(diffSec / 60)
  if (diffMin < 60) return `${diffMin}m ago`
  const diffHr = Math.floor(diffMin / 60)
  if (diffHr < 24) return `${diffHr}h ago`
  const diffDay = Math.floor(diffHr / 24)
  if (diffDay < 30) return `${diffDay}d ago`
  return formatDate(iso)
}

export function escapeHtml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

export function escapeRegex(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}
