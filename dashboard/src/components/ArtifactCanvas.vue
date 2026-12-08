<template>
  <div
    ref="stageRef"
    class="canvas-stage"
    :class="{ 'is-panning': panning, 'dark-preview': darkPreview }"
    @wheel.prevent="onWheel"
    @pointerdown="onPanStart"
    @pointermove="onPanMove"
    @pointerup="onPanEnd"
    @pointercancel="onPanEnd"
    @lostpointercapture="onPanEnd"
    @dblclick="onStageDblClick"
  >
    <div
      class="canvas-world"
      :style="{
        transform: `translate(${tx}px, ${ty}px) scale(${scale})`,
      }"
    >
      <!-- Canvas notes (title banners + sticky cards) -->
      <div
        v-for="note in visibleNotes"
        :key="note.id"
        class="canvas-note"
        :class="[
          note.kind === 'title1' ? 'note-title1' : 'note-sticky',
          note.fill ? `fill-${note.fill}` : '',
          note.size === 's' ? 'size-s' : '',
        ]"
        :style="{
          left: `${note.x}px`,
          top: `${note.y}px`,
          width: note.w ? `${note.w}px` : undefined,
          maxWidth: note.maxW ? `${note.maxW}px` : undefined,
        }"
      >
        {{ note.text }}
      </div>

      <!-- Canvas boards -->
      <article
        v-for="board in visibleBoards"
        :key="board.file"
        class="canvas-board"
        :class="{ 'board-interactive': activeInteractFile === board.file }"
        :style="{
          left: `${board.x}px`,
          top: `${board.y}px`,
          width: `${board.w}px`,
        }"
      >
        <header class="board-chrome" @pointerdown.stop>
          <div class="board-chrome-left">
            <span class="board-title" :title="board.file">{{ board.title || board.file }}</span>
            <span class="board-dims">{{ board.w }}×{{ board.h }}</span>
          </div>
          <div class="board-chrome-actions">
            <button
              v-if="interactiveMode"
              type="button"
              class="board-btn"
              :class="{ active: activeInteractFile === board.file }"
              :title="
                activeInteractFile === board.file
                  ? 'Return to canvas pan/zoom'
                  : 'Click inside this board directly on the canvas'
              "
              @click.stop="toggleInlineInteract(board.file)"
            >
              {{ activeInteractFile === board.file ? 'Done' : 'Interact' }}
            </button>
            <button
              type="button"
              class="board-btn primary"
              title="Open full-screen preview of this board"
              @click.stop="emit('openBoard', board.file)"
            >
              Open →
            </button>
          </div>
        </header>

        <div
          class="board-frame"
          :style="{
            width: `${board.w}px`,
            height: `${board.h}px`,
          }"
        >
          <iframe
            class="board-iframe"
            :src="boardRawUrl(board.file)"
            :sandbox="interactiveMode ? 'allow-scripts' : ''"
            referrerpolicy="no-referrer"
            loading="lazy"
            :title="board.title || board.file"
          />
          <div
            v-if="activeInteractFile !== board.file"
            class="board-shield"
            title="Drag to pan · Wheel to zoom · Double-click to open board"
            @dblclick.stop="emit('openBoard', board.file)"
          />
        </div>
      </article>
    </div>

    <div class="canvas-hud" @pointerdown.stop @wheel.stop>
      <span class="hud-count">{{ visibleBoards.length }} {{ visibleBoards.length === 1 ? 'board' : 'boards' }}</span>
      <span class="hud-sep" aria-hidden="true" />
      <button type="button" class="hud-btn" title="Zoom out" @click="zoomBy(0.8)">−</button>
      <span class="hud-zoom">{{ Math.round(scale * 100) }}%</span>
      <button type="button" class="hud-btn" title="Zoom in" @click="zoomBy(1.25)">+</button>
      <span class="hud-sep" aria-hidden="true" />
      <button type="button" class="hud-btn" title="Fit all boards into view" @click="fitToView">Fit</button>
      <button type="button" class="hud-btn" title="Reset zoom to 100%" @click="setZoomOne">100%</button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { DesignCanvas, DesignCanvasBoard, DesignCanvasNote } from '@/utils/designCanvas'

