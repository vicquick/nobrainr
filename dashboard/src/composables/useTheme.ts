import { ref } from 'vue'
import { useTheme as useVuetifyTheme } from 'vuetify'

/** The two looks: 'paper' (default, light + grain) and 'dark' (codex). */
export type ThemeName = 'paper' | 'dark'

const KEY = 'nobrainr.theme'

function stored(): ThemeName {
  try {
    return localStorage.getItem(KEY) === 'dark' ? 'dark' : 'paper'
  } catch {
    return 'paper'
  }
}

const current = ref<ThemeName>(stored())

/** Sets html[data-theme] before the first paint (called from main.ts). */
export function applyStoredTheme(): void {
  document.documentElement.dataset.theme = current.value
}

/** Theme state shared by every caller; switches Vuetify and the CSS tokens together. */
export function useTheme() {
  const vuetify = useVuetifyTheme()

  function set(name: ThemeName) {
    current.value = name
    document.documentElement.dataset.theme = name
    vuetify.global.name.value = name
    try {
      localStorage.setItem(KEY, name)
    } catch {
      /* private mode: the choice lasts for this tab only */
    }
  }

  function toggle() {
    set(current.value === 'paper' ? 'dark' : 'paper')
  }

  return { theme: current, set, toggle }
}
