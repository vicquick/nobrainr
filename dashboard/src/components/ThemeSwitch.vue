<template>
  <!-- Light / dark switch: two segments, the active one filled.
       Light = paper theme, dark = the codex theme. -->
  <div class="theme-switch" role="radiogroup" aria-label="Colour mode" :class="{ compact }">
    <button
      type="button"
      role="radio"
      :aria-checked="theme === 'paper'"
      :class="{ on: theme === 'paper' }"
      title="Light mode"
      @click="set('paper')"
    >
      <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8"
           stroke-linecap="round" aria-hidden="true">
        <circle cx="12" cy="12" r="4" />
        <path d="M12 2.5v2M12 19.5v2M4.6 4.6l1.4 1.4M18 18l1.4 1.4M2.5 12h2M19.5 12h2M4.6 19.4L6 18M18 6l1.4-1.4" />
      </svg>
      <span v-if="!compact" class="ts-label">Light</span>
    </button>
    <button
      type="button"
      role="radio"
      :aria-checked="theme === 'dark'"
      :class="{ on: theme === 'dark' }"
      title="Dark mode"
      @click="set('dark')"
    >
      <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8"
           stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M20.5 14.5A8.5 8.5 0 0 1 9.5 3.5a8.5 8.5 0 1 0 11 11z" />
      </svg>
      <span v-if="!compact" class="ts-label">Dark</span>
    </button>
  </div>
</template>

<script setup lang="ts">
import { useTheme } from '@/composables/useTheme'

defineProps<{ compact?: boolean }>()
const { theme, set } = useTheme()
</script>

<style scoped>
.theme-switch {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border: 1px solid var(--cp-rule);
  border-radius: 999px;
  background: rgba(var(--cp-paper-rgb), 0.6);
  flex-shrink: 0;
}
.theme-switch button {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 11px;
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: var(--cp-ink-mute);
  font: inherit;
  font-size: 12.5px;
  cursor: pointer;
  transition: background var(--cp-dur-hover) var(--cp-ease), color var(--cp-dur-hover) var(--cp-ease);
}
.theme-switch.compact button { width: 30px; padding: 0; justify-content: center; }
.theme-switch button:hover { color: var(--cp-ink); }
.theme-switch button.on {
  background: var(--cp-gold);
  color: rgb(var(--cp-paper-rgb));
}
.ts-label { letter-spacing: 0.01em; }
</style>
