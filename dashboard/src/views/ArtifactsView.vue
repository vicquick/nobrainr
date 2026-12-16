<template>
  <div
    class="artifacts-page"
    :class="{
      'mobile-detail-open': isMobile && !!selectedSlug,
      'is-fullscreen': fullscreen,
      'is-resizing': resizing,
    }"
    :style="!isMobile && !fullscreen ? { '--sidebar-w': `${sidebarWidth}px` } : undefined"
  >
    <aside class="artifacts-sidebar" aria-label="Artifacts list">
      <div class="sidebar-header">
        <div class="sidebar-heading">
          <span class="sidebar-eyebrow">nobrainr</span>
          <h1 class="sidebar-title">Artifacts</h1>
        </div>
        <span class="sidebar-count">{{ artifacts.length }}</span>
      </div>

      <div class="sidebar-controls">
        <input
          v-model="searchQuery"
          type="search"
          class="folio-input"
          placeholder="Search slug, title, summary…"
          aria-label="Search artifacts"
          @input="onSearchInput"
        />
        <div class="source-pills" role="group" aria-label="Filter by source">
          <button
            v-for="opt in sourceOptions"
            :key="opt.value"
            type="button"
            class="pill"
            :class="{ active: sourceFilter === opt.value }"
            @click="setSourceFilter(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>

      <div v-if="loadingList" class="sidebar-empty">Loading artifacts…</div>
      <div v-else-if="listError" class="sidebar-error">{{ listError }}</div>
      <div v-else-if="artifacts.length === 0" class="sidebar-empty">No artifacts found.</div>

      <ul v-else class="artifact-list">
        <li
          v-for="item in artifacts"
          :key="item.slug"
          class="artifact-item"
          :class="{ active: selectedSlug === item.slug, pinned: !!item.pinned }"
          role="button"
          tabindex="0"
          @click="selectArtifact(item.slug)"
          @keydown.enter.prevent="selectArtifact(item.slug)"
          @keydown.space.prevent="selectArtifact(item.slug)"
        >
          <div class="item-top">
            <span class="item-title">{{ item.title }}</span>
            <span class="item-right">
              <button
                type="button"
                class="star-btn"
                :class="{ pinned: !!item.pinned }"
                :aria-pressed="!!item.pinned"
                :aria-label="item.pinned ? `Unpin ${item.title}` : `Pin ${item.title}`"
                :title="item.pinned ? 'Unpin artifact' : 'Pin artifact to top'"
                @click.stop="togglePin(item.slug)"
                @keydown.enter.stop
                @keydown.space.stop
              >
                <svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true">
                  <polygon
                    points="12 2.5 15.09 8.76 22 9.77 17 14.64 18.18 21.52 12 18.27 5.82 21.52 7 14.64 2 9.77 8.91 8.76 12 2.5"
                    :fill="item.pinned ? 'currentColor' : 'none'"
                    stroke="currentColor"
                    stroke-width="1.8"
                    stroke-linejoin="round"
                  />
                </svg>
              </button>
              <span class="item-ver">v{{ item.version }}</span>
              <span class="item-arrow" aria-hidden="true">→</span>
            </span>
          </div>
          <div class="item-slug">{{ item.slug }}</div>
          <div class="item-meta">
            <span class="badge">{{ item.source }}</span>
            <span class="badge muted">{{ shortType(item.content_type) }}</span>
            <span v-if="htmlBoards(item.available_files).length > 1" class="badge muted">
              {{ htmlBoards(item.available_files).length }} boards
            </span>
          </div>
        </li>
      </ul>
    </aside>

    <div
      v-if="!isMobile && !fullscreen"
      class="resize-handle"
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize artifacts list and preview"
      :aria-valuenow="sidebarWidth"
      :aria-valuemin="MIN_SIDEBAR_WIDTH"
      :aria-valuemax="maxSidebarWidth"
      tabindex="0"
      title="Drag to resize · Double-click to reset"
      @pointerdown="onResizeStart"
      @pointermove="onResizeMove"
      @pointerup="onResizeEnd"
      @pointercancel="onResizeEnd"
      @lostpointercapture="onResizeEnd"
      @dblclick="resetSidebarWidth"
      @keydown="onResizeKeyDown"
    >
      <span class="resize-grip" aria-hidden="true" />
    </div>

    <section class="artifacts-main" aria-label="Artifact preview">
      <div v-if="!selectedSlug" class="empty-stage">
        <p>Select an artifact from the list to open it in an isolated sandbox.</p>
      </div>

      <div v-else-if="loadingDetail && !detail" class="empty-stage">Loading artifact…</div>
      <div v-else-if="detailError" class="empty-stage error-text">
        <button
          v-if="isMobile"
          type="button"
          class="pill back-btn"
          @click="closeMobileDetail"
        >
          ← Artifacts
        </button>
        <p>{{ detailError }}</p>
      </div>

      <template v-else-if="detail">
        <header class="detail-header" :class="{ compact: fullscreen }">
          <div class="detail-top-row">
            <div class="detail-title-bar">
              <button
                v-if="isMobile && !fullscreen"
                type="button"
                class="pill back-btn"
                aria-label="Back to artifacts list"
                @click="closeMobileDetail"
              >
                ← Artifacts
              </button>
              <button
                v-if="fullscreen"
                type="button"
                class="pill back-btn"
                aria-label="Exit fullscreen"
                @click="fullscreen = false"
              >
                ← Exit
              </button>
              <h2 class="detail-heading">{{ detail.title }}</h2>
            </div>

            <div class="detail-actions">
              <button
                v-if="!fullscreen && (detail.summary || detail.tags.length > 0 || detail.issue_refs.length > 0)"
                type="button"
                class="pill info-toggle"
                :class="{ active: showMeta }"
                :aria-expanded="showMeta"
                @click="showMeta = !showMeta"
              >
                Info
              </button>

              <span v-if="liveNotice" class="live-notice">{{ liveNotice }}</span>

              <label v-if="versions.length > 0" class="ver-select-label ver-chip-wrap">
                <span class="sr-only">Version</span>
                <!-- Closed state shows only "v2" using the same .pill chrome as all
                     other toolbar controls; the native select sits invisibly on top so
                     tap/keyboard still open the system picker. -->
                <span class="pill ver-chip" aria-hidden="true">v{{ selectedVersion }}</span>
                <select v-model.number="selectedVersion" class="ver-chip-select" @change="onVersionChange">
                  <option v-for="v in versions" :key="v.version" :value="v.version">
                    v{{ v.version }}{{ v.version === latestVersion ? ' (latest)' : '' }} · {{ formatDate(v.created_at) }}
                  </option>
                </select>
              </label>

              <div class="mode-tabs" role="group" aria-label="View mode">
                <button
                  v-if="hasCanvas"
                  type="button"
                  class="pill"
                  :class="{ active: viewMode === 'canvas' }"
                  @click="switchViewMode('canvas')"
                >
                  Canvas
                </button>
                <button
                  type="button"
                  class="pill"
                  :class="{ active: viewMode === 'preview' }"
                  @click="switchViewMode('preview')"
                >
                  Preview
                </button>
                <button
                  type="button"
                  class="pill"
                  :class="{ active: viewMode === 'source' }"
                  @click="switchViewMode('source')"
                >
                  Source
                </button>
              </div>

              <button
                v-if="(viewMode === 'preview' && isActiveHtml) || viewMode === 'canvas'"
                type="button"
                class="pill interactive-pill"
                :class="{ on: interactiveMode }"
                :aria-pressed="interactiveMode"
                title="Runs inline scripts inside an opaque null-origin sandbox (no cookies, no parent DOM, no network)."
                @click="interactiveMode = !interactiveMode"
              >
                <span class="interactive-dot" aria-hidden="true" />
                Interactive
              </button>

              <button
                v-if="viewMode === 'preview' && activeBoardMeta && !isMobile"
                type="button"
                class="pill"
                :class="{ active: framePreview }"
                :title="
                  framePreview
                    ? 'Stretch preview to full pane width'
                    : `Frame preview at board size (${activeBoardMeta.w}×${activeBoardMeta.h})`
                "
                @click="framePreview = !framePreview"
              >
                {{ framePreview ? `${activeBoardMeta.w}×${activeBoardMeta.h}` : 'Fill' }}
              </button>

              <button
                v-if="(viewMode === 'preview' && !isActiveMarkdown) || viewMode === 'canvas'"
                type="button"
                class="pill"
                :class="{ active: darkPreview }"
                :aria-pressed="darkPreview"
                :title="
                  darkPreview
                    ? 'Switch preview back to original light mode'
                    : 'Dark preview filter for light-mode artifacts (keeps sandbox isolated)'
                "
                @click="toggleDarkPreview"
              >
                {{ darkPreview ? '☀ Light' : '☾ Dark' }}
              </button>

              <button
                type="button"
                class="pill"
                :class="{ active: fullscreen }"
                :title="fullscreen ? 'Exit fullscreen (Esc)' : 'Open fullscreen'"
                @click="fullscreen = !fullscreen"
              >
                {{ fullscreen ? 'Close ✕' : 'Expand ⤢' }}
              </button>

              <button
                type="button"
                class="pill pin-pill"
                :class="{ pinned: !!detail.pinned }"
                :aria-pressed="!!detail.pinned"
                :aria-label="detail.pinned ? 'Unpin artifact' : 'Pin artifact to top'"
                :title="detail.pinned ? 'Unpin artifact' : 'Pin artifact to top'"
                @click="togglePin(detail.slug)"
              >
                <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
                  <polygon
                    points="12 2.5 15.09 8.76 22 9.77 17 14.64 18.18 21.52 12 18.27 5.82 21.52 7 14.64 2 9.77 8.91 8.76 12 2.5"
                    :fill="detail.pinned ? 'currentColor' : 'none'"
                    stroke="currentColor"
                    stroke-width="1.8"
                    stroke-linejoin="round"
                  />
                </svg>
              </button>

              <a
                class="pill"
                :href="rawDownloadUrl"
                :download="downloadFilename"
                :title="`Download ${downloadFilename}`"
              >
                Download ↓
              </a>

              <a
                class="pill"
                :href="rawOpenUrl"
                target="_blank"
                rel="noopener noreferrer"
                title="Open static sandboxed view in new tab"
              >
                Open ↗
              </a>
            </div>
          </div>

          <div v-if="!fullscreen && showMeta" class="detail-meta-drawer">
            <p v-if="detail.summary" class="detail-summary">{{ detail.summary }}</p>
            <div class="detail-chips">
              <span class="badge">{{ detail.slug }}</span>
              <span class="badge">{{ detail.source }}</span>
              <span class="badge muted">{{ detail.content_type }}</span>
              <span v-for="ref in detail.issue_refs" :key="ref" class="badge issue">{{ ref }}</span>
              <span v-for="t in detail.tags" :key="t" class="badge tag">#{{ t }}</span>
              <span v-if="detail.metadata?.claude_id_old" class="badge muted">
                claude-old: {{ detail.metadata.claude_id_old }}
              </span>
              <span v-if="detail.metadata?.claude_id_new" class="badge muted">
                claude-new: {{ detail.metadata.claude_id_new }}
              </span>
            </div>
          </div>
        </header>

        <div
          v-if="designCanvas && designCanvas.pages.length > 0"
          class="page-tabs"
          role="tablist"
          aria-label="Canvas pages"
        >
          <button
            v-for="pg in designCanvas.pages"
            :key="pg.id"
            type="button"
            role="tab"
            :aria-selected="activePageId === pg.id"
            class="page-tab"
            :class="{ active: activePageId === pg.id }"
            @click="selectPage(pg.id)"
          >
            {{ pg.name }}
          </button>
        </div>

        <div v-if="displayedFiles.length > 0" class="board-tabs" role="tablist" aria-label="Artifact boards">
          <button
            v-for="fname in displayedFiles"
            :key="fname"
            type="button"
            role="tab"
            :aria-selected="viewMode !== 'canvas' && selectedFile === fname"
            class="board-tab"
            :class="{ active: viewMode !== 'canvas' && selectedFile === fname }"
            :title="fname"
            @click="selectBoard(fname)"
          >
            <span class="board-tab-label">{{ boardLabel(fname) }}</span>
            <span v-if="boardDims(fname)" class="board-tab-dims">{{ boardDims(fname) }}</span>
          </button>
        </div>

        <ArtifactCanvas
          v-if="viewMode === 'canvas' && designCanvas && detail"
          :slug="detail.slug"
          :version="selectedVersion"
          :canvas="designCanvas"
          :active-page-id="activePageId"
          :interactive-mode="interactiveMode"
          :dark-preview="darkPreview"
          @open-board="openBoardFromCanvas"
        />

        <div
          v-else-if="viewMode === 'preview'"
          class="preview-wrap"
          :class="{
            'dark-preview': darkPreview && !isActiveMarkdown,
            'is-markdown': isActiveMarkdown,
            'is-framed': framePreview && !!activeBoardMeta && !isMobile && !isActiveMarkdown,
          }"
        >
          <div v-if="loadingDetail" class="preview-loading">Loading…</div>
          <!-- v-html is safe: renderMemoryMarkdown pipes through marked + DOMPurify
               with strict tag/attribute allowlists (no script/iframe/object/form/on*). -->
          <article v-if="isActiveMarkdown" class="markdown-preview">
            <div class="markdown-preview-inner cp-prose" v-html="renderedMarkdown" />
          </article>
          <div
            v-else-if="framePreview && activeBoardMeta && !isMobile"
            class="preview-frame-shell"
            :style="{
              width: `${activeBoardMeta.w}px`,
              height: `${activeBoardMeta.h}px`,
            }"
          >
            <iframe
              v-if="readyForIframe"
              :key="iframeKey"
              class="artifact-iframe"
              :src="rawPreviewUrl"
              :sandbox="iframeSandbox"
              referrerpolicy="no-referrer"
              :title="detail.title"
            />
          </div>
          <iframe
            v-else-if="readyForIframe"
            :key="iframeKey"
            class="artifact-iframe"
            :src="rawPreviewUrl"
            :sandbox="iframeSandbox"
            referrerpolicy="no-referrer"
            :title="detail.title"
          />
        </div>

        <pre v-else class="source-view"><code>{{ detail.content ?? '' }}</code></pre>
      </template>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '@/api/transport'
