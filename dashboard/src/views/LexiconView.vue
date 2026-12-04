<template>
  <div class="lexicon" :class="{ 'has-entry': !!entry }" @keydown="onKey" tabindex="-1" ref="rootRef">
    <!-- 3D graph -->
    <div class="lx-stage" ref="stageRef">
      <canvas ref="canvasRef" class="lx-canvas" :class="{ pointing: hoverIndex >= 0 }" />
      <div class="lx-labels" aria-hidden="true">
        <span
          v-for="l in labels"
          :key="l.i"
          class="lx-label"
          :class="{ strong: l.strong }"
          :style="{ transform: `translate(${l.x}px, ${l.y}px) translate(-50%, -100%)`, opacity: l.o }"
        >{{ l.text }}</span>
      </div>

      <!-- Top left: search -->
      <div class="lx-search" :class="{ open: searchOpen }">
        <button class="pp-round" aria-label="Search the lexicon" @click="openSearch">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="11" cy="11" r="7" /><path d="M20 20l-3.5-3.5" /></svg>
        </button>
        <input
          v-if="searchOpen"
          ref="searchRef"
          v-model="query"
          class="lx-search-input"
          placeholder="Search the lexicon"
          aria-label="Search the lexicon"
          @keydown.enter.prevent="pickFirst"
          @keydown.esc.prevent="closeSearch"
          @keydown.down.prevent="moveHit(1)"
          @keydown.up.prevent="moveHit(-1)"
        />
        <ul v-if="searchOpen && hits.length" class="lx-hits" role="listbox">
          <li
            v-for="(h, k) in hits"
            :key="h.id"
            role="option"
            :aria-selected="k === hitCursor"
            :class="{ active: k === hitCursor }"
            @mousedown.prevent="pick(h)"
          >
            <span class="lx-hit-name">{{ h.name }}</span>
            <span class="pp-mono lx-hit-type">{{ h.type }}{{ h.index < 0 ? ' · off map' : '' }}</span>
          </li>
        </ul>
      </div>

      <!-- Top right of the stage: about -->
      <button class="pp-round lx-info" aria-label="About this view" @click="aboutOpen = !aboutOpen">
        <span class="lx-i">i</span>
      </button>
      <div v-if="aboutOpen" class="lx-about" role="dialog" aria-label="About the lexicon">
        <p class="pp-mono lx-about-eyebrow">nobrainr</p>
        <h2 class="lx-about-title">Lexicon</h2>
        <p class="lx-about-text">
          The {{ nodes.length }} most connected entities of the knowledge graph. Size and darkness follow how many
          relations an entity has; nearby spheres share links. Pick one to read what nobrainr knows about it.
        </p>
        <p class="pp-mono lx-about-keys">← → browse · / search · esc close</p>
      </div>

      <!-- Bottom -->
      <RouterLink to="/commonplace" class="lx-brand"><b>no</b>brainr</RouterLink>
      <div class="lx-hint" v-if="!entry && loaded">Drag to rotate <span class="lx-dot" /> Scroll to zoom</div>
      <div class="lx-corner">
        <button class="pp-round" :aria-label="theme === 'paper' ? 'Switch to the dark codex theme' : 'Switch to the paper theme'" @click="toggleTheme">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22a10 10 0 1 1 10-10c0 2.2-1.8 3-3.5 3H16a2 2 0 0 0-1.5 3.3A2.3 2.3 0 0 1 12 22z" /><circle cx="7.5" cy="10.5" r="1" /><circle cx="11" cy="7" r="1" /><circle cx="15.5" cy="8.5" r="1" /></svg>
        </button>
        <button class="pp-round" :aria-label="spinning ? 'Pause rotation' : 'Resume rotation'" @click="spinning = !spinning">
          <svg v-if="spinning" viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1" /><rect x="14" y="5" width="4" height="14" rx="1" /></svg>
          <svg v-else viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M7 5l12 7-12 7z" /></svg>
        </button>
      </div>

      <div v-if="!loaded && !failed" class="lx-loading pp-mono">Loading the lexicon…</div>
      <div v-if="failed" class="lx-loading">
        <p>The graph did not load.</p>
        <button class="pp-pill" @click="load">Try again</button>
      </div>
    </div>

    <!-- Entry panel -->
    <transition name="lx-panel">
      <aside v-if="entry" class="lx-panel" aria-live="polite" :aria-label="`Entry: ${entry.name}`">
        <div class="lx-scroll" ref="scrollRef">
          <header class="lx-head">
            <span class="pp-mono lx-type">{{ entry.type }}</span>
            <span class="lx-count" v-if="entry.index >= 0"><b>{{ entry.index + 1 }}</b> / {{ nodes.length }}</span>
            <span class="lx-count pp-mono" v-else>off map</span>
            <button class="pp-round lx-close" aria-label="Close entry" @click="close">
              <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18" /></svg>
            </button>
          </header>

          <h1 class="lx-title">{{ entry.name }}</h1>
          <p class="lx-lede" v-if="lede">{{ lede }}</p>
          <p class="lx-lede lx-muted" v-else-if="!detailLoading">No description yet.</p>

          <div v-if="detailLoading" class="lx-skeleton" aria-hidden="true"><i /><i /><i /></div>

          <template v-if="detail">
            <section class="lx-section" v-if="restSegments.length">
              <h2 class="pp-mono lx-sec-title">Full description</h2>
              <p class="lx-body">
                <template v-for="(s, k) in restSegments" :key="k">
                  <button v-if="s.link" class="lx-inline" @click="goTo(s.link)">{{ s.text }}</button>
                  <template v-else>{{ s.text }}</template>
                </template>
              </p>
            </section>

            <section class="lx-section" v-if="relationGroups.length">
              <h2 class="pp-mono lx-sec-title">
                Relations
                <span class="lx-total" v-if="detail.totals">{{ detail.totals.connections.toLocaleString() }}</span>
              </h2>
              <dl class="lx-rel">
                <template v-for="g in relationGroups" :key="g.type">
                  <dt class="pp-mono">{{ g.type.replace(/_/g, ' ') }}</dt>
                  <dd>
                    <template v-for="(c, k) in g.items" :key="c.id">
                      <button class="lx-inline" @click="goTo(c)">{{ c.name }}</button><span v-if="k < g.items.length - 1">, </span>
                    </template>
                  </dd>
                </template>
              </dl>
            </section>

            <section class="lx-section" v-if="notes.length">
              <h2 class="pp-mono lx-sec-title">
                In the notes
                <span class="lx-total" v-if="detail.totals">{{ detail.totals.memories.toLocaleString() }}</span>
              </h2>
              <div class="lx-notes">
                <figure v-for="(m, k) in notes" :key="m.id" class="lx-note" :class="{ ink: k % 2 === 1 }">
                  <blockquote>{{ m.text }}</blockquote>
                  <figcaption class="pp-mono">{{ m.meta }}</figcaption>
                </figure>
              </div>
              <RouterLink class="pp-mono lx-more" :to="{ path: '/memories', query: { q: entry.name } }">All notes →</RouterLink>
            </section>
          </template>
          <p v-if="detailError" class="lx-muted">Could not load this entry. <button class="lx-inline" @click="loadDetail(entry)">Try again</button></p>
        </div>

        <footer class="lx-foot" v-if="entry.index >= 0">
          <button class="lx-step" @click="step(-1)" aria-label="Previous entry">
            <span class="pp-round" aria-hidden="true"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M15 6l-6 6 6 6" /></svg></span>
            <span class="lx-step-text"><span class="pp-mono">Prev</span><span>{{ nodes[wrap(entry.index - 1)]?.name }}</span></span>
          </button>
          <button class="lx-step next" @click="step(1)" aria-label="Next entry">
            <span class="lx-step-text"><span class="pp-mono">Next</span><span>{{ nodes[wrap(entry.index + 1)]?.name }}</span></span>
            <span class="pp-round" aria-hidden="true"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M9 6l6 6-6 6" /></svg></span>
          </button>
        </footer>
      </aside>
    </transition>
  </div>