const props = defineProps<{
  slug: string
  version: number | null
  canvas: DesignCanvas
  activePageId: string | null
  interactiveMode: boolean
  darkPreview: boolean
}>()

const emit = defineEmits<{
  openBoard: [filename: string]
}>()

const stageRef = ref<HTMLElement | null>(null)
const tx = ref(40)
const ty = ref(40)
const scale = ref(0.4)
const panning = ref(false)
const activeInteractFile = ref<string | null>(null)

const MIN_SCALE = 0.06
const MAX_SCALE = 2.0

let panStartX = 0
let panStartY = 0
let panOriginTx = 0
let panOriginTy = 0
let resizeObserver: ResizeObserver | null = null
let hasAutoFitted = false

const visibleBoards = computed<Array<DesignCanvasBoard & { file: string }>>(() => {
  const hasPages = props.canvas.pages.length > 0
  const pageId = props.activePageId
  const orderedKeys: string[] = []
  const seen = new Set<string>()
  for (const key of props.canvas.order) {
    if (key in props.canvas.boards && !seen.has(key)) {
      orderedKeys.push(key)
      seen.add(key)
    }
  }
  for (const key of Object.keys(props.canvas.boards)) {
    if (!seen.has(key)) {
      orderedKeys.push(key)
      seen.add(key)
    }
  }
  const out: Array<DesignCanvasBoard & { file: string }> = []
  for (const file of orderedKeys) {
    const b = props.canvas.boards[file]
    if (!b) continue
    if (hasPages && pageId && b.page && b.page !== pageId) continue
    out.push({ ...b, file })
  }
  return out
})

const visibleNotes = computed<Array<DesignCanvasNote & { id: string }>>(() => {
  const hasPages = props.canvas.pages.length > 0
  const pageId = props.activePageId
  const out: Array<DesignCanvasNote & { id: string }> = []
  for (const [id, note] of Object.entries(props.canvas.notes)) {
    if (hasPages && pageId && note.page && note.page !== pageId) continue
    out.push({ ...note, id })
  }
  return out
})

function boardRawUrl(file: string): string {
  const params = new URLSearchParams()
  if (props.version != null) params.set('version', String(props.version))
  params.set('file', file)
  if (props.interactiveMode) params.set('interactive', '1')
  return `/api/artifacts/${encodeURIComponent(props.slug)}/raw?${params.toString()}`
}

function toggleInlineInteract(file: string) {
  activeInteractFile.value = activeInteractFile.value === file ? null : file
}

function clampScale(s: number): number {
  return Math.max(MIN_SCALE, Math.min(MAX_SCALE, s))
}

function fitToView() {
  const el = stageRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  if (rect.width < 40 || rect.height < 40) return

  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity

  for (const b of visibleBoards.value) {
    minX = Math.min(minX, b.x)
    minY = Math.min(minY, b.y - 44)
    maxX = Math.max(maxX, b.x + b.w)
    maxY = Math.max(maxY, b.y + b.h)
  }
  for (const n of visibleNotes.value) {
    const nw = n.w ?? Math.min(n.maxW ?? 600, 1400)
    const nh = n.kind === 'title1' ? 120 : 280
    minX = Math.min(minX, n.x)
    minY = Math.min(minY, n.y)
    maxX = Math.max(maxX, n.x + nw)
    maxY = Math.max(maxY, n.y + nh)
  }

  if (!Number.isFinite(minX) || !Number.isFinite(maxX)) {
    tx.value = 40
    ty.value = 40
    scale.value = 0.5
    return
  }

  const contentW = Math.max(100, maxX - minX)
  const contentH = Math.max(100, maxY - minY)
  const pad = 48
  const availW = Math.max(120, rect.width - pad * 2)
  const availH = Math.max(120, rect.height - pad * 2 - 44)
  const nextScale = clampScale(Math.min(availW / contentW, availH / contentH, 1.0))

  scale.value = nextScale
  tx.value = Math.round((rect.width - contentW * nextScale) / 2 - minX * nextScale)
  ty.value = Math.round((rect.height - 36 - contentH * nextScale) / 2 - minY * nextScale)
  hasAutoFitted = true
}

