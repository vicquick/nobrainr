export interface DesignCanvasPage {
  id: string
  name: string
}

export interface DesignCanvasBoard {
  x: number
  y: number
  w: number
  h: number
  title?: string
  page?: string
  expand?: string
  is_interactive?: boolean
}

export interface DesignCanvasNote {
  x: number
  y: number
  w?: number
  maxW?: number
  text: string
  kind?: string
  fill?: string
  page?: string
  size?: string
}

export interface DesignCanvas {
  v: number
  title?: string
  launch?: {
    view?: string
    page?: string
  }
  pages: DesignCanvasPage[]
  boards: Record<string, DesignCanvasBoard>
  order: string[]
  notes: Record<string, DesignCanvasNote>
}

const ALLOWED_FILLS = new Set(['blue', 'green', 'teal', 'orange', 'yellow', 'pink'])

function finiteNum(val: unknown, fallback: number, min: number, max: number): number {
  if (typeof val !== 'number' || !Number.isFinite(val)) return fallback
  return Math.max(min, Math.min(max, Math.round(val)))
}

/**
 * Safely parse and normalize a Claude Design v3 `canvas.json` payload.
 * Returns null if the JSON is invalid or contains no valid boards.
 */
export function parseDesignCanvas(raw: string): DesignCanvas | null {
  let obj: unknown
  try {
    obj = JSON.parse(raw)
  } catch {
    return null
  }
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return null
  const rec = obj as Record<string, unknown>

  const rawBoards = rec.boards
  if (!rawBoards || typeof rawBoards !== 'object' || Array.isArray(rawBoards)) return null

  const boards: Record<string, DesignCanvasBoard> = {}
  for (const [fname, bval] of Object.entries(rawBoards as Record<string, unknown>)) {
    if (!bval || typeof bval !== 'object' || Array.isArray(bval)) continue
    const b = bval as Record<string, unknown>
    boards[fname] = {
      x: finiteNum(b.x, 0, -50000, 50000),
      y: finiteNum(b.y, 0, -50000, 50000),
      w: finiteNum(b.w, 1280, 160, 8000),
      h: finiteNum(b.h, 800, 160, 12000),
      title: typeof b.title === 'string' ? b.title.trim().slice(0, 200) : undefined,
      page: typeof b.page === 'string' && b.page.trim() ? b.page.trim() : undefined,
      expand: typeof b.expand === 'string' ? b.expand : undefined,
      is_interactive: typeof b.is_interactive === 'boolean' ? b.is_interactive : undefined,
    }
  }
  if (Object.keys(boards).length === 0) return null

  const pages: DesignCanvasPage[] = []
  if (Array.isArray(rec.pages)) {
    const seen = new Set<string>()
    for (const p of rec.pages) {
      if (!p || typeof p !== 'object') continue
      const pr = p as Record<string, unknown>
      if (typeof pr.id !== 'string' || !pr.id.trim() || seen.has(pr.id)) continue
      seen.add(pr.id)
      pages.push({
        id: pr.id.trim(),
        name: typeof pr.name === 'string' && pr.name.trim() ? pr.name.trim().slice(0, 120) : pr.id.trim(),
      })
    }
  }

  const order: string[] = Array.isArray(rec.order)
    ? rec.order.filter((x): x is string => typeof x === 'string' && x in boards)
    : []

  const notes: Record<string, DesignCanvasNote> = {}
  if (rec.notes && typeof rec.notes === 'object' && !Array.isArray(rec.notes)) {
    for (const [nid, nval] of Object.entries(rec.notes as Record<string, unknown>)) {
      if (!nval || typeof nval !== 'object' || Array.isArray(nval)) continue
      const n = nval as Record<string, unknown>
      if (typeof n.text !== 'string' || !n.text.trim()) continue
      const fillRaw = typeof n.fill === 'string' ? n.fill.trim().toLowerCase() : ''
      notes[nid] = {
        x: finiteNum(n.x, 0, -50000, 50000),
        y: finiteNum(n.y, 0, -50000, 50000),
        w: typeof n.w === 'number' ? finiteNum(n.w, 420, 120, 4000) : undefined,
        maxW: typeof n.maxW === 'number' ? finiteNum(n.maxW, 1200, 160, 12000) : undefined,
        text: n.text.slice(0, 4000),
        kind: typeof n.kind === 'string' ? n.kind : undefined,
        fill: ALLOWED_FILLS.has(fillRaw) ? fillRaw : undefined,
        page: typeof n.page === 'string' && n.page.trim() ? n.page.trim() : undefined,
        size: typeof n.size === 'string' ? n.size : undefined,
      }
    }
  }

  let launch: DesignCanvas['launch']
  if (rec.launch && typeof rec.launch === 'object' && !Array.isArray(rec.launch)) {
    const l = rec.launch as Record<string, unknown>
    launch = {
      view: typeof l.view === 'string' ? l.view : undefined,
      page: typeof l.page === 'string' ? l.page : undefined,
    }
  }

  return {
    v: typeof rec.v === 'number' ? rec.v : 3,
    title: typeof rec.title === 'string' ? rec.title : undefined,
    launch,
    pages,
    boards,
    order,
    notes,
  }
}