</template>

<script setup lang="ts">
import { ref, shallowRef, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import api from '@/api/client'
import { layout3d } from '@/composables/useForce3d'
import { useTheme } from '@/composables/useTheme'

/* ── data ─────────────────────────────────────────────────────── */
interface LexNode { id: string; name: string; degree: number; community: number }
interface Entry { id: string; name: string; type: string; index: number }
interface Connection { id: string; relationship_type: string; connected_name: string; connected_type: string; connected_id: string }
interface Note { id: string; summary?: string; content?: string; category?: string; created_at?: string }
interface Detail {
  entity: { id: string; name: string; entity_type: string; description?: string }
  connections: Connection[]
  memories: Note[]
  totals?: { connections: number; memories: number }
}

const MAX_NODES = 220
const LABELS_ALWAYS = 30

const route = useRoute()
const router = useRouter()
const { theme, toggle: toggleTheme } = useTheme()

const rootRef = ref<HTMLElement>()
const stageRef = ref<HTMLElement>()
const canvasRef = ref<HTMLCanvasElement>()
const scrollRef = ref<HTMLElement>()
const searchRef = ref<HTMLInputElement>()

const nodes = shallowRef<LexNode[]>([])
const links = shallowRef<Uint32Array>(new Uint32Array(0))
const neighbours = shallowRef<Map<number, Set<number>>>(new Map())
const loaded = ref(false)
const failed = ref(false)

const entry = ref<Entry | null>(null)
const detail = ref<Detail | null>(null)
const detailLoading = ref(false)
const detailError = ref(false)

const hoverIndex = ref(-1)
const spinning = ref(!matchMedia('(prefers-reduced-motion: reduce)').matches)
const aboutOpen = ref(false)

/* ── search ──────────────────────────────────────────────────── */
const searchOpen = ref(false)
const query = ref('')
const hitCursor = ref(0)
const remoteHits = ref<Array<{ id: string; name: string; type: string; index: number }>>([])
let searchTimer: number | undefined

const hits = computed(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return []
  const local = nodes.value
    .map((n, index) => ({ id: n.id, name: n.name, type: 'on map', index }))
    .filter(n => n.name.toLowerCase().includes(q))
    .sort((a, b) => (a.name.toLowerCase().startsWith(q) ? 0 : 1) - (b.name.toLowerCase().startsWith(q) ? 0 : 1))
    .slice(0, 8)
  const seen = new Set(local.map(h => h.id))
  return [...local, ...remoteHits.value.filter(h => !seen.has(h.id))].slice(0, 10)
})

