import { ref, watch, type Ref } from 'vue'

export interface StorageLike {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
}

function defaultStorage(): StorageLike | null {
  if (typeof window === 'undefined') return null
  try {
    return window.localStorage
  } catch {
    return null
  }
}

export interface PersistedRefOptions<T> {
  parse: (raw: string) => T | null
  serialize: (val: T) => string
  storage?: StorageLike | null
}

/**
 * Reactive ref backed by localStorage (or an injected StorageLike adapter for tests).
 * All storage reads/writes are guarded so private browsing / quota errors never throw.
 */
export function usePersistedRef<T>(
  key: string,
  defaultValue: T,
  options: PersistedRefOptions<T>
): Ref<T> {
  const store = options.storage !== undefined ? options.storage : defaultStorage()

  let initial = defaultValue
  if (store) {
    try {
      const raw = store.getItem(key)
      if (raw !== null) {
        const parsed = options.parse(raw)
        if (parsed !== null) initial = parsed
      }
    } catch {
      // ignore storage read failures
    }
  }

  const state = ref(initial) as Ref<T>

  watch(state, (next) => {
    if (!store) return
    try {
      store.setItem(key, options.serialize(next))
    } catch {
      // ignore storage write failures
    }
  })

  return state
}

export function usePersistedBool(
  key: string,
  defaultValue = false,
  storage?: StorageLike | null
): Ref<boolean> {
  return usePersistedRef(key, defaultValue, {
    parse: (raw) => (raw === '1' || raw === 'true' ? true : raw === '0' || raw === 'false' ? false : null),
    serialize: (val) => (val ? '1' : '0'),
    storage,
  })
}

export function usePersistedNumber(
  key: string,
  defaultValue: number,
  clamp: (n: number) => number,
  storage?: StorageLike | null
): Ref<number> {
  return usePersistedRef(key, clamp(defaultValue), {
    parse: (raw) => {
      const n = Number(raw)
      return Number.isFinite(n) ? clamp(n) : null
    },
    serialize: (val) => String(Math.round(val)),
    storage,
  })
}
