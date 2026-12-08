import { nextTick } from 'vue'
import { describe, expect, it } from 'vitest'
import { usePersistedBool, usePersistedNumber, type StorageLike } from '../usePersistedRef'

function memoryStorage(initial: Record<string, string> = {}): StorageLike & { data: Record<string, string> } {
  const data = { ...initial }
  return {
    data,
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => {
      data[k] = v
    },
  }
}

describe('usePersistedRef', () => {
  it('reads and writes booleans cleanly', async () => {
    const store = memoryStorage({ flag: '1' })
    const flag = usePersistedBool('flag', false, store)
    expect(flag.value).toBe(true)
    flag.value = false
    await nextTick()
    expect(store.data.flag).toBe('0')
  })

  it('clamps persisted numbers and falls back on corrupt storage values', async () => {
    const store = memoryStorage({ w: '9999', bad: 'NaN' })
    const clamp = (n: number) => Math.max(220, Math.min(720, Math.round(n)))
    const w = usePersistedNumber('w', 320, clamp, store)
    const bad = usePersistedNumber('bad', 320, clamp, store)
    expect(w.value).toBe(720)
    expect(bad.value).toBe(320)
    w.value = 410
    await nextTick()
    expect(store.data.w).toBe('410')
  })

  it('swallows storage exceptions without throwing', async () => {
    const broken: StorageLike = {
      getItem: () => {
        throw new Error('SecurityError')
      },
      setItem: () => {
        throw new Error('QuotaExceeded')
      },
    }
    const flag = usePersistedBool('x', true, broken)
    expect(flag.value).toBe(true)
    flag.value = false
    await nextTick()
    expect(flag.value).toBe(false)
  })
})