watch(query, q => {
  hitCursor.value = 0
  window.clearTimeout(searchTimer)
  remoteHits.value = []
  if (q.trim().length < 3) return
  searchTimer = window.setTimeout(async () => {
    try {
      const { data } = await api.get('/api/graph/search', { params: { q: q.trim() } })
      const idx = new Map(nodes.value.map((n, i) => [n.id, i]))
      remoteHits.value = (data.results || []).slice(0, 6).map((r: { id: string; name: string; type: string }) => ({
        id: r.id, name: r.name, type: r.type, index: idx.get(r.id) ?? -1,
      }))
    } catch { /* local hits still show */ }
  }, 220)
})

async function openSearch() {
  searchOpen.value = !searchOpen.value
  if (searchOpen.value) { await nextTick(); searchRef.value?.focus() }
}
function closeSearch() { searchOpen.value = false; query.value = '' }
function moveHit(d: number) {
  if (!hits.value.length) return
  hitCursor.value = (hitCursor.value + d + hits.value.length) % hits.value.length
}
function pick(h: { id: string; name: string; type: string; index: number }) {
  closeSearch()
  if (h.index >= 0) select(h.index)
  else openEntry({ id: h.id, name: h.name, type: h.type, index: -1 })
}
function pickFirst() { if (hits.value.length) pick(hits.value[hitCursor.value]) }

/* ── entry panel ─────────────────────────────────────────────── */
const lede = computed(() => {
  const d = detail.value?.entity.description?.trim()
  if (!d) return ''
  const m = d.match(/^(.{40,240}?[.!?])(\s|$)/)
  return m ? m[1] : d.length > 240 ? d.slice(0, 237).trimEnd() + '…' : d
})

/** Rest of the description, with names of related entities turned into links. */
const restSegments = computed(() => {
  const d = detail.value?.entity.description?.trim() || ''
  const rest = d.slice(lede.value.replace(/…$/, '').length).trim()
  if (!rest) return [] as Array<{ text: string; link?: { id: string; name: string; type: string } }>
  const byName = new Map<string, { id: string; name: string; type: string }>()
  for (const c of detail.value?.connections || []) {
    const n = c.connected_name?.trim()
    if (n && n.length >= 3 && !byName.has(n.toLowerCase())) byName.set(n.toLowerCase(), { id: c.connected_id, name: n, type: c.connected_type })
  }
  if (!byName.size) return [{ text: rest }]
  const names = [...byName.keys()].sort((a, b) => b.length - a.length).slice(0, 80)
  const re = new RegExp(`\\b(${names.map(n => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})\\b`, 'gi')
  const out: Array<{ text: string; link?: { id: string; name: string; type: string } }> = []
  let last = 0
  for (const m of rest.matchAll(re)) {
    if (m.index! > last) out.push({ text: rest.slice(last, m.index) })
    out.push({ text: m[0], link: byName.get(m[0].toLowerCase()) })
    last = m.index! + m[0].length
  }
  if (last < rest.length) out.push({ text: rest.slice(last) })
  return out
})

const relationGroups = computed(() => {
  const groups = new Map<string, Array<{ id: string; name: string; type: string }>>()
  const seen = new Set<string>()
  for (const c of detail.value?.connections || []) {
    if (!c.connected_id || seen.has(c.connected_id) || c.connected_id === entry.value?.id) continue
    seen.add(c.connected_id)
    const t = c.relationship_type || 'related'
    if (!groups.has(t)) groups.set(t, [])
    const g = groups.get(t)!
    if (g.length < 8) g.push({ id: c.connected_id, name: c.connected_name, type: c.connected_type })
  }
  return [...groups.entries()].slice(0, 6).map(([type, items]) => ({ type, items }))
})

const notes = computed(() => (detail.value?.memories || []).slice(0, 3).map(m => {
  const raw = (m.summary || m.content || '').replace(/\s+/g, ' ').trim()
  const text = raw.length > 220 ? raw.slice(0, 217).trimEnd() + '…' : raw
  const date = m.created_at ? new Date(m.created_at).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }) : ''
  return { id: m.id, text, meta: [m.category, date].filter(Boolean).join(' · ') }
}))

let detailSeq = 0
async function loadDetail(e: Entry) {
  const seq = ++detailSeq
  detailLoading.value = true
  detailError.value = false
  detail.value = null
  try {
    const { data } = await api.get<Detail>(`/api/node/${e.id}`, { params: { limit: 40 } })
    if (seq !== detailSeq) return
    detail.value = data
    if (entry.value && entry.value.id === e.id) entry.value.type = data.entity.entity_type || e.type
  } catch {
    if (seq === detailSeq) detailError.value = true
  } finally {
    if (seq === detailSeq) detailLoading.value = false
  }
}

function openEntry(e: Entry) {
  entry.value = e
  loadDetail(e)
  scrollRef.value?.scrollTo({ top: 0 })
  if (route.query.e !== e.id) router.replace({ query: { ...route.query, e: e.id } })
  focusIndex(e.index)
}

function select(i: number) {
  const n = nodes.value[i]
  if (!n) return
  openEntry({ id: n.id, name: n.name, type: 'entity', index: i })
}

function goTo(link: { id: string; name: string; type: string }) {
  const i = nodes.value.findIndex(n => n.id === link.id)
  if (i >= 0) select(i)
  else openEntry({ id: link.id, name: link.name, type: link.type || 'entity', index: -1 })
}

