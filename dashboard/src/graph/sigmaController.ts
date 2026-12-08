/**
 * Browser-side Sigma WebGL renderers and ForceAtlas2 worker physics controller.
 * Pure graph construction and visual reducers live in `./graphModel`.
 */

import type Graph from 'graphology'
import { inferSettings } from 'graphology-layout-forceatlas2'
import FA2Layout from 'graphology-layout-forceatlas2/worker'
import { createNodeBorderProgram } from '@sigma/node-border'

export {
  buildCommunityGraph,
  buildEntityGraph,
  createCommunityEdgeReducer,
  createCommunityNodeReducer,
  createEntityEdgeReducer,
  createEntityNodeReducer,
  lightenHex,
  type CommunityVisualState,
  type EntityGraphBuildResult,
  type EntityVisualState,
} from './graphModel'

export const SETTLE_MAX_NODES = 800
export const SETTLE_DURATION_MS = 3200
export const SIMMER_SLOWDOWN_MULT = 25

export function drawLabelWithBg(
  context: CanvasRenderingContext2D,
  data: Record<string, any>,
  settings: Record<string, any>,
): void {
  if (!data.label) return
  const size = settings.labelSize
  const font = settings.labelFont
  const weight = settings.labelWeight
  const color = data.labelColor || 'rgba(255, 255, 255, 0.88)'
  const bgColor = data.labelBgColor || 'rgba(var(--cp-paper-deep-rgb), 0.75)'

  context.font = `${weight} ${size}px ${font}`
  const textWidth = context.measureText(data.label).width
  const x = data.x + data.size + 3
  const y = data.y + size / 3

  const px = 4
  const r = 3
  const rx = x - px
  const ry = y - size + 1
  const rw = textWidth + px * 2
  const rh = size + 3
  context.fillStyle = bgColor
  context.beginPath()
  context.moveTo(rx + r, ry)
  context.lineTo(rx + rw - r, ry)
  context.quadraticCurveTo(rx + rw, ry, rx + rw, ry + r)
  context.lineTo(rx + rw, ry + rh - r)
  context.quadraticCurveTo(rx + rw, ry + rh, rx + rw - r, ry + rh)
  context.lineTo(rx + r, ry + rh)
  context.quadraticCurveTo(rx, ry + rh, rx, ry + rh - r)
  context.lineTo(rx, ry + r)
  context.quadraticCurveTo(rx, ry, rx + r, ry)
  context.closePath()
  context.fill()

  context.fillStyle = color
  context.fillText(data.label, x, y)
}

export function drawHoverWithBg(
  context: CanvasRenderingContext2D,
  data: Record<string, any>,
  settings: Record<string, any>,
): void {
  if (!data.label) return
  const size = settings.labelSize
  const font = settings.labelFont
  const weight = settings.labelWeight

  context.font = `${weight} ${size}px ${font}`
  const textWidth = context.measureText(data.label).width
  const x = data.x + data.size + 3
  const y = data.y + size / 3

  const px = 6
  const r = 3
  const rx = x - px
  const ry = y - size - 1
  const rw = textWidth + px * 2
  const rh = size + 7

  context.save()
  context.shadowColor = 'rgba(0, 0, 0, 0.5)'
  context.shadowBlur = 8
  context.shadowOffsetY = 2
  context.fillStyle = 'rgba(244, 238, 224, 0.97)'
  context.beginPath()
  context.moveTo(rx + r, ry)
  context.lineTo(rx + rw - r, ry)
  context.quadraticCurveTo(rx + rw, ry, rx + rw, ry + r)
  context.lineTo(rx + rw, ry + rh - r)
  context.quadraticCurveTo(rx + rw, ry + rh, rx + rw - r, ry + rh)
  context.lineTo(rx + r, ry + rh)
  context.quadraticCurveTo(rx, ry + rh, rx, ry + rh - r)
  context.lineTo(rx, ry + r)
  context.quadraticCurveTo(rx, ry, rx + r, ry)
  context.closePath()
  context.fill()
  context.restore()

  context.fillStyle = 'rgba(20, 17, 10, 0.95)'
  context.fillText(data.label, x, y)
}

export const BorderedNodeProgram = createNodeBorderProgram({
  borders: [
    { size: { value: 0.12 }, color: { value: '#2e2a20' } },
    { size: { fill: true }, color: { attribute: 'color' } },
  ],
  drawLabel: drawLabelWithBg,
})

/**
 * Manages the ForceAtlas2 web worker lifecycle (burst -> ambient simmer ->
 * drag re-heat -> visibility pause -> kill).
 */
export class OrganicSettleController {
  private fa2: InstanceType<typeof FA2Layout> | null = null
  private timer: ReturnType<typeof setTimeout> | null = null
  private graph: Graph | null = null

  stop() {
    if (this.timer) {
      clearTimeout(this.timer)
      this.timer = null
    }
    if (this.fa2) {
      try { this.fa2.kill() } catch { /* worker already gone */ }
      this.fa2 = null
    }
  }

  start(graph: Graph | null) {
    this.stop()
    this.graph = graph
    if (!graph || graph.order === 0 || graph.order > SETTLE_MAX_NODES) return
    const settings = inferSettings(graph)
    this.fa2 = new FA2Layout(graph, {
      settings: {
        ...settings,
        slowDown: (settings.slowDown ?? 1) * 4,
        gravity: 0.5,
      },
    })
    this.fa2.start()
    this.timer = setTimeout(() => this.simmer(), SETTLE_DURATION_MS)
  }

  reheat(graph: Graph | null) {
    this.graph = graph
    if (!graph || graph.order === 0 || graph.order > SETTLE_MAX_NODES) return
    if (this.timer) clearTimeout(this.timer)
    try { this.fa2?.kill() } catch { /* gone */ }
    const settings = inferSettings(graph)
    this.fa2 = new FA2Layout(graph, {
      settings: {
        ...settings,
        slowDown: (settings.slowDown ?? 1) * 6,
        gravity: 0.45,
      },
    })
    this.fa2.start()
    this.timer = setTimeout(() => this.simmer(), 1600)
  }

  setHidden(hidden: boolean) {
    if (!this.fa2) return
    if (hidden) {
      try { this.fa2.stop() } catch { /* gone */ }
    } else {
      try { this.fa2.start() } catch { /* gone */ }
    }
  }

  private simmer() {
    if (!this.graph || !this.fa2) return
    try { this.fa2.kill() } catch { /* gone */ }
    const settings = inferSettings(this.graph)
    this.fa2 = new FA2Layout(this.graph, {
      settings: {
        ...settings,
        slowDown: (settings.slowDown ?? 1) * SIMMER_SLOWDOWN_MULT,
        gravity: 0.4,
      },
    })
    this.fa2.start()
    this.timer = null
  }
}
