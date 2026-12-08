<template>
  <div class="origin-pane pa-4">
    <div v-if="loading" class="d-flex align-center justify-center pa-8">
      <v-progress-circular indeterminate size="20" color="primary" />
      <span class="ml-3 text-body-2 text-medium-emphasis">Tracing source…</span>
    </div>

    <div v-else-if="error" class="text-center pa-6">
      <v-icon icon="mdi-alert-circle-outline" color="error" size="24" class="mb-2 d-block mx-auto" />
      <div class="text-caption text-medium-emphasis">{{ error }}</div>
    </div>

    <template v-else-if="origin">
      <!-- Conversation -->
      <template v-if="origin.origin_kind === 'conversation' && origin.conversation">
        <div class="origin-header mb-3">
          <div class="d-flex align-center ga-2 mb-1">
            <v-icon icon="mdi-chat-processing-outline" size="14" color="primary" />
            <span class="text-caption font-weight-medium">{{ origin.conversation.title }}</span>
          </div>
          <div class="d-flex flex-wrap ga-3 text-caption text-medium-emphasis">
            <span v-if="origin.conversation.model">{{ origin.conversation.model }}</span>
            <span v-if="origin.conversation.original_date">{{ formatDate(origin.conversation.original_date) }}</span>
            <span>{{ origin.conversation.message_count }} messages</span>
            <span class="origin-window-meta">
              Window {{ origin.conversation.window_index + 1 }} / {{ origin.conversation.total_windows }}
              (msgs {{ origin.conversation.window_start + 1 }}–{{ origin.conversation.window_end + 1 }})
            </span>
          </div>
        </div>

        <div ref="threadEl" class="conversation-thread">
          <template v-for="(msg, idx) in visibleMessages" :key="idx">
            <details
              v-if="msg.role === 'tool'"
              class="tool-msg-details mb-1"
              :class="{ 'window-highlight': isInWindow(msg._globalIdx, origin.conversation) }"
            >
              <summary class="tool-summary text-caption text-medium-emphasis">
                <v-icon size="11">mdi-wrench-outline</v-icon>
                Tool output ({{ (msg.content || '').length }} chars)
              </summary>
              <pre class="msg-content tool-content mt-1">{{ msg.content }}</pre>
            </details>

            <div
              v-else
              class="msg-bubble mb-2"
              :class="[`role-${msg.role}`, { 'window-highlight': isInWindow(msg._globalIdx, origin.conversation) }]"
              :data-msg-idx="msg._globalIdx"
            >
              <div class="msg-role-label text-caption mb-1">
                <span>{{ msg.role === 'user' ? 'You' : 'Assistant' }}</span>
                <span v-if="msg.timestamp" class="ml-2 msg-time">{{ formatMsgTimestamp(msg.timestamp) }}</span>
                <span
                  v-if="isInWindow(msg._globalIdx, origin.conversation)"
                  class="cp-this-memory-mark ml-2"
                >distilled from here</span>
              </div>
              <pre class="msg-content">{{ msg.content }}</pre>
            </div>
          </template>

          <div
            v-if="!showAllMessages && origin.conversation.messages.length > MSG_PREVIEW_COUNT"
            class="text-center mt-3"
          >
            <v-btn size="small" variant="tonal" @click="showAllMessages = true">
              Show all {{ origin.conversation.messages.length }} messages
            </v-btn>
          </div>
        </div>
      </template>

      <!-- Document chunks -->
      <template v-else-if="origin.origin_kind === 'document_chunk' && origin.document">
        <div class="origin-header mb-3">
          <div class="d-flex align-center ga-2 mb-1">
            <v-icon icon="mdi-file-document-outline" size="14" color="secondary" />
            <span class="text-caption font-weight-medium text-truncate">
              {{ origin.document.file_path || origin.document.document_title || 'Document' }}
            </span>
          </div>
          <div class="text-caption text-medium-emphasis">
            Chunk {{ origin.document.chunk_index + 1 }} of {{ origin.document.chunk_total }}
          </div>
          <div v-if="origin.document.contextual_prefix" class="mt-2 pa-2 rounded origin-prefix">
            <v-icon icon="mdi-information-outline" size="12" class="mr-1" style="opacity: 0.5;" />
            <span class="text-caption" style="opacity: 0.65; font-style: italic;">{{ origin.document.contextual_prefix }}</span>
          </div>
        </div>

        <div class="chunk-reading-pane">
          <div
            v-for="chunk in origin.document.chunks"
            :key="chunk.chunk_index"
            class="chunk-block"
            :class="{ 'chunk-current': chunk.is_current }"
          >
            <div class="chunk-index-label text-caption">
              <span>§ {{ chunk.chunk_index + 1 }}</span>
              <span v-if="chunk.is_current" class="cp-this-memory-mark">this memory</span>
            </div>
            <pre class="chunk-content">{{ chunk.content }}</pre>
          </div>
        </div>
      </template>

      <!-- Self-contained / Derived -->
      <template v-else-if="origin.origin_kind === 'self' || origin.origin_kind === 'derived'">
        <div class="origin-header mb-3">
          <div class="d-flex align-center ga-2">
            <v-icon
              :icon="origin.origin_kind === 'derived' ? 'mdi-merge' : sourceIcon(origin.source_type)"
              size="14"
              color="secondary"
            />
            <span class="text-caption font-weight-medium">
              {{ origin.origin_kind === 'derived' ? 'Synthesised from multiple sources' : sourceLabel(origin.source_type) }}
            </span>
          </div>
        </div>
        <div v-if="origin.self_metadata && Object.keys(origin.self_metadata).length" class="mb-3">
          <div class="d-flex flex-wrap ga-2">
            <template v-for="(v, k) in origin.self_metadata" :key="k">
              <span v-if="v" class="cp-meta-pill">
                <em>{{ k }}:</em> {{ v }}
              </span>
            </template>
          </div>
        </div>
        <div class="cp-prose" v-html="renderedSelfContent" @click="onProseClick" />
      </template>

      <!-- No source -->
      <template v-else>
        <div class="text-center pa-8">
          <v-icon icon="mdi-ghost-outline" size="32" class="mb-2 d-block mx-auto" style="opacity: 0.2;" />
          <div class="text-caption text-medium-emphasis">No source record for {{ origin.source_type }}</div>
        </div>
      </template>
    </template>

    <div v-else class="text-center pa-8">
      <v-icon icon="mdi-source-branch" size="32" class="mb-2 d-block mx-auto" style="opacity: 0.12;" />
      <div class="text-caption text-medium-emphasis">Click Origin to trace this entry</div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { api } from '@/api/transport'