function close() {
  entry.value = null
  detail.value = null
  focusIndex(-1)
  const q = { ...route.query }
  delete q.e
  router.replace({ query: q })
}

const wrap = (i: number) => (i + nodes.value.length) % Math.max(1, nodes.value.length)
function step(d: number) { if (entry.value && entry.value.index >= 0) select(wrap(entry.value.index + d)) }

function onKey(ev: KeyboardEvent) {
  const t = ev.target as HTMLElement
  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA')) return
  if (ev.key === 'ArrowRight') { ev.preventDefault(); entry.value ? step(1) : select(0) }
  else if (ev.key === 'ArrowLeft') { ev.preventDefault(); entry.value ? step(-1) : select(nodes.value.length - 1) }
  else if (ev.key === 'Escape') { if (aboutOpen.value) aboutOpen.value = false; else if (entry.value) close() }
  else if (ev.key === '/') { ev.preventDefault(); if (!searchOpen.value) openSearch() }
}

/* ── three.js scene ──────────────────────────────────────────── */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Three = any
let T: Three = null
let renderer: Three, scene: Three, camera: Three, controls: Three
let spheres: Three, ring: Three, edgeLines: Three, sparks: Three
let raf = 0
let resizeObs: ResizeObserver | null = null
let pos = new Float32Array(0)
let radii = new Float32Array(0)
let tone = new Float32Array(0)   // 0 = ink, 1 = paper
let focus = -1
const camGoal = { target: null as Three, dist: 0 }
let sparkEdges: Array<[number, number]> = []
let lastInteract = 0

interface Label { i: number; x: number; y: number; o: number; text: string; strong: boolean }
const labels = shallowRef<Label[]>([])

function cssRgb(name: string): [number, number, number] {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  const p = v.split(',').map(s => parseFloat(s) / 255)
  return p.length === 3 && p.every(x => !Number.isNaN(x)) ? [p[0], p[1], p[2]] : [0.1, 0.1, 0.1]
}

function paint() {
  if (!spheres) return
  const ink = cssRgb('--cp-gold-rgb')
  const paper = cssRgb('--cp-paper-deep-rgb')
  scene.fog.color.setRGB(paper[0], paper[1], paper[2])
  const nb = focus >= 0 ? neighbours.value.get(focus) : null
  const c = new T.Color()
  for (let i = 0; i < nodes.value.length; i++) {
    let t = tone[i]
    if (focus >= 0 && i !== focus && !nb?.has(i)) t = 0.72
    if (i === focus) t = 0
    c.setRGB(ink[0] + (paper[0] - ink[0]) * t, ink[1] + (paper[1] - ink[1]) * t, ink[2] + (paper[2] - ink[2]) * t)
    spheres.setColorAt(i, c)
  }
  spheres.instanceColor.needsUpdate = true
  ring.material.color.setRGB(ink[0], ink[1], ink[2])
  edgeLines.material.color.setRGB(ink[0], ink[1], ink[2])
  sparks.material.color.setRGB(ink[0], ink[1], ink[2])
}

function focusIndex(i: number) {
  focus = i
  if (!spheres) return
  // edges + sparks of the focused node
  const nb = i >= 0 ? [...(neighbours.value.get(i) || [])] : []
  sparkEdges = nb.slice(0, 60).map(j => [i, j])
  const lp = new Float32Array(sparkEdges.length * 6)
  sparkEdges.forEach(([a, b], k) => {
    lp.set([pos[a * 3], pos[a * 3 + 1], pos[a * 3 + 2], pos[b * 3], pos[b * 3 + 1], pos[b * 3 + 2]], k * 6)
  })
  edgeLines.geometry.setAttribute('position', new T.BufferAttribute(lp, 3))
  edgeLines.geometry.computeBoundingSphere()
  // unrelated spheres shrink to specks while a node is in focus; at full size
  // their near-paper tone would occlude the darker neighbours behind them
  const nbSet = i >= 0 ? neighbours.value.get(i) : null
  const m = new T.Matrix4()
  for (let j = 0; j < nodes.value.length; j++) {
    const r = i >= 0 && j !== i && !nbSet?.has(j) ? radii[j] * 0.28 : radii[j]
    m.makeScale(r, r, r).setPosition(pos[j * 3], pos[j * 3 + 1], pos[j * 3 + 2])
    spheres.setMatrixAt(j, m)
  }
  spheres.instanceMatrix.needsUpdate = true
  spheres.computeBoundingSphere()
  sparks.geometry.setAttribute('position', new T.BufferAttribute(new Float32Array(sparkEdges.length * 3 * 3), 3))
  ring.visible = i >= 0
  if (i >= 0) {
    ring.position.set(pos[i * 3], pos[i * 3 + 1], pos[i * 3 + 2])
    ring.scale.setScalar(radii[i] * 1.35)
    camGoal.target = new T.Vector3(pos[i * 3], pos[i * 3 + 1], pos[i * 3 + 2])
    camGoal.dist = 340
  } else {
    camGoal.target = new T.Vector3(0, 0, 0)
    camGoal.dist = 760
  }
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) jumpCamera()
  paint()
}

function jumpCamera() {
  if (!camGoal.target) return
  const dir = camera.position.clone().sub(controls.target).normalize()
  controls.target.copy(camGoal.target)
  camera.position.copy(camGoal.target).addScaledVector(dir, camGoal.dist)
  camGoal.target = null
}

