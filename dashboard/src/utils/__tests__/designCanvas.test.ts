import { describe, expect, it } from 'vitest'
import { parseDesignCanvas } from '../designCanvas'

describe('parseDesignCanvas', () => {
  it('parses multi-page Claude Design v3 canvas.json with clamped dims and allowlisted note fills', () => {
    const raw = JSON.stringify({
      v: 3,
      title: 'Positionsfilter',
      launch: { view: 'canvas', page: 'menue' },
      pages: [
        { id: 'menue', name: '1 · Menü' },
        { id: 'auswahl', name: '2 · Auswahl' },
      ],
      boards: {
        'Main.dc.html': { x: 0, y: 0, w: 1440, h: 900, page: 'menue', title: 'Desktop' },
        'Phone.dc.html': { x: 999999, y: -999999, w: 10, h: 99999, page: 'auswahl', title: 'Phone' },
      },
      order: ['Main.dc.html', 'Missing.dc.html', 'Phone.dc.html'],
      notes: {
        banner: { x: 0, y: -300, maxW: 3200, text: 'Header', kind: 'title1', page: 'menue' },
        card: { x: 100, y: 200, w: 400, text: 'Decision', fill: 'teal', page: 'menue' },
        evil: { x: 0, y: 0, text: 'Bad fill', fill: 'javascript:alert(1)' },
      },
    })

    const parsed = parseDesignCanvas(raw)
    expect(parsed).not.toBeNull()
    expect(parsed!.pages).toEqual([
      { id: 'menue', name: '1 · Menü' },
      { id: 'auswahl', name: '2 · Auswahl' },
    ])
    expect(parsed!.order).toEqual(['Main.dc.html', 'Phone.dc.html'])
    expect(parsed!.boards['Phone.dc.html']).toMatchObject({
      x: 50000,
      y: -50000,
      w: 160,
      h: 12000,
    })
    expect(parsed!.notes.card.fill).toBe('teal')
    expect(parsed!.notes.evil.fill).toBeUndefined()
  })

  it('returns null for malformed JSON or missing boards', () => {
    expect(parseDesignCanvas('{bad json')).toBeNull()
    expect(parseDesignCanvas('{}')).toBeNull()
    expect(parseDesignCanvas(JSON.stringify({ boards: {} }))).toBeNull()
  })
})
