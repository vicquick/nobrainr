import { describe, expect, it } from 'vitest'
import { buildArtifactDownloadFilename } from '../artifactDownload'

describe('buildArtifactDownloadFilename', () => {
  it('maps single-file artifact content types to clean extensions', () => {
    expect(buildArtifactDownloadFilename('bimavo-architecture-map-2026-12', 'text/html')).toBe(
      'bimavo-architecture-map-2026-12.html'
    )
    expect(buildArtifactDownloadFilename('viewer-command-dispatcher-11120-s1', 'text/markdown')).toBe(
      'viewer-command-dispatcher-11120-s1.md'
    )
    expect(buildArtifactDownloadFilename('schema', 'application/json')).toBe('schema.json')
    expect(buildArtifactDownloadFilename('diagram', 'image/svg+xml')).toBe('diagram.svg')
    expect(buildArtifactDownloadFilename('widget', 'application/vnd.ant.react')).toBe('widget.tsx')
    expect(buildArtifactDownloadFilename('log', 'text/plain')).toBe('log.txt')
    expect(buildArtifactDownloadFilename('unknown', 'application/octet-stream')).toBe('unknown.txt')
  })

  it('uses bundled filename when a file is selected and avoids duplicate slug prefix', () => {
    expect(buildArtifactDownloadFilename('cad-deck', 'text/html', '01-overview.html')).toBe(
      'cad-deck-01-overview.html'
    )
    expect(buildArtifactDownloadFilename('cad-deck', 'text/html', 'cad-deck-02.html')).toBe(
      'cad-deck-02.html'
    )
    expect(buildArtifactDownloadFilename('cad-deck', 'text/html', 'notes/readme.md')).toBe(
      'cad-deck-readme.md'
    )
  })
})