async function initScene() {
  T = await import('three')
  const { OrbitControls } = await import('three/examples/jsm/controls/OrbitControls.js')
  const canvas = canvasRef.value!
  renderer = new T.WebGLRenderer({ canvas, antialias: true, alpha: true })
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio))
  renderer.setClearColor(0x000000, 0)
  scene = new T.Scene()
  scene.fog = new T.Fog(0xeaeae8, 420, 1500)
  camera = new T.PerspectiveCamera(42, 1, 1, 4000)
  camera.position.set(0, 40, 760)
  controls = new OrbitControls(camera, canvas)
  controls.enableDamping = true
  controls.dampingFactor = 0.08
  controls.rotateSpeed = 0.55
  controls.minDistance = 90
  controls.maxDistance = 1300
  controls.enablePan = false
  controls.addEventListener('start', () => { lastInteract = performance.now(); camGoal.target = null })

  const n = nodes.value.length
  const geo = new T.SphereGeometry(1, 24, 16)
  spheres = new T.InstancedMesh(geo, new T.MeshBasicMaterial({ fog: true }), n)
  const m = new T.Matrix4()
  for (let i = 0; i < n; i++) {
    m.makeScale(radii[i], radii[i], radii[i]).setPosition(pos[i * 3], pos[i * 3 + 1], pos[i * 3 + 2])
    spheres.setMatrixAt(i, m)
    spheres.setColorAt(i, new T.Color(0, 0, 0))
  }
  scene.add(spheres)

  ring = new T.Mesh(new T.RingGeometry(1, 1.04, 64), new T.MeshBasicMaterial({ transparent: true, opacity: 0.7, side: T.DoubleSide, fog: false }))
  ring.visible = false
  scene.add(ring)
  edgeLines = new T.LineSegments(new T.BufferGeometry(), new T.LineBasicMaterial({ transparent: true, opacity: 0.28, fog: true }))
  scene.add(edgeLines)
  sparks = new T.Points(new T.BufferGeometry(), new T.PointsMaterial({ size: 2.6, sizeAttenuation: false, fog: true }))
  scene.add(sparks)

  paint()
  resize()
  resizeObs = new ResizeObserver(resize)
  resizeObs.observe(stageRef.value!)
  canvas.addEventListener('pointerdown', onDown)
  canvas.addEventListener('pointerup', onUp)
  canvas.addEventListener('pointermove', onMove)
  canvas.addEventListener('pointerleave', () => { hoverIndex.value = -1 })
  tick()
}

function resize() {
  const el = stageRef.value
  if (!el || !renderer) return
  const w = el.clientWidth, h = el.clientHeight
  renderer.setSize(w, h, false)
  camera.aspect = w / Math.max(1, h)
  camera.updateProjectionMatrix()
}

const ray = { caster: null as Three, ndc: null as Three }
function pickAt(ev: PointerEvent): number {
  if (!spheres) return -1
  if (!ray.caster) { ray.caster = new T.Raycaster(); ray.ndc = new T.Vector2() }
  const r = canvasRef.value!.getBoundingClientRect()
  ray.ndc.set(((ev.clientX - r.left) / r.width) * 2 - 1, -((ev.clientY - r.top) / r.height) * 2 + 1)
  ray.caster.setFromCamera(ray.ndc, camera)
  const hit = ray.caster.intersectObject(spheres, false)[0]
  return hit ? hit.instanceId : -1
}
let downAt: { x: number; y: number } | null = null
function onDown(ev: PointerEvent) { downAt = { x: ev.clientX, y: ev.clientY } }
function onUp(ev: PointerEvent) {
  if (!downAt) return
  const moved = Math.hypot(ev.clientX - downAt.x, ev.clientY - downAt.y)
  downAt = null
  if (moved > 5) return
  const i = pickAt(ev)
  if (i >= 0) select(i)
  else if (entry.value) close()
}
let moveFrame = 0
function onMove(ev: PointerEvent) {
  if (moveFrame) return
  moveFrame = requestAnimationFrame(() => { moveFrame = 0; hoverIndex.value = downAt ? -1 : pickAt(ev) })
}

const tmp = { v: null as Three }
function tick() {
  raf = requestAnimationFrame(tick)
  const now = performance.now()
  // camera glide toward the goal
  if (camGoal.target) {
    controls.target.lerp(camGoal.target, 0.08)
    const dir = camera.position.clone().sub(controls.target)
    const d = dir.length()
    dir.setLength(d + (camGoal.dist - d) * 0.08)
    camera.position.copy(controls.target).add(dir)
    if (controls.target.distanceTo(camGoal.target) < 0.5 && Math.abs(d - camGoal.dist) < 1) camGoal.target = null
  }
  controls.autoRotate = spinning.value && now - lastInteract > 2500
  controls.autoRotateSpeed = entry.value ? 0.25 : 0.45
  controls.update()
  if (ring.visible) ring.quaternion.copy(camera.quaternion)
  // sparks travel along the focused node's edges
  if (sparkEdges.length) {
    const a = sparks.geometry.getAttribute('position')
    for (let k = 0; k < sparkEdges.length; k++) {
      const [p, q] = sparkEdges[k]
      for (let s = 0; s < 3; s++) {
        const f = ((now / 2600 + k * 0.137 + s / 3) % 1)
        a.setXYZ(k * 3 + s,
          pos[p * 3] + (pos[q * 3] - pos[p * 3]) * f,
          pos[p * 3 + 1] + (pos[q * 3 + 1] - pos[p * 3 + 1]) * f,
          pos[p * 3 + 2] + (pos[q * 3 + 2] - pos[p * 3 + 2]) * f)
      }
    }
    a.needsUpdate = true
  }
  renderer.render(scene, camera)
  updateLabels()
}