import ArtifactCanvas from '@/components/ArtifactCanvas.vue'
import { renderMemoryMarkdown } from '@/composables/useMarkdown'
import { useLiveRefresh } from '@/composables/useSSE'
import { usePersistedBool, usePersistedNumber } from '@/composables/usePersistedRef'
import { buildArtifactDownloadFilename } from '@/utils/artifactDownload'
import { parseDesignCanvas, type DesignCanvas, type DesignCanvasBoard } from '@/utils/designCanvas'

interface ArtifactSummary {
  id: string
  slug: string
  title: string
  content_type: string
  version: number
  content_hash: string
  summary: string | null
  tags: string[]
  source: string
  issue_refs: string[]
  metadata: Record<string, unknown>
  available_files: string[]
  pinned?: boolean
  pinned_at?: string | null
  preview_url: string
  raw_url: string
  created_at: string
  updated_at: string
}

interface ArtifactDetail extends ArtifactSummary {
  content?: string
  file?: string
  latest_version?: number
  versions_count?: number
}

interface ArtifactVersion {
  version: number
  title: string
  content_type: string
  content_hash: string
  summary: string | null
  change_note: string | null
  created_at: string
}

const route = useRoute()
const router = useRouter()

const sourceOptions = [
  { value: '', label: 'All' },
  { value: 'claude-code', label: 'Claude' },
  { value: 'agy', label: 'AGY' },
  { value: 'codex', label: 'Codex' },
  { value: 'manual', label: 'Manual' },
]

