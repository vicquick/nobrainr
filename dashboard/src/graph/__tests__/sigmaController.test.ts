import { describe, expect, it } from 'vitest'
import {
  buildCommunityGraph,
  buildEntityGraph,
  createCommunityEdgeReducer,
  createCommunityNodeReducer,
  createEntityEdgeReducer,
  createEntityNodeReducer,
  lightenHex,
} from '../graphModel'
import type { CommunityGraphData, GraphData } from '@/types'

function sampleEntityData(): GraphData {
  const nodes: GraphData['nodes'] = [
    { data: { id: 'hub', label: 'Hub', type: 'concept', mention_count: 25, community: 1, x: 0, y: 0 } },
    { data: { id: 'b', label: 'Beta', type: 'tool', mention_count: 3, community: 1, x: 1, y: 1 } },
    { data: { id: 'c', label: 'Gamma', type: 'person', mention_count: 1, community: 2, x: 2, y: 2 } },
  ]
  const edges: GraphData['edges'] = [
    { data: { id: 'e1', source: 'hub', target: 'b', label: 'uses', confidence: 0.9 } },
    { data: { id: 'e2', source: 'hub', target: 'c', label: 'mentions', confidence: 0.9 } },
  ]
  return { nodes, edges }
}

describe('sigmaController', () => {
  it('builds entity graph and filters by community on drill-down', () => {
    const full = buildEntityGraph(sampleEntityData(), { concept: '#c8a96e' }, null)
    expect(full.graph.order).toBe(3)
    expect(full.graph.size).toBe(2)
    expect(full.communityCount).toBe(2)

    const drilled = buildEntityGraph(sampleEntityData(), { concept: '#c8a96e' }, 1)
    expect(drilled.graph.order).toBe(2)
    expect(drilled.graph.size).toBe(1)
    expect(drilled.graph.hasNode('c')).toBe(false)
  })

  it('builds community graph with scaled node sizes', () => {
    const data: CommunityGraphData = {
      nodes: [
        {
          data: {
            id: 'comm-1',
            label: 'Core',
            type: 'community',
            community_id: 1,
            member_count: 12,
            size: 16,
            color: '#c8a96e',
            summary: 'Core systems',
            top_entities: [],
            key_topics: [],
            x: 0,
            y: 0,
          },
        },
      ],
      edges: [],
    }
    const graph = buildCommunityGraph(data)
    expect(graph.order).toBe(1)
    expect(graph.getNodeAttribute('comm-1', 'size')).toBe(12)
  })

  it('entity reducers isolate focused subgraph and hide non-hub edges at rest', () => {
    const { graph, hubNodes } = buildEntityGraph(sampleEntityData(), {}, null)
    let focused: string | null = null
    const state = {
      activeTypes: () => new Set(['concept', 'tool', 'person']),
      totalEntityTypes: 3,
      focusedNode: () => focused,
      focusedNeighbors: new Set(['b']),
      chatFocusedNodes: new Set<string>(),
      chatFocusedNeighbors: new Set<string>(),
      searchMatches: new Set<string>(),
      hoveredNode: () => null,
      hubNodes,
    }
    const nodeReducer = createEntityNodeReducer(graph, state)
    const edgeReducer = createEntityEdgeReducer(graph, state)

    // At rest, non-hub edges are hidden
    const edgeId = graph.edge('hub', 'b')!
    expect(edgeReducer(edgeId, { color: '#272218' }).hidden).toBe(true)

    // Focus 'hub': 'hub' and neighbor 'b' visible, 'c' hidden
    focused = 'hub'
    expect(nodeReducer('hub', { size: 10 }).forceLabel).toBe(true)
    expect(nodeReducer('b', { size: 10 }).hidden).toBeUndefined()
    expect(nodeReducer('c', { size: 10 }).hidden).toBe(true)
    expect(edgeReducer(edgeId, { color: '#272218' }).hidden).toBeUndefined()
  })

  it('community reducers dim non-matching nodes and hide unrelated edges on search', () => {
    const graph = buildCommunityGraph({
      nodes: [
        { data: { id: '1', label: 'One', type: 'community', community_id: 1, member_count: 5, size: 9, color: '#fff', summary: '', top_entities: [], key_topics: [], x: 0, y: 0 } },
        { data: { id: '2', label: 'Two', type: 'community', community_id: 2, member_count: 5, size: 9, color: '#fff', summary: '', top_entities: [], key_topics: [], x: 1, y: 1 } },
      ],
      edges: [{ data: { id: 'e', source: '1', target: '2', weight: 2 } }],
    })
    const state = {
      hoveredNode: () => null,
      hoveredNeighbors: new Set<string>(),
      searchMatches: new Set(['1']),
    }
    const nr = createCommunityNodeReducer(state)
    const er = createCommunityEdgeReducer(graph, state)
    expect(nr('1', { size: 10, label: 'One' }).forceLabel).toBe(true)
    expect(nr('2', { size: 10, label: 'Two' }).label).toBe('')
    expect(er(graph.edge('1', '2')!, {}).hidden).toBeUndefined()
  })

  it('lightens hex colors and passes rgb/rgba through untouched', () => {
    expect(lightenHex('#000000', 0.5)).toBe('rgb(128, 128, 128)')
    expect(lightenHex('rgba(1,2,3,0.5)', 0.5)).toBe('rgba(1,2,3,0.5)')
  })
})