function updateLabels() {
  if (!tmp.v) tmp.v = new T.Vector3()
  const el = stageRef.value
  if (!el) return
  const w = el.clientWidth, h = el.clientHeight
  const nb = focus >= 0 ? neighbours.value.get(focus) : null
  const out: Label[] = []
  const boxes: Array<[number, number, number, number]> = []
  const camDist = camera.position.distanceTo(controls.target)
  // priority order: focus, hover, then reading order (most connected first)
  const order: number[] = []
  if (focus >= 0) order.push(focus)
  if (hoverIndex.value >= 0 && hoverIndex.value !== focus) order.push(hoverIndex.value)
  for (let i = 0; i < nodes.value.length; i++) {
    if (i === focus || i === hoverIndex.value) continue
    if (nb ? nb.has(i) : i < LABELS_ALWAYS) order.push(i)
  }
  for (const i of order) {
    tmp.v.set(pos[i * 3], pos[i * 3 + 1] + radii[i] * 1.25, pos[i * 3 + 2]).project(camera)
    if (tmp.v.z > 1 || tmp.v.x < -1.1 || tmp.v.x > 1.1 || tmp.v.y < -1.1 || tmp.v.y > 1.1) continue
    const depth = camera.position.distanceTo(tmp.v.clone().set(pos[i * 3], pos[i * 3 + 1], pos[i * 3 + 2]))
    const near = Math.max(0, Math.min(1, 1 - (depth - camDist * 0.6) / (camDist * 1.2)))
    const strong = i === focus || i === hoverIndex.value
    const x = Math.round((tmp.v.x * 0.5 + 0.5) * w)
    const y = Math.round((-tmp.v.y * 0.5 + 0.5) * h)
    // skip a label that would overlap one already placed (mono ≈ 7.4 px per char at 10 px + tracking)
    const half = (nodes.value[i].name.length * (strong ? 9 : 7.4)) / 2 + 4
    const box: [number, number, number, number] = [x - half, y - 16, x + half, y]
    if (!strong && boxes.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) continue
    boxes.push(box)
    out.push({
      i,
      x,
      y,
      o: strong ? 1 : 0.18 + near * 0.6,
      text: nodes.value[i].name,
      strong,
    })
  }
  labels.value = out
}

/* ── load ────────────────────────────────────────────────────── */
async function load() {
  failed.value = false
  try {
    const { data } = await api.get(`/api/graph/live?max_nodes=${MAX_NODES}&min_degree=2`)
    const n: number = data.ids.length
    const list: LexNode[] = []
    for (let i = 0; i < n; i++) list.push({ id: data.ids[i], name: data.names[i], degree: data.degrees[i] || 0, community: data.communities[i] })
    // order = reading order for prev/next: most connected first
    const order = list.map((_, i) => i).sort((a, b) => list[b].degree - list[a].degree)
    const remap = new Map(order.map((old, neu) => [old, neu]))
    nodes.value = order.map(i => list[i])
    const raw: number[] = data.links || []
    const l = new Uint32Array(raw.length)
    for (let k = 0; k < raw.length; k++) l[k] = remap.get(raw[k]) ?? 0
    links.value = l
    const nbm = new Map<number, Set<number>>()
    for (let k = 0; k + 1 < l.length; k += 2) {
      if (l[k] === l[k + 1]) continue
      if (!nbm.has(l[k])) nbm.set(l[k], new Set())
      if (!nbm.has(l[k + 1])) nbm.set(l[k + 1], new Set())
      nbm.get(l[k])!.add(l[k + 1]); nbm.get(l[k + 1])!.add(l[k])
    }
    neighbours.value = nbm
    const deg = nodes.value.map(x => Math.log1p(x.degree))
    const maxDeg = Math.max(1, ...deg)
    pos = layout3d(n, l, deg).pos
    radii = new Float32Array(deg.map(d => 3 + 11 * Math.pow(d / maxDeg, 1.6)))
    // rank tone: hubs nearly ink, the tail a soft grey
    tone = new Float32Array(nodes.value.map((_, i) => 0.04 + 0.62 * Math.pow(i / Math.max(1, n - 1), 0.7)))
    loaded.value = true
    await nextTick()
    await initScene()
    const want = typeof route.query.e === 'string' ? route.query.e : ''
    if (want) {
      const i = nodes.value.findIndex(x => x.id === want)
      if (i >= 0) select(i)
      else openEntry({ id: want, name: '…', type: 'entity', index: -1 })
    }
  } catch {
    failed.value = true
  }
}

watch(theme, () => nextTick(paint))
watch(hoverIndex, i => { if (canvasRef.value) canvasRef.value.title = i >= 0 ? nodes.value[i]?.name || '' : '' })
watch(detail, d => { if (d && entry.value && entry.value.name === '…') entry.value.name = d.entity.name })

onMounted(() => {
  rootRef.value?.focus({ preventScroll: true })
  load()
})

