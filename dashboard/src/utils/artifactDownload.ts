const DOWNLOAD_EXTENSIONS: Record<string, string> = {
  'text/html': '.html',
  'text/markdown': '.md',
  'image/svg+xml': '.svg',
  'application/json': '.json',
  'application/vnd.ant.react': '.tsx',
  'text/plain': '.txt',
}

function sanitizeSegment(raw: string): string {
  return raw
    .trim()
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/^[.-]+|[.-]+$/g, '')
}

/**
 * Build a clean local filename for downloading an artifact or one of its bundled files.
 */
export function buildArtifactDownloadFilename(
  slug: string,
  contentType: string,
  selectedFile?: string | null
): string {
  const safeSlug = sanitizeSegment(slug) || 'artifact'
  if (selectedFile) {
    const base = selectedFile.split('/').pop() ?? ''
    const safeBase = sanitizeSegment(base)
    if (safeBase) {
      if (safeBase.toLowerCase().startsWith(safeSlug.toLowerCase())) {
        return safeBase
      }
      return `${safeSlug}-${safeBase}`
    }
  }
  const ext = DOWNLOAD_EXTENSIONS[contentType] ?? '.txt'
  return `${safeSlug}${ext}`
}