const artifacts = ref<ArtifactSummary[]>([])
const loadingList = ref(false)
const listError = ref<string | null>(null)
const searchQuery = ref('')
const sourceFilter = ref('')

const selectedSlug = ref<string | null>(null)
const selectedVersion = ref<number | null>(null)
const selectedFile = ref<string | null>(null)
const detail = ref<ArtifactDetail | null>(null)
const versions = ref<ArtifactVersion[]>([])
const loadingDetail = ref(false)
const detailError = ref<string | null>(null)

const viewMode = ref<'canvas' | 'preview' | 'source'>('preview')
const interactiveMode = ref(true)
const fullscreen = ref(false)
const framePreview = ref(false)
const designCanvas = ref<DesignCanvas | null>(null)
const activePageId = ref<string | null>(null)
const liveNotice = ref<string | null>(null)
let liveNoticeTimer: number | undefined
const isMobile = ref(typeof window !== 'undefined' ? window.innerWidth <= 900 : false)
const showMeta = ref(typeof window !== 'undefined' ? window.innerWidth > 900 : true)

const DARK_PREVIEW_KEY = 'nobrainr.artifacts.darkPreview'
const SIDEBAR_WIDTH_KEY = 'nobrainr.artifacts.sidebarWidth'
const DEFAULT_SIDEBAR_WIDTH = 320
const MIN_SIDEBAR_WIDTH = 220

const viewportWidth = ref(typeof window !== 'undefined' ? window.innerWidth : 1440)
const maxSidebarWidth = computed(() =>
  Math.max(MIN_SIDEBAR_WIDTH, Math.min(720, Math.floor(viewportWidth.value * 0.55)))
)
function clampSidebarWidth(w: number): number {
  return Math.max(MIN_SIDEBAR_WIDTH, Math.min(maxSidebarWidth.value, Math.round(w)))
}

const darkPreview = usePersistedBool(DARK_PREVIEW_KEY, false)
const persistedSidebarWidth = usePersistedNumber(
  SIDEBAR_WIDTH_KEY,
  DEFAULT_SIDEBAR_WIDTH,
  clampSidebarWidth
)
const sidebarWidth = ref(clampSidebarWidth(persistedSidebarWidth.value))
const resizing = ref(false)

let searchTimer: number | undefined
let mobileMql: MediaQueryList | null = null
let dragStartX = 0
let dragStartWidth = DEFAULT_SIDEBAR_WIDTH

function toggleDarkPreview() {
  darkPreview.value = !darkPreview.value
}

function saveSidebarWidth(w: number) {
  persistedSidebarWidth.value = w
}

function onResizeStart(e: PointerEvent) {
  if (e.button !== 0 || isMobile.value || fullscreen.value) return
  resizing.value = true
  dragStartX = e.clientX
  dragStartWidth = sidebarWidth.value
  try {
    ;(e.currentTarget as HTMLElement | null)?.setPointerCapture(e.pointerId)
  } catch {
    // ignore if capture unsupported
  }
}

function onResizeMove(e: PointerEvent) {
  if (!resizing.value) return
  sidebarWidth.value = clampSidebarWidth(dragStartWidth + (e.clientX - dragStartX))
}

function onResizeEnd(e: PointerEvent) {
  if (!resizing.value) return
  resizing.value = false
  try {
    ;(e.currentTarget as HTMLElement | null)?.releasePointerCapture(e.pointerId)
  } catch {
    // ignore if capture already released
  }
  saveSidebarWidth(sidebarWidth.value)
}

function resetSidebarWidth() {
  sidebarWidth.value = clampSidebarWidth(DEFAULT_SIDEBAR_WIDTH)
  saveSidebarWidth(sidebarWidth.value)
}

function onResizeKeyDown(e: KeyboardEvent) {
  let next: number | null = null
  if (e.key === 'ArrowLeft') next = clampSidebarWidth(sidebarWidth.value - 24)
  else if (e.key === 'ArrowRight') next = clampSidebarWidth(sidebarWidth.value + 24)
  else if (e.key === 'Home') next = MIN_SIDEBAR_WIDTH
  else if (e.key === 'End') next = maxSidebarWidth.value
  if (next != null) {
    e.preventDefault()
    sidebarWidth.value = next
    saveSidebarWidth(next)
  }
}