onBeforeUnmount(() => {
  cancelAnimationFrame(raf)
  if (moveFrame) cancelAnimationFrame(moveFrame)
  window.clearTimeout(searchTimer)
  resizeObs?.disconnect()
  const c = canvasRef.value
  if (c) {
    c.removeEventListener('pointerdown', onDown)
    c.removeEventListener('pointerup', onUp)
    c.removeEventListener('pointermove', onMove)
  }
  controls?.dispose()
  for (const o of [spheres, ring, edgeLines, sparks]) { o?.geometry?.dispose(); o?.material?.dispose() }
  renderer?.dispose()
})
</script>

<style scoped>
.lexicon {
  position: relative;
  display: flex;
  height: calc(100vh - var(--v-layout-top, 56px));
  height: calc(100dvh - var(--v-layout-top, 56px));
  overflow: hidden;
  outline: none;
  color: var(--cp-ink);
  font-family: var(--cp-font-body);
}
.lx-stage { position: relative; flex: 1 1 auto; min-width: 0; }
.lx-canvas { position: absolute; inset: 0; width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
.lx-canvas:active { cursor: grabbing; }
.lx-canvas.pointing { cursor: pointer; }

.lx-labels { position: absolute; inset: 0; pointer-events: none; overflow: hidden; }
.lx-label {
  position: absolute; left: 0; top: 0;
  font-family: var(--cp-font-mono);
  font-size: 10px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  white-space: nowrap;
  color: var(--cp-ink);
  padding-bottom: 4px;
  will-change: transform;
}
.lx-label.strong { font-size: 12.5px; letter-spacing: 0.08em; }

/* floating controls */
.lx-search { position: absolute; top: 24px; left: 28px; z-index: 3; display: flex; align-items: center; }
.lx-search.open {
  background: rgba(var(--cp-paper-rgb), 0.92);
  border: 1px solid var(--cp-rule);
  border-radius: 999px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.06);
}
.lx-search.open .pp-round { border-color: transparent; background: transparent; }
.lx-search-input {
  width: min(300px, 60vw);
  height: 36px;
  border: 0;
  background: transparent;
  color: var(--cp-ink);
  font-size: 15px;
  padding-right: 18px;
}
.lx-search-input::placeholder { color: var(--cp-ink-faint); }
.lx-hits {
  position: absolute; top: 46px; left: 0; right: 0;
  list-style: none; margin: 0; padding: 6px;
  background: rgba(var(--cp-paper-rgb), 0.97);
  border: 1px solid var(--cp-rule);
  border-radius: 18px;
  box-shadow: 0 14px 40px rgba(0, 0, 0, 0.08);
}
.lx-hits li { display: flex; justify-content: space-between; gap: 12px; padding: 9px 12px; border-radius: 12px; cursor: pointer; }
.lx-hits li.active, .lx-hits li:hover { background: rgba(var(--cp-gold-rgb), 0.06); }
.lx-hit-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lx-hit-type { color: var(--cp-ink-mute); flex: none; font-size: 9.5px; }

.lx-info { position: absolute; top: 24px; right: 28px; z-index: 3; }
.lx-i { font-family: var(--cp-font-mono); font-size: 12px; }
.lx-about {
  position: absolute; top: 74px; right: 28px; z-index: 3;
  width: min(340px, calc(100% - 56px));
  padding: 22px 24px;
  background: rgba(var(--cp-paper-rgb), 0.96);
  border: 1px solid var(--cp-rule);
  border-radius: 18px;
  box-shadow: 0 14px 40px rgba(0, 0, 0, 0.08);
}
.lx-about-eyebrow { color: var(--cp-ink-mute); margin: 0 0 6px; }
.lx-about-title { font-size: 34px; margin: 0 0 10px; }
.lx-about-text { font-size: 14.5px; line-height: 1.5; margin: 0 0 12px; color: var(--cp-ink-mute); }
.lx-about-keys { color: var(--cp-ink-faint); margin: 0; font-size: 9.5px; }

.lx-brand {
  position: absolute; left: 28px; bottom: 24px; z-index: 2;
  font-size: 17px; letter-spacing: -0.02em; color: var(--cp-ink); text-decoration: none;
}
.lx-brand b { font-family: var(--cp-font-mono); font-weight: 400; letter-spacing: 0; }
.lx-hint {
  position: absolute; left: 50%; bottom: 24px; transform: translateX(-50%); z-index: 2;
  display: inline-flex; align-items: center; gap: 10px;
  padding: 7px 16px;
  border: 1px solid var(--cp-rule);
  border-radius: 999px;
  background: rgba(var(--cp-paper-rgb), 0.7);
  backdrop-filter: blur(6px);
  font-size: 12px;
  color: var(--cp-ink-mute);
  white-space: nowrap;
}
.lx-dot { width: 3px; height: 3px; border-radius: 50%; background: currentColor; }
.lx-corner { position: absolute; right: 28px; bottom: 24px; z-index: 2; display: flex; gap: 10px; }
.lx-loading {
  position: absolute; inset: 0; display: grid; place-content: center; justify-items: center; gap: 14px;
  color: var(--cp-ink-mute);
}