function zoomAt(nextScale: number, anchorX: number, anchorY: number) {
  const clamped = clampScale(nextScale)
  const ratio = clamped / scale.value
  tx.value = anchorX - (anchorX - tx.value) * ratio
  ty.value = anchorY - (anchorY - ty.value) * ratio
  scale.value = clamped
}

function zoomBy(factor: number) {
  const el = stageRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  zoomAt(scale.value * factor, rect.width / 2, rect.height / 2)
}

function setZoomOne() {
  const el = stageRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  zoomAt(1, rect.width / 2, rect.height / 2)
}

function onWheel(e: WheelEvent) {
  const el = stageRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  const mx = e.clientX - rect.left
  const my = e.clientY - rect.top
  const factor = e.deltaY < 0 ? 1.12 : 1 / 1.12
  zoomAt(scale.value * factor, mx, my)
}

function onPanStart(e: PointerEvent) {
  if (e.button !== 0) return
  panning.value = true
  panStartX = e.clientX
  panStartY = e.clientY
  panOriginTx = tx.value
  panOriginTy = ty.value
  try {
    ;(e.currentTarget as HTMLElement | null)?.setPointerCapture(e.pointerId)
  } catch {
    // ignore if pointer capture unavailable
  }
}

function onPanMove(e: PointerEvent) {
  if (!panning.value) return
  tx.value = panOriginTx + (e.clientX - panStartX)
  ty.value = panOriginTy + (e.clientY - panStartY)
}

function onPanEnd(e: PointerEvent) {
  if (!panning.value) return
  panning.value = false
  try {
    ;(e.currentTarget as HTMLElement | null)?.releasePointerCapture(e.pointerId)
  } catch {
    // ignore if capture already released
  }
}

function onStageDblClick() {
  fitToView()
}

watch(
  () => [props.slug, props.version, props.activePageId, props.canvas],
  async () => {
    activeInteractFile.value = null
    await nextTick()
    fitToView()
  }
)

watch(
  () => props.interactiveMode,
  (on) => {
    if (!on) activeInteractFile.value = null
  }
)

onMounted(async () => {
  await nextTick()
  fitToView()
  if (typeof ResizeObserver !== 'undefined' && stageRef.value) {
    resizeObserver = new ResizeObserver(() => {
      if (!hasAutoFitted) fitToView()
    })
    resizeObserver.observe(stageRef.value)
  }
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
})
</script>

<style scoped>
.canvas-stage {
  position: relative;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
  cursor: grab;
  user-select: none;
  touch-action: none;
  background-color: var(--cp-paper-deep);
  background-image: radial-gradient(rgba(var(--cp-ink-rgb), 0.14) 1px, transparent 1px);
  background-size: 20px 20px;
}

.canvas-stage.is-panning {
  cursor: grabbing;
}

.canvas-world {
  position: absolute;
  top: 0;
  left: 0;
  transform-origin: 0 0;
  will-change: transform;
}

.canvas-note {
  position: absolute;
  box-sizing: border-box;
  pointer-events: auto;
}

.note-title1 {
  font-family: var(--cp-font-display);
  font-size: 72px;
  font-weight: 600;
  line-height: 1.15;
  color: var(--cp-ink);
  white-space: pre-wrap;
  letter-spacing: -0.015em;
}

.note-sticky {
  padding: 20px 24px;
  border-radius: 10px;
  border: 1px solid var(--cp-rule-strong);
  border-left: 6px solid var(--cp-gold);
  background: var(--cp-paper);
  color: var(--cp-ink);
  font-family: var(--cp-font-body);
  font-size: 18px;
  line-height: 1.5;
  white-space: pre-line;
  word-break: break-word;
  box-shadow: 0 8px 28px rgba(var(--cp-ink-rgb), 0.08);
  user-select: text;
}

.note-sticky.size-s {
  font-size: 15px;
  padding: 16px 20px;
}