function onWindowResize() {
  viewportWidth.value = window.innerWidth
  sidebarWidth.value = clampSidebarWidth(sidebarWidth.value)
}

function onMobileChange(e: MediaQueryListEvent) {
  isMobile.value = e.matches
  if (e.matches) {
    showMeta.value = false
  }
}

function onKeyDown(e: KeyboardEvent) {
  if (e.key === 'Escape' && fullscreen.value) {
    fullscreen.value = false
  }
}

function shortType(ct: string): string {
  if (ct === 'text/html') return 'html'
  if (ct === 'text/markdown') return 'md'
  if (ct === 'image/svg+xml') return 'svg'
  if (ct === 'application/vnd.ant.react') return 'react'
  if (ct === 'application/json') return 'json'
  return 'text'
}

function htmlBoards(files: string[]): string[] {
  return files.filter((f) => f.toLowerCase().endsWith('.html') || f.toLowerCase().endsWith('.htm'))
}

function formatDate(iso: string): string {
  try {
    return new Date(iso).toLocaleDateString('de-DE', {
      day: '2-digit',
      month: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    })
  } catch {
    return iso
  }
}

const isActiveHtml = computed(() => {
  if (!detail.value) return false
  if (selectedFile.value) {
    const low = selectedFile.value.toLowerCase()
    return low.endsWith('.html') || low.endsWith('.htm')
  }
  return detail.value.content_type === 'text/html'
})

const isActiveMarkdown = computed(() => {
  if (!detail.value) return false
  if (selectedFile.value) {
    const low = selectedFile.value.toLowerCase()
    return low.endsWith('.md') || low.endsWith('.markdown')
  }
  return detail.value.content_type === 'text/markdown'
})

const renderedMarkdown = computed(() => {
  if (!isActiveMarkdown.value) return ''
  return renderMemoryMarkdown(detail.value?.content ?? '')
})

// Avoid mounting the iframe before a multi-board artifact's initial board is picked.
const readyForIframe = computed(() => {
  if (!detail.value) return false
  if (detail.value.available_files.length > 0 && !selectedFile.value) return false
  return true
})

// NEVER include allow-same-origin: iframe always runs in an opaque null origin.
const iframeSandbox = computed(() =>
  interactiveMode.value && isActiveHtml.value ? 'allow-scripts' : ''
)

function buildRawUrl(includeInteractive: boolean, asDownload = false): string {
  if (!detail.value) return 'about:blank'
  const params = new URLSearchParams()
  if (selectedVersion.value != null) params.set('version', String(selectedVersion.value))
  if (selectedFile.value) params.set('file', selectedFile.value)
  if (!asDownload && includeInteractive && interactiveMode.value && isActiveHtml.value) {
    params.set('interactive', '1')
  }
  if (asDownload) {
    params.set('download', '1')
  }
  const qs = params.toString()
  return `/api/artifacts/${encodeURIComponent(detail.value.slug)}/raw${qs ? '?' + qs : ''}`
}

const rawPreviewUrl = computed(() => buildRawUrl(true))
// New-tab open and download links are always static-only (server also enforces Sec-Fetch-Dest == iframe).
const rawOpenUrl = computed(() => buildRawUrl(false))
const rawDownloadUrl = computed(() => buildRawUrl(false, true))
const downloadFilename = computed(() => {
  if (!detail.value) return 'artifact.txt'
  return buildArtifactDownloadFilename(detail.value.slug, detail.value.content_type, selectedFile.value)
})

const iframeKey = computed(() => `${rawPreviewUrl.value}|${iframeSandbox.value}`)

const hasCanvas = computed(() => !!designCanvas.value && Object.keys(designCanvas.value.boards).length > 0)

const latestVersion = computed<number | null>(() => {
  if (versions.value.length > 0) {
    return Math.max(...versions.value.map((v) => v.version))
  }
  return detail.value?.latest_version ?? detail.value?.version ?? null
})

const displayedFiles = computed<string[]>(() => {
  if (!detail.value) return []
  const avail = detail.value.available_files
  const canvas = designCanvas.value
  if (!canvas) {
    return viewMode.value === 'source' ? avail : avail.filter((f) => f !== 'canvas.json')
  }
  const availSet = new Set(avail)
  const ordered: string[] = []
  const seen = new Set<string>()
  for (const key of canvas.order) {
    if (availSet.has(key) && !seen.has(key)) {
      ordered.push(key)
      seen.add(key)
    }
  }
  for (const key of avail) {
    if (key === 'canvas.json' || seen.has(key)) continue
    ordered.push(key)
    seen.add(key)
  }
  const hasPages = canvas.pages.length > 0
  const pageId = activePageId.value
  const filtered = ordered.filter((f) => {
    if (!hasPages || !pageId) return true
    const meta = canvas.boards[f]
    return !meta?.page || meta.page === pageId
  })
  if (viewMode.value === 'source' && availSet.has('canvas.json')) {
    filtered.push('canvas.json')
  }
  return filtered
})

const activeBoardMeta = computed<DesignCanvasBoard | null>(() => {
  if (!designCanvas.value || !selectedFile.value) return null
  return designCanvas.value.boards[selectedFile.value] ?? null
})

function boardLabel(fname: string): string {
  const title = designCanvas.value?.boards[fname]?.title
  return title || fname
}

function boardDims(fname: string): string {
  const b = designCanvas.value?.boards[fname]
  return b ? `${b.w}×${b.h}` : ''
}

function flashLiveNotice(msg: string) {
  liveNotice.value = msg
  window.clearTimeout(liveNoticeTimer)
  liveNoticeTimer = window.setTimeout(() => {
    liveNotice.value = null
  }, 4000)
}

async function loadCanvasJson(slug: string, version: number | null): Promise<DesignCanvas | null> {
  try {
    const data = await api.getJson<ArtifactDetail>(`/api/artifacts/${encodeURIComponent(slug)}`, {
      params: { version: version ?? undefined, file: 'canvas.json' },
    })
    if (typeof data.content !== 'string') return null
    return parseDesignCanvas(data.content)
  } catch {
    return null
  }
}

async function loadList(silent = false) {
  if (!silent) {
    loadingList.value = true
    listError.value = null
  }
  try {
    const data = await api.getJson<{ artifacts?: ArtifactSummary[] }>('/api/artifacts', {
      params: {
        q: searchQuery.value.trim() || undefined,
        source: sourceFilter.value || undefined,
        limit: 100,
      },
    })
    artifacts.value = data.artifacts ?? []
    // Desktop split-pane auto-opens the first item; mobile stays on the list until tapped.
    if (!silent && !isMobile.value && !selectedSlug.value && artifacts.value.length > 0) {
      await selectArtifact(artifacts.value[0].slug, false)
    }
  } catch (err) {
    if (!silent) {
      listError.value = err instanceof Error ? err.message : String(err)
    }
  } finally {
    if (!silent) {
      loadingList.value = false
    }
  }
}