/* entry panel */
.lx-panel {
  position: relative;
  flex: 0 0 min(480px, 40vw);
  display: flex; flex-direction: column;
  background: rgb(var(--cp-paper-rgb));
  border-left: 1px solid var(--cp-rule);
  z-index: 4;
}
.lx-scroll { flex: 1 1 auto; overflow-y: auto; padding: 30px clamp(1.8rem, 2.8vw, 2.6rem) 40px; }
.lx-head { display: flex; align-items: center; gap: 14px; padding-bottom: 18px; border-bottom: 1px solid var(--cp-rule); }
.lx-type { color: var(--cp-ink-mute); flex: 1 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lx-count { font-size: 12px; color: var(--cp-ink-faint); white-space: nowrap; }
.lx-count b { font-size: 14px; color: var(--cp-ink); font-weight: 700; }
.lx-close { flex: none; }

.lx-title {
  margin: 30px 0 16px;
  font-size: clamp(2.4rem, 4.4vw, 3.9rem);
  line-height: 0.98;
  letter-spacing: -0.04em;
  font-weight: 700;
  color: var(--cp-ink-solid);
  overflow-wrap: anywhere;
}
.lx-lede { font-size: clamp(1.05rem, 1.2vw, 1.15rem); line-height: 1.45; max-width: 34ch; margin: 0 0 26px; }
.lx-muted { color: var(--cp-ink-mute); }

.lx-section { border-top: 1px solid var(--cp-rule); padding-top: 18px; margin-top: 4px; margin-bottom: 26px; }
.lx-sec-title {
  display: flex; justify-content: space-between;
  color: var(--cp-ink-mute); margin: 0 0 14px;
  font-family: var(--cp-font-mono) !important; font-weight: 400 !important;
  font-size: 10px !important; letter-spacing: 0.2em !important; text-transform: uppercase; line-height: 1.4;
}
.lx-total { color: var(--cp-ink-faint); }
.lx-body { font-size: 15.5px; line-height: 1.62; margin: 0; }
.lx-inline {
  font: inherit; color: inherit; background: none; border: 0; padding: 0; cursor: pointer;
  text-decoration: underline; text-decoration-thickness: 1px; text-underline-offset: 3px;
  text-decoration-color: var(--cp-ink-faint);
  transition: text-decoration-color var(--cp-dur-hover) var(--cp-ease);
}
.lx-inline:hover { text-decoration-color: currentColor; }
.lx-rel { display: grid; grid-template-columns: max-content 1fr; gap: 10px 18px; margin: 0; font-size: 15px; line-height: 1.5; }
.lx-rel dt { color: var(--cp-ink-faint); font-size: 9.5px; padding-top: 4px; }
.lx-rel dd { margin: 0; }

.lx-notes { display: flex; flex-direction: column; gap: 10px; }
.lx-note {
  margin: 0; max-width: 88%;
  padding: 13px 16px;
  border: 1px solid var(--cp-rule);
  border-radius: 14px;
  background: rgba(var(--cp-paper-raised-rgb), 0.6);
}
.lx-note.ink { align-self: flex-end; background: var(--cp-ink-solid); border-color: transparent; color: rgb(var(--cp-paper-rgb)); }
.lx-note blockquote { margin: 0; font-size: 14.5px; line-height: 1.45; }
.lx-note figcaption { margin-top: 8px; font-size: 9px; opacity: 0.6; }
.lx-more { display: inline-block; margin-top: 14px; color: var(--cp-ink-mute); text-decoration: none; }
.lx-more:hover { color: var(--cp-ink); }

.lx-skeleton { display: grid; gap: 10px; margin: 6px 0 26px; }
.lx-skeleton i { display: block; height: 12px; border-radius: 6px; background: rgba(var(--cp-gold-rgb), 0.07); animation: lx-pulse 1.4s ease-in-out infinite; }
.lx-skeleton i:nth-child(2) { width: 86%; }
.lx-skeleton i:nth-child(3) { width: 64%; }
@keyframes lx-pulse { 50% { opacity: 0.45; } }

.lx-foot { display: grid; grid-template-columns: 1fr 1fr; border-top: 1px solid var(--cp-rule); }
.lx-step {
  display: flex; align-items: center; gap: 14px; padding: 18px clamp(1.2rem, 2.2vw, 2.4rem);
  background: none; border: 0; color: var(--cp-ink); cursor: pointer; text-align: left; min-width: 0;
}
.lx-step + .lx-step { border-left: 1px solid var(--cp-rule); }
.lx-step.next { justify-content: flex-end; text-align: right; }
.lx-step-text { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.lx-step-text > span:first-child { font-size: 9px; color: var(--cp-ink-faint); }
.lx-step-text > span:last-child { font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.lx-step:hover .pp-round { border-color: var(--cp-ink-faint); }

.lx-panel-enter-active { transition: transform 420ms var(--cp-ease), opacity 300ms var(--cp-ease); }
.lx-panel-leave-active { transition: transform 220ms var(--cp-ease-accel), opacity 200ms var(--cp-ease-accel); }
.lx-panel-enter-from, .lx-panel-leave-to { transform: translateX(32px); opacity: 0; }

@media (max-width: 760px) {
  .lexicon { flex-direction: column; }
  .lx-panel { position: absolute; inset: auto 0 0 0; height: 62%; flex: none; border-left: 0; border-top: 1px solid var(--cp-rule); border-radius: 18px 18px 0 0; }
  .lx-hint { display: none; }
  .lx-title { margin-top: 20px; }
}
@media (prefers-reduced-motion: reduce) {
  .lx-panel-enter-active, .lx-panel-leave-active { transition: opacity 150ms linear; }
  .lx-panel-enter-from, .lx-panel-leave-to { transform: none; }
  .lx-skeleton i { animation: none; }
}
</style>
