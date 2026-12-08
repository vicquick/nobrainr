import { ref, onUnmounted } from 'vue'

export type SSEEvent = {
  type: string
  [key: string]: unknown
}

type SSEHandler = (event: SSEEvent) => void

const handlers = new Set<SSEHandler>()
let source: EventSource | null = null
const connected = ref(false)

function connect() {
  if (source) return

  const baseUrl = import.meta.env.VITE_API_BASE || ''
  source = new EventSource(`${baseUrl}/api/events`)

  source.onopen = () => {
    connected.value = true
  }

  source.onmessage = (e) => {
    try {
      const data: SSEEvent = JSON.parse(e.data)
      handlers.forEach((h) => h(data))
    } catch {
      // ignore malformed messages
    }
  }

  source.onerror = () => {
    connected.value = false
    source?.close()
    source = null
    // Reconnect after 3s
    setTimeout(() => {
      if (handlers.size > 0) connect()
    }, 3000)
  }
}

export function useSSE(handler: SSEHandler) {
  handlers.add(handler)
  connect()

  onUnmounted(() => {
    handlers.delete(handler)
    if (handlers.size === 0 && source) {
      source.close()
      source = null
      connected.value = false
    }
  })

  return { connected }
}

export interface LiveRefreshOptions {
  /** Debounce window for bursty SSE events (ms). Defaults to 1000. */
  debounceMs?: number
}

/**
 * Subscribe a view's refresh callback to matching SSE event types.
 * - Debounces rapid event bursts into a single reload.
 * - Defers reloads while the browser tab is hidden and flushes once on return.
 * - Cleans up timers, visibility listeners, and SSE handlers on unmount.
 */
export function useLiveRefresh(
  eventTypes: readonly string[],
  onRefresh: (lastEvent: SSEEvent) => void | Promise<void>,
  options: LiveRefreshOptions = {}
) {
  const debounceMs = options.debounceMs ?? 1000
  const allowed = new Set(eventTypes)
  let timer: ReturnType<typeof setTimeout> | null = null
  let pendingEvent: SSEEvent | null = null

  function flush() {
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
    const evt = pendingEvent
    pendingEvent = null
    if (!evt) return
    void onRefresh(evt)
  }

  function schedule(evt: SSEEvent) {
    pendingEvent = evt
    if (typeof document !== 'undefined' && document.hidden) {
      return
    }
    if (timer) clearTimeout(timer)
    timer = setTimeout(flush, debounceMs)
  }

  function onVisibilityChange() {
    if (typeof document !== 'undefined' && !document.hidden && pendingEvent) {
      flush()
    }
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
  }

  const sse = useSSE((evt) => {
    if (allowed.size === 0 || allowed.has(evt.type)) {
      schedule(evt)
    }
  })

  onUnmounted(() => {
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
    pendingEvent = null
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  })

  return sse
}