async function loadVersions(slug: string) {
  try {
    const data = await api.getJson<{ versions?: ArtifactVersion[] }>(
      `/api/artifacts/${encodeURIComponent(slug)}/versions`
    )
    versions.value = data.versions ?? []
  } catch {
    versions.value = []
  }
}

async function loadSelectedDetail(autoPickView = false) {
  if (!selectedSlug.value) return
  const slug = selectedSlug.value
  loadingDetail.value = true
  detailError.value = null
  try {
    let data = await api.getJson<ArtifactDetail>(`/api/artifacts/${encodeURIComponent(slug)}`, {
      params: {
        version: selectedVersion.value ?? undefined,
        file: selectedFile.value ?? undefined,
      },
    })
    if (selectedSlug.value !== slug) return
    if (selectedVersion.value == null) {
      selectedVersion.value = data.version
    }

    // Load canvas.json layout when bundled
    let parsedCanvas: DesignCanvas | null = null
    if (data.available_files.includes('canvas.json')) {
      parsedCanvas = await loadCanvasJson(slug, selectedVersion.value)
      if (selectedSlug.value !== slug) return
    }
    designCanvas.value = parsedCanvas

    if (parsedCanvas && parsedCanvas.pages.length > 0) {
      const validIds = new Set(parsedCanvas.pages.map((p) => p.id))
      if (!activePageId.value || !validIds.has(activePageId.value)) {
        const launchPage = parsedCanvas.launch?.page
        activePageId.value =
          launchPage && validIds.has(launchPage) ? launchPage : parsedCanvas.pages[0].id
      }
    } else {
      activePageId.value = null
    }

    if (autoPickView) {
      if (parsedCanvas && !isMobile.value && parsedCanvas.launch?.view === 'canvas') {
        viewMode.value = 'canvas'
      } else if (viewMode.value === 'canvas' && !parsedCanvas) {
        viewMode.value = 'preview'
      }
    } else if (viewMode.value === 'canvas' && !parsedCanvas) {
      viewMode.value = 'preview'
    }

    if (
      (!selectedFile.value || !data.available_files.includes(selectedFile.value)) &&
      data.available_files.length > 0
    ) {
      const boards = htmlBoards(data.available_files)
      let picked: string | undefined
      if (parsedCanvas) {
        const pageId = activePageId.value
        const inPage = parsedCanvas.order.filter((f) => {
          if (!boards.includes(f)) return false
          const meta = parsedCanvas.boards[f]
          return !pageId || !meta?.page || meta.page === pageId
        })
        picked = inPage[0]
      }
      picked = picked ?? boards[0] ?? data.available_files.find((f) => f !== 'canvas.json') ?? data.available_files[0]
      selectedFile.value = picked
      const pickedLow = picked.toLowerCase()
      if (viewMode.value === 'source' || pickedLow.endsWith('.md') || pickedLow.endsWith('.markdown')) {
        try {
          data = await api.getJson<ArtifactDetail>(`/api/artifacts/${encodeURIComponent(slug)}`, {
            params: {
              version: selectedVersion.value ?? undefined,
              file: picked,
            },
          })
        } catch {
          // keep metadata payload if file fetch fails
        }
      }
    }
    detail.value = data
    const bMeta = selectedFile.value ? parsedCanvas?.boards[selectedFile.value] : undefined
    framePreview.value = !!bMeta && bMeta.w <= 900
  } catch (err) {
    detailError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingDetail.value = false
  }
}

async function onVersionChange() {
  selectedFile.value = null
  await loadSelectedDetail(false)
}

async function selectArtifact(slug: string, pushRoute = true) {
  selectedSlug.value = slug
  selectedVersion.value = null
  selectedFile.value = null
  detail.value = null
  designCanvas.value = null
  activePageId.value = null
  if (isMobile.value) {
    showMeta.value = false
  }
  if (pushRoute && route.params.slug !== slug) {
    router.push({ name: 'artifact-detail', params: { slug } })
  }
  await Promise.all([loadVersions(slug), loadSelectedDetail(true)])
}

function closeMobileDetail() {
  fullscreen.value = false
  selectedSlug.value = null
  detail.value = null
  selectedFile.value = null
  selectedVersion.value = null
  designCanvas.value = null
  activePageId.value = null
  if (route.name !== 'artifacts') {
    router.push({ name: 'artifacts' })
  }
}

async function selectPage(pageId: string) {
  activePageId.value = pageId
  if (viewMode.value !== 'canvas') {
    const firstOnPage = displayedFiles.value.find((f) => f !== 'canvas.json')
    if (firstOnPage && firstOnPage !== selectedFile.value) {
      selectedFile.value = firstOnPage
      await loadSelectedDetail(false)
    }
  }
}

async function selectBoard(fname: string) {
  selectedFile.value = fname
  if (viewMode.value === 'canvas') {
    viewMode.value = 'preview'
  }
  const bMeta = designCanvas.value?.boards[fname]
  framePreview.value = !!bMeta && bMeta.w <= 900
  const low = fname.toLowerCase()
  if (viewMode.value === 'source' || low.endsWith('.md') || low.endsWith('.markdown')) {
    await loadSelectedDetail(false)
  }
}

function openBoardFromCanvas(fname: string) {
  selectedFile.value = fname
  viewMode.value = 'preview'
  const bMeta = designCanvas.value?.boards[fname]
  framePreview.value = !!bMeta && bMeta.w <= 900
}

async function switchViewMode(mode: 'canvas' | 'preview' | 'source') {
  viewMode.value = mode
  if (
    (mode === 'source' || (mode === 'preview' && isActiveMarkdown.value)) &&
    selectedFile.value &&
    detail.value?.file !== selectedFile.value
  ) {
    await loadSelectedDetail(false)
  }
}

function sortArtifactsByPin(list: ArtifactSummary[]): ArtifactSummary[] {
  return [...list].sort((a, b) => {
    const ap = a.pinned ? 1 : 0
    const bp = b.pinned ? 1 : 0
    if (ap !== bp) return bp - ap
    if (ap && bp) {
      const aPin = a.pinned_at ?? ''
      const bPin = b.pinned_at ?? ''
      if (aPin !== bPin) return bPin.localeCompare(aPin)
    }
    return (b.updated_at ?? '').localeCompare(a.updated_at ?? '')
  })
}