import { linkifyEntities } from '@/composables/useEntityLinks'
import { renderMemoryMarkdown } from '@/composables/useMarkdown'
import { formatDate, formatMsgTimestamp } from '@/utils/format'
import type { Entity } from '@/types'

interface ConvMessage {
  role: string
  content: string
  timestamp?: number
  _globalIdx: number
}

interface OriginConversation {
  id: string
  title: string
  model: string | null
  original_date: string | null
  message_count: number
  messages: Omit<ConvMessage, '_globalIdx'>[]
  window_index: number
  total_windows: number
  window_start: number
  window_end: number
}

interface OriginDocument {
  file_path: string
  document_title: string
  document_id: string
  chunk_index: number
  chunk_total: number
  contextual_prefix: string | null
  chunks: { chunk_index: number; content: string; is_current: boolean }[]
}

interface OriginData {
  origin_kind: 'conversation' | 'document_chunk' | 'self' | 'derived' | 'none'
  source_type: string
  conversation?: OriginConversation
  document?: OriginDocument
  self_content?: string
  self_metadata?: Record<string, string | null>
}

const props = withDefaults(
  defineProps<{
    memoryId: string
    active?: boolean
    entities?: Entity[]
  }>(),
  {
    active: true,
    entities: () => [],
  }
)

const emit = defineEmits<{
  entityClick: [entityId: string]
}>()

const MSG_PREVIEW_COUNT = 30
const origin = ref<OriginData | null>(null)
const loading = ref(false)
const error = ref('')
const showAllMessages = ref(false)
const threadEl = ref<HTMLElement | null>(null)
let loadedForId: string | null = null

const visibleMessages = computed<ConvMessage[]>(() => {
  if (!origin.value?.conversation) return []
  const msgs = origin.value.conversation.messages.map((m, i) => ({ ...m, _globalIdx: i }))
  if (showAllMessages.value) return msgs
  const { window_start, window_end } = origin.value.conversation
  const pad = 5
  const start = Math.max(0, window_start - pad)
  const end = Math.min(msgs.length - 1, window_end + pad)
  return msgs.slice(start, end + 1)
})

const renderedSelfContent = computed(() => {
  const html = renderMemoryMarkdown(origin.value?.self_content || '')
  return props.entities.length > 0 ? linkifyEntities(html, props.entities) : html
})