.note-sticky.fill-blue {
  border-left-color: #2563eb;
  background: rgba(37, 99, 235, 0.07);
}

.note-sticky.fill-green {
  border-left-color: #15803d;
  background: rgba(21, 128, 61, 0.07);
}

.note-sticky.fill-teal {
  border-left-color: #0d9488;
  background: rgba(13, 148, 136, 0.08);
}

.note-sticky.fill-orange {
  border-left-color: #d97706;
  background: rgba(217, 119, 6, 0.08);
}

.note-sticky.fill-yellow {
  border-left-color: #ca8a04;
  background: rgba(202, 138, 4, 0.09);
}

.note-sticky.fill-pink {
  border-left-color: #db2777;
  background: rgba(219, 39, 119, 0.07);
}

.canvas-board {
  position: absolute;
  display: flex;
  flex-direction: column;
}

.board-chrome {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 6px 2px 10px;
  cursor: default;
}

.board-chrome-left {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}

.board-title {
  font-family: var(--cp-font-body);
  font-size: 20px;
  font-weight: 600;
  color: var(--cp-ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.board-dims {
  font-family: var(--cp-font-mono);
  font-size: 14px;
  color: var(--cp-ink-mute);
  flex-shrink: 0;
}

.board-chrome-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.board-btn {
  padding: 5px 12px;
  border-radius: 6px;
  border: 1px solid var(--cp-rule-strong);
  background: var(--cp-paper);
  color: var(--cp-ink);
  font-family: var(--cp-font-body);
  font-size: 14px;
  font-weight: 500;
  cursor: pointer;
}

.board-btn:hover {
  border-color: var(--cp-gold);
}

.board-btn.active,
.board-btn.primary {
  background: var(--cp-gold-faint);
  border-color: var(--cp-gold);
  color: var(--cp-ink);
}

.board-frame {
  position: relative;
  background: #ffffff;
  border-radius: 8px;
  overflow: hidden;
  border: 2px solid var(--cp-rule-strong);
  box-shadow: 0 14px 40px rgba(var(--cp-ink-rgb), 0.14);
}

.canvas-board.board-interactive .board-frame {
  border-color: var(--cp-gold);
  box-shadow: 0 0 0 3px var(--cp-gold-faint), 0 14px 40px rgba(var(--cp-ink-rgb), 0.18);
}

.board-iframe {
  width: 100%;
  height: 100%;
  border: 0;
  display: block;
  background: #ffffff;
  transition: filter 180ms ease;
}

.canvas-stage.dark-preview .board-frame {
  background: #141414;
}

.canvas-stage.dark-preview .board-iframe {
  filter: invert(0.92) hue-rotate(180deg) contrast(0.96);
}

.board-shield {
  position: absolute;
  inset: 0;
  z-index: 2;
  cursor: grab;
}

.canvas-stage.is-panning .board-shield {
  cursor: grabbing;
}

.canvas-hud {
  position: absolute;
  right: 16px;
  bottom: 16px;
  z-index: 10;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 5px 8px;
  border-radius: 8px;
  border: 1px solid var(--cp-rule-strong);
  background: var(--cp-paper);
  color: var(--cp-ink);
  box-shadow: 0 4px 16px rgba(var(--cp-ink-rgb), 0.12);
  font-size: 12px;
}

.hud-count {
  padding: 0 6px;
  color: var(--cp-ink-mute);
  font-family: var(--cp-font-mono);
  font-size: 11px;
}

.hud-zoom {
  min-width: 40px;
  text-align: center;
  font-family: var(--cp-font-mono);
  font-size: 11.5px;
  color: var(--cp-ink);
}

.hud-sep {
  width: 1px;
  height: 14px;
  background: var(--cp-rule-strong);
  margin: 0 2px;
}

.hud-btn {
  padding: 3px 8px;
  border-radius: 5px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--cp-ink);
  font-size: 12px;
  cursor: pointer;
}

.hud-btn:hover {
  background: var(--cp-paper-raised);
  border-color: var(--cp-rule);
}
</style>