async function togglePin(slug: string) {
  const existing = artifacts.value.find((a) => a.slug === slug)
  const currentPinned =
    existing?.pinned ?? (detail.value?.slug === slug ? !!detail.value.pinned : false)
  const nextPinned = !currentPinned
  const prevPinnedAt = existing?.pinned_at ?? (detail.value?.slug === slug ? detail.value.pinned_at ?? null : null)
  const optimisticPinnedAt = nextPinned ? new Date().toISOString() : null

  const applyPinState = (pinned: boolean, pinnedAt: string | null) => {
    artifacts.value = sortArtifactsByPin(
      artifacts.value.map((a) =>
        a.slug === slug ? { ...a, pinned, pinned_at: pinnedAt } : a
      )
    )
    if (detail.value && detail.value.slug === slug) {
      detail.value = { ...detail.value, pinned, pinned_at: pinnedAt }
    }
  }

  applyPinState(nextPinned, optimisticPinnedAt)
  try {
    const { data } = await api.patch<ArtifactSummary>(
      `/api/artifacts/${encodeURIComponent(slug)}/pin`,
      { pinned: nextPinned }
    )
    applyPinState(!!data.pinned, data.pinned_at ?? null)
  } catch {
    applyPinState(currentPinned, prevPinnedAt)
  }
}

useLiveRefresh(
  ['artifact_stored', 'artifact_pinned'],
  async (evt) => {
    const prevLatest = latestVersion.value
    await loadList(true)
    const slug = typeof evt.slug === 'string' ? evt.slug : null
    if (!slug || slug !== selectedSlug.value) return
    if (typeof evt.pinned === 'boolean' && detail.value?.slug === slug) {
      detail.value = { ...detail.value, pinned: evt.pinned }
      return
    }
    const wasOnLatest =
      selectedVersion.value == null || prevLatest == null || selectedVersion.value >= prevLatest
    await loadVersions(slug)
    const nextLatest = latestVersion.value
    if (wasOnLatest && nextLatest != null && nextLatest !== selectedVersion.value) {
      selectedVersion.value = nextLatest
      await loadSelectedDetail(false)
      flashLiveNotice(`Live · v${nextLatest}`)
    }
  },
  { debounceMs: 400 }
)

function setSourceFilter(val: string) {
  sourceFilter.value = val
  loadList()
}

function onSearchInput() {
  window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(() => {
    loadList()
  }, 220)
}

watch(
  () => route.params.slug,
  (slug) => {
    if (typeof slug === 'string' && slug) {
      if (slug !== selectedSlug.value) {
        selectArtifact(slug, false)
      }
    } else if (isMobile.value && selectedSlug.value) {
      // Browser back button on mobile returns cleanly to the list.
      selectedSlug.value = null
      detail.value = null
      fullscreen.value = false
    }
  }
)

onMounted(async () => {
  if (typeof window !== 'undefined') {
    mobileMql = window.matchMedia('(max-width: 900px)')
    isMobile.value = mobileMql.matches
    showMeta.value = !mobileMql.matches
    mobileMql.addEventListener('change', onMobileChange)
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('resize', onWindowResize)
  }
  const paramSlug = typeof route.params.slug === 'string' ? route.params.slug : null
  if (paramSlug) {
    selectedSlug.value = paramSlug
  }
  await loadList()
  if (paramSlug) {
    await selectArtifact(paramSlug, false)
  }
})

onBeforeUnmount(() => {
  window.clearTimeout(searchTimer)
  window.clearTimeout(liveNoticeTimer)
  mobileMql?.removeEventListener('change', onMobileChange)
  window.removeEventListener('keydown', onKeyDown)
  window.removeEventListener('resize', onWindowResize)
})
</script>

<style scoped>
.artifacts-page {
  display: grid;
  grid-template-columns: var(--sidebar-w, 320px) 6px minmax(0, 1fr);
  height: calc(100vh - var(--v-layout-top, 56px));
  height: calc(100dvh - var(--v-layout-top, 56px));
  background: var(--cp-paper-deep);
  color: var(--cp-ink);
  font-family: var(--cp-font-body);
  overflow: hidden;
}

.artifacts-page.is-resizing {
  cursor: col-resize;
  user-select: none;
}

.artifacts-page.is-resizing .artifact-iframe {
  pointer-events: none;
}

.artifacts-sidebar {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--cp-paper);
}

.resize-handle {
  position: relative;
  width: 6px;
  cursor: col-resize;
  touch-action: none;
  background: transparent;
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 4;
}