function isInWindow(idx: number, conv: OriginConversation): boolean {
  return idx >= conv.window_start && idx <= conv.window_end
}

function sourceIcon(st: string): string {
  const map: Record<string, string> = {
    github: 'mdi-source-commit',
    crawl: 'mdi-web',
    'claude-code': 'mdi-console',
    claude_memory: 'mdi-head-lightbulb-outline',
    manual: 'mdi-pencil-outline',
  }
  return map[st] || 'mdi-file-outline'
}

function sourceLabel(st: string): string {
  const map: Record<string, string> = {
    github: 'GitHub commit',
    crawl: 'Crawled web page',
    'claude-code': 'Claude Code session',
    claude_memory: 'Claude memory',
    manual: 'Manual entry',
  }
  return map[st] || st
}

function onProseClick(e: MouseEvent) {
  const link = (e.target as HTMLElement | null)?.closest?.('a[data-entity-id]') as HTMLElement | null
  if (link?.dataset.entityId) {
    e.preventDefault()
    emit('entityClick', link.dataset.entityId)
  }
}

async function load() {
  if (!props.memoryId || loadedForId === props.memoryId || loading.value) return
  const targetId = props.memoryId
  loading.value = true
  error.value = ''
  try {
    const data = await api.getJson<OriginData>(`/api/memories/${encodeURIComponent(targetId)}/origin`)
    if (props.memoryId !== targetId) return
    origin.value = data
    loadedForId = targetId
    if (data.origin_kind === 'conversation') {
      await nextTick()
      const el = threadEl.value?.querySelector('[data-msg-idx]') as HTMLElement | null
      el?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
  } catch (e: unknown) {
    if (props.memoryId === targetId) {
      error.value = e instanceof Error ? e.message : 'Failed to load origin'
    }
  } finally {
    loading.value = false
  }
}

watch(
  () => props.memoryId,
  () => {
    origin.value = null
    error.value = ''
    showAllMessages.value = false
    loadedForId = null
    if (props.active) void load()
  }
)

watch(
  () => props.active,
  (isActive) => {
    if (isActive) void load()
  },
  { immediate: true }
)
</script>

<style scoped>
.origin-header {
  padding: 10px 12px;
  border-radius: 8px;
  background: rgba(var(--cp-paper-raised-rgb), 0.7);
  border: 1px solid var(--cp-rule);
}

.origin-window-meta {
  color: var(--cp-gold);
}

.origin-prefix {
  background: rgba(var(--cp-gold-rgb), 0.06);
  border: 1px solid var(--cp-rule);
}

.conversation-thread {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tool-summary {
  cursor: pointer;
  padding: 4px 8px;
  list-style: none;
  display: flex;
  align-items: center;
  gap: 4px;
}

.msg-bubble {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--cp-rule);
  background: rgba(var(--cp-paper-raised-rgb), 0.45);
}

.msg-bubble.role-user {
  border-left: 3px solid var(--cp-gold);
}

.msg-bubble.window-highlight,
.tool-msg-details.window-highlight {
  border-color: rgba(var(--cp-gold-rgb), 0.55);
  background: rgba(var(--cp-gold-rgb), 0.08);
}

.msg-role-label {
  font-weight: 600;
  color: var(--cp-ink-mute);
}

.msg-time {
  opacity: 0.45;
}

.msg-content,
.chunk-content {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--cp-font-body);
  font-size: 13px;
  line-height: 1.55;
  color: var(--cp-ink);
}

.tool-content {
  font-family: var(--cp-font-mono);
  font-size: 11.5px;
  opacity: 0.75;
  padding: 6px 8px;
}

.chunk-reading-pane {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.chunk-block {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--cp-rule);
  background: rgba(var(--cp-paper-raised-rgb), 0.4);
}

.chunk-block.chunk-current {
  border-color: rgba(var(--cp-gold-rgb), 0.55);
  background: rgba(var(--cp-gold-rgb), 0.08);
}

.chunk-index-label {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
  color: var(--cp-ink-mute);
  font-weight: 600;
}

.cp-this-memory-mark {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--cp-gold-faint);
  border: 1px solid rgba(var(--cp-gold-rgb), 0.45);
  color: var(--cp-gold);
  font-size: 10.5px;
  font-weight: 500;
}

.cp-meta-pill {
  display: inline-flex;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--cp-paper-raised-rgb), 0.75);
  border: 1px solid var(--cp-rule);
  font-size: 11.5px;
  color: var(--cp-ink);
}
.cp-meta-pill em {
  color: var(--cp-ink-mute);
  font-style: normal;
}
</style>