.resize-handle::before {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  left: 50%;
  width: 1px;
  transform: translateX(-50%);
  background: var(--cp-rule);
  transition: background var(--cp-dur-hover, 180ms) var(--cp-ease), width var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.resize-grip {
  position: relative;
  width: 3px;
  height: 36px;
  border-radius: 999px;
  background: transparent;
  transition: background var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.resize-handle:hover::before,
.resize-handle:focus-visible::before,
.artifacts-page.is-resizing .resize-handle::before {
  width: 2px;
  background: var(--cp-ink-solid);
}

.resize-handle:hover .resize-grip,
.resize-handle:focus-visible .resize-grip,
.artifacts-page.is-resizing .resize-grip {
  background: var(--cp-ink-solid);
}

.sidebar-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  padding: 16px 16px 10px;
}

.sidebar-heading {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sidebar-eyebrow {
  font-family: var(--cp-font-mono);
  font-size: 10px;
  letter-spacing: 0.18em;
  text-transform: uppercase;
  color: var(--cp-ink-mute);
}

.sidebar-title {
  margin: 0;
  font-family: var(--cp-font-body);
  font-size: 20px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--cp-ink-solid);
}

.sidebar-count {
  font-family: var(--cp-font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  padding: 2px 9px;
  border-radius: var(--pp-pill, 999px);
  border: 1px solid var(--cp-rule);
  background: var(--cp-paper-raised);
  color: var(--cp-ink);
}

.sidebar-controls {
  padding: 8px 16px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-bottom: 1px solid var(--cp-rule);
}

.folio-input {
  background: var(--cp-paper-raised);
  border: 1px solid var(--cp-rule);
  border-radius: var(--pp-pill, 8px);
  color: var(--cp-ink);
  padding: 7px 12px;
  font-size: 13px;
  font-family: var(--cp-font-body);
  line-height: 1.3;
  transition: border-color var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.folio-input::placeholder {
  color: var(--cp-ink-mute);
}

.folio-input:focus {
  border-color: var(--cp-ink-solid);
}

.source-pills,
.mode-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.source-pills {
  gap: 5px;
}

.source-pills .pill {
  padding: 4px 8px;
  font-size: 11px;
}

.pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  border: 1px solid var(--cp-rule);
  background: transparent;
  color: var(--cp-ink-mute);
  border-radius: var(--pp-pill, 6px);
  padding: 5px 11px;
  font-size: 12px;
  font-family: var(--cp-font-mono);
  letter-spacing: 0.04em;
  line-height: 1.2;
  cursor: pointer;
  text-decoration: none;
  white-space: nowrap;
  flex-shrink: 0;
  transition:
    background var(--cp-dur-hover, 180ms) var(--cp-ease),
    border-color var(--cp-dur-hover, 180ms) var(--cp-ease),
    color var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.pill:hover {
  border-color: var(--cp-ink-faint);
  color: var(--cp-ink-solid);
  background: var(--cp-gold-trace);
}

.pill.active {
  background: var(--cp-ink-solid);
  border-color: var(--cp-ink-solid);
  color: rgb(var(--cp-paper-rgb));
}

.back-btn {
  color: var(--cp-ink-solid);
  border-color: var(--cp-ink-faint);
  font-weight: 500;
}

.artifact-list {
  list-style: none;
  margin: 0;
  padding: 10px;
  overflow-y: auto;
  flex: 1 1 0;
  min-height: 0;
  -webkit-overflow-scrolling: touch;
}

.artifact-item {
  padding: 11px 12px;
  border-radius: 10px;
  border: 1px solid transparent;
  cursor: pointer;
  margin-bottom: 6px;
  transition:
    background var(--cp-dur-hover, 180ms) var(--cp-ease),
    border-color var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.artifact-item:hover {
  background: var(--cp-gold-trace);
  border-color: var(--cp-rule);
}

.artifact-item.active {
  background: var(--cp-paper-raised);
  border-color: var(--cp-ink-faint);
}

.item-top {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  align-items: baseline;
}

.item-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--cp-ink-solid);
  line-height: 1.3;
}

.item-right {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.star-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--cp-ink-mute);
  opacity: 0.32;
  cursor: pointer;
  transition:
    opacity var(--cp-dur-hover, 180ms) var(--cp-ease),
    color var(--cp-dur-hover, 180ms) var(--cp-ease),
    transform var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.artifact-item:hover .star-btn,
.artifact-item.active .star-btn,
.star-btn:focus-visible {
  opacity: 0.85;
}

.star-btn:hover {
  opacity: 1;
  color: var(--cp-gold);
}

.star-btn.pinned {
  opacity: 1;
  color: var(--cp-gold);
}

.star-btn:active {
  transform: scale(0.9);
}

.pin-pill {
  padding: 5px 9px;
}

.pin-pill.pinned {
  color: var(--cp-gold);
  border-color: var(--cp-ink-faint);
}

.item-ver {
  font-family: var(--cp-font-mono);
  font-size: 11px;
  color: var(--cp-gold);
}

.item-arrow {
  font-size: 12px;
  color: var(--cp-ink-faint);
}

.artifact-item:hover .item-arrow,
.artifact-item.active .item-arrow {
  color: var(--cp-ink-solid);
}

.item-slug {
  font-family: var(--cp-font-mono);
  font-size: 11px;
  color: var(--cp-ink-mute);
  margin: 2px 0 7px;
  word-break: break-word;
}

.item-meta,
.detail-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.badge {
  font-family: var(--cp-font-mono);
  font-size: 10.5px;
  letter-spacing: 0.04em;
  padding: 2px 8px;
  border-radius: var(--pp-pill, 4px);
  border: 1px solid var(--cp-rule);
  background: var(--cp-gold-trace);
  color: var(--cp-ink);
}

.badge.muted {
  background: transparent;
  color: var(--cp-ink-mute);
}

.badge.issue {
  background: rgba(var(--cp-gold-rgb), 0.14);
  border-color: var(--cp-gold-faint);
  color: var(--cp-gold-bright);
  font-weight: 600;
}

.badge.tag {
  background: var(--cp-paper-raised);
  color: var(--cp-ink-mute);
}

.artifacts-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--cp-paper-deep);
}

.artifacts-page.is-fullscreen .artifacts-main {
  position: fixed;
  inset: 0;
  z-index: 3100;
  width: 100vw;
  height: 100vh;
  height: 100dvh;
  background: var(--cp-paper-deep);
}

.detail-header {
  padding: 12px 16px;
  border-bottom: 1px solid var(--cp-rule);
  background: var(--cp-paper);
  display: flex;
  flex-direction: column;
  gap: 10px;
  flex-shrink: 0;
}

.detail-header.compact {
  padding: 8px 14px;
}

.detail-top-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.detail-title-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1 1 220px;
}

.detail-heading {
  margin: 0;
  font-size: 17px;
  font-weight: 700;
  color: var(--cp-ink-solid);
  line-height: 1.2;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.detail-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.detail-meta-drawer {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--cp-rule);
}

.detail-summary {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.45;
  color: var(--cp-ink-mute);
  max-width: 78ch;
}

.ver-chip-wrap {
  position: relative;
  display: inline-flex;
  align-items: center;
  align-self: center;
  flex: 0 0 auto;
  cursor: pointer;
}
.ver-chip {
  pointer-events: none;
}
.ver-chip::after {
  content: "▾";
  font-size: 10px;
  opacity: 0.65;
  margin-left: 1px;
}
.ver-chip-select {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  min-height: 0;
  opacity: 0;
  cursor: pointer;
  margin: 0;
  padding: 0;
  border: 0;
  appearance: none;
}
.ver-chip-wrap:hover .ver-chip {
  border-color: var(--cp-ink-faint);
  color: var(--cp-ink-solid);
  background: var(--cp-gold-trace);
}
.ver-chip-wrap:focus-within .ver-chip {
  border-color: var(--cp-ink-solid);
  color: var(--cp-ink-solid);
}

.interactive-pill {
  gap: 6px;
}
.interactive-pill.on {
  color: var(--cp-ink);
  border-color: var(--cp-ink-faint);
}
.interactive-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  border: 1px solid currentColor;
  flex-shrink: 0;
  transition: background var(--cp-dur-hover, 180ms) var(--cp-ease);
}
.interactive-pill.on .interactive-dot {
  background: var(--cp-gold);
  border-color: var(--cp-gold);
}

.board-tabs {
  display: flex;
  flex-wrap: nowrap;
  gap: 6px;
  padding: 8px 16px;
  border-bottom: 1px solid var(--cp-rule);
  background: var(--cp-paper-deep);
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: none;
  -webkit-overflow-scrolling: touch;
  flex-shrink: 0;
}
.board-tabs::-webkit-scrollbar { display: none; }

.live-notice {
  display: inline-flex;
  align-items: center;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--cp-gold-faint);
  border: 1px solid var(--cp-gold);
  color: var(--cp-ink);
  font-family: var(--cp-font-mono);
  font-size: 11px;
  white-space: nowrap;
}

.page-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 7px 16px 6px;
  border-bottom: 1px solid var(--cp-rule);
  background: var(--cp-paper);
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: none;
  -webkit-overflow-scrolling: touch;
  flex-shrink: 0;
}
.page-tabs::-webkit-scrollbar { display: none; }

.page-tab {
  border: 1px solid transparent;
  background: transparent;
  color: var(--cp-ink-mute);
  border-radius: var(--pp-pill, 6px);
  padding: 4px 10px;
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition:
    background var(--cp-dur-hover, 180ms) var(--cp-ease),
    border-color var(--cp-dur-hover, 180ms) var(--cp-ease),
    color var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.page-tab:hover {
  color: var(--cp-ink-solid);
  background: var(--cp-paper-raised);
}

.page-tab.active {
  background: var(--cp-gold-faint);
  border-color: var(--cp-gold);
  color: var(--cp-ink-solid);
}

.board-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: 1px solid var(--cp-rule);
  background: var(--cp-paper);
  color: var(--cp-ink-mute);
  border-radius: var(--pp-pill, 6px);
  padding: 5px 11px;
  font-size: 12px;
  font-family: var(--cp-font-body);
  white-space: nowrap;
  flex-shrink: 0;
  cursor: pointer;
  transition:
    background var(--cp-dur-hover, 180ms) var(--cp-ease),
    border-color var(--cp-dur-hover, 180ms) var(--cp-ease),
    color var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.board-tab-label {
  max-width: 280px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.board-tab-dims {
  font-family: var(--cp-font-mono);
  font-size: 10.5px;
  opacity: 0.7;
}

.board-tab:hover {
  border-color: var(--cp-ink-faint);
  color: var(--cp-ink-solid);
}

.board-tab.active {
  background: var(--cp-ink-solid);
  border-color: var(--cp-ink-solid);
  color: rgb(var(--cp-paper-rgb));
}

.preview-wrap {
  flex: 1 1 0;
  min-height: 0;
  position: relative;
  background: #ffffff;
  overflow: hidden;
  transition: background var(--cp-dur-hover, 180ms) var(--cp-ease);
}

.preview-wrap.is-framed {
  background: var(--cp-paper-deep);
  overflow: auto;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 20px;
}

.preview-frame-shell {
  position: relative;
  flex-shrink: 0;
  background: #ffffff;
  border: 1px solid var(--cp-rule-strong);
  border-radius: 10px;
  overflow: hidden;
  box-shadow: 0 12px 32px rgba(var(--cp-ink-rgb), 0.14);
}

.preview-wrap.dark-preview {
  background: #141413;
}

.preview-wrap.dark-preview .preview-frame-shell {
  background: #141413;
}

.preview-wrap.dark-preview .artifact-iframe {
  filter: invert(0.92) hue-rotate(180deg) contrast(0.96);
}

.preview-loading {
  position: absolute;
  top: 12px;
  right: 14px;
  z-index: 2;
  padding: 4px 10px;
  border-radius: 999px;
  background: var(--cp-paper);
  border: 1px solid var(--cp-rule);
  color: var(--cp-ink-mute);
  font-family: var(--cp-font-mono);
  font-size: 11px;
}

.preview-wrap.is-markdown {
  background: var(--cp-paper);
}

.markdown-preview {
  position: absolute;
  inset: 0;
  overflow: auto;
  padding: 28px 32px 48px;
  background: var(--cp-paper);
  color: var(--cp-ink);
  -webkit-overflow-scrolling: touch;
}

.markdown-preview-inner {
  max-width: 900px;
  margin: 0 auto;
  max-height: none;
  overflow: visible;
  background: transparent;
  border: 0;
  padding: 0;
}

.markdown-preview-inner :deep(table) {
  display: block;
  max-width: 100%;
  overflow-x: auto;
  border-collapse: collapse;
  margin: 1em 0;
  font-size: 14px;
}

.markdown-preview-inner :deep(th),
.markdown-preview-inner :deep(td) {
  border: 1px solid var(--cp-rule);
  padding: 7px 11px;
  text-align: left;
  vertical-align: top;
}

.markdown-preview-inner :deep(th) {
  background: var(--cp-paper-raised);
  color: var(--cp-gold);
  font-weight: 600;
}

.markdown-preview-inner :deep(pre) {
  overflow-x: auto;
  padding: 12px 14px;
  border-radius: 6px;
  background: var(--cp-paper-raised);
  border: 1px solid var(--cp-rule);
  font-family: var(--cp-font-mono);
  font-size: 13px;
  line-height: 1.5;
}

.markdown-preview-inner :deep(code) {
  font-family: var(--cp-font-mono);
  font-size: 0.9em;
}

.markdown-preview-inner :deep(blockquote) {
  margin: 1em 0;
  padding: 6px 14px;
  border-left: 3px solid var(--cp-gold);
  background: rgba(var(--cp-gold-rgb, 200, 169, 110), 0.06);
  color: var(--cp-ink-mute);
}

.artifact-iframe {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  border: 0;
  display: block;
  /* Prevent Chromium's synthetic text/plain wrapper (color-scheme: light dark)
     from rendering white text on the white .preview-wrap canvas in dark OS/theme. */
  color-scheme: light;
}

.source-view {
  flex: 1 1 0;
  min-height: 0;
  margin: 0;
  padding: 16px 18px;
  overflow: auto;
  background: var(--cp-paper-raised);
  color: var(--cp-ink);
  font-family: var(--cp-font-mono);
  font-size: 12px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
  -webkit-overflow-scrolling: touch;
}

.empty-stage,
.sidebar-empty,
.sidebar-error {
  padding: 24px 18px;
  font-size: 14px;
  color: var(--cp-ink-mute);
}

.sidebar-error,
.error-text {
  color: #b42318;
}
:global(html:not([data-theme="paper"])) .sidebar-error,
:global(html:not([data-theme="paper"])) .error-text {
  color: #f38b8b;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

/* Mobile (<= 900px): true master-detail split so tapping an artifact opens it full-screen cleanly */
@media (max-width: 900px) {
  .artifacts-page {
    grid-template-columns: 1fr;
  }

  .artifacts-sidebar {
    border-right: 0;
  }

  .artifacts-page:not(.mobile-detail-open) .artifacts-main {
    display: none;
  }

  .artifacts-page.mobile-detail-open .artifacts-sidebar {
    display: none;
  }

  .detail-header {
    padding: 10px 12px;
    gap: 8px;
  }

  .detail-heading {
    font-size: 15px;
  }

  .detail-actions {
    width: 100%;
    flex-wrap: nowrap;
    overflow-x: auto;
    scrollbar-width: none;
    -webkit-overflow-scrolling: touch;
    padding-bottom: 2px;
  }
  .detail-actions::-webkit-scrollbar { display: none; }
  .detail-actions .mode-tabs { flex-wrap: nowrap; }

  .board-tabs {
    padding: 6px 12px;
  }

  .pill,
  .board-tab {
    padding: 6px 11px;
    min-height: 32px;
  }
}
</style>
