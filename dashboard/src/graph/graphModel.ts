/**
 * Pure Graphology construction and visual-reducer logic for GraphView.
 *
 * Intentionally imports only `graphology` (zero WebGL / Sigma / DOM
 * dependencies) so graph construction, community drill-down filtering,
 * hub detection, and focus/search/type reducers run directly in Node tests.
 */

import Graph from 'graphology'
import type { CommunityGraphData, GraphData } from '@/types'

export interface EntityGraphBuildResult {
  graph: Graph
  hubNodes: Set<string>
  communityCount: number
}

export interface EntityVisualState {
  activeTypes: () => Set<string>
  totalEntityTypes: number
  focusedNode: () => string | null
  focusedNeighbors: Set<string>
  chatFocusedNodes: Set<string>
  chatFocusedNeighbors: Set<string>
  searchMatches: Set<string>
  hoveredNode: () => string | null
  hubNodes: Set<string>
}

export interface CommunityVisualState {
  hoveredNode: () => string | null
  hoveredNeighbors: Set<string>
  searchMatches: Set<string>
}

export function lightenHex(hex: string, amount: number): string {
  if (hex.startsWith('rgba') || hex.startsWith('rgb(')) return hex
  const h = hex.replace('#', '')
  if (h.length < 6) return hex
  const r = Math.min(255, parseInt(h.substring(0, 2), 16) + Math.round(255 * amount))
  const g = Math.min(255, parseInt(h.substring(2, 4), 16) + Math.round(255 * amount))
  const b = Math.min(255, parseInt(h.substring(4, 6), 16) + Math.round(255 * amount))
  return `rgb(${r}, ${g}, ${b})`
}

export function buildEntityGraph(
  graphData: GraphData,
  typeColors: Record<string, string>,
  drillCommunityId: number | null,
): EntityGraphBuildResult {
  const graph = new Graph()
  const communities = new Set<number>()

  const filteredNodes = drillCommunityId !== null
    ? graphData.nodes.filter((n) => n.data.community === drillCommunityId)
    : graphData.nodes
  const filteredNodeIds = new Set(filteredNodes.map((n) => n.data.id))

  for (const node of filteredNodes) {
    const mc = node.data.mention_count || 1
    communities.add(node.data.community)
    graph.addNode(node.data.id, {
      label: node.data.label,
      x: node.data.x,
      y: node.data.y,
      size: Math.max(2, Math.min(28, Math.pow(mc, 0.38) * 1.1)),
      color: typeColors[node.data.type] || '#8a8f98aa',
      labelColor: 'rgba(255, 255, 255, 0.7)',
      nodeType: node.data.type,
      community: node.data.community,
    })
  }

  const filteredEdges = drillCommunityId !== null
    ? graphData.edges.filter((e) => filteredNodeIds.has(e.data.source) && filteredNodeIds.has(e.data.target))
    : graphData.edges

  for (const edge of filteredEdges) {
    if (graph.hasNode(edge.data.source) && graph.hasNode(edge.data.target)) {
      try {
        graph.addEdge(edge.data.source, edge.data.target, {
          label: edge.data.label,
          size: 0.8,
          color: '#272218',
        })
      } catch {
        // duplicate edge
      }
    }
  }

  const hubNodes = new Set<string>()
  graph.forEachNode((node) => {
    if (graph.degree(node) >= 10) hubNodes.add(node)
  })

  return { graph, hubNodes, communityCount: communities.size }
}

export function buildCommunityGraph(communityGraphData: CommunityGraphData): Graph {
  const graph = new Graph()

  for (const node of communityGraphData.nodes) {
    const size = Math.max(8, Math.min(60, Math.sqrt(node.data.size) * 3))
    graph.addNode(node.data.id, {
      label: node.data.label,
      x: node.data.x,
      y: node.data.y,
      size,
      color: node.data.color,
      labelColor: 'rgba(255, 255, 255, 0.85)',
      nodeType: node.data.type,
      community: node.data.community_id,
      communityId: node.data.community_id,
      memberCount: node.data.member_count,
      summary: node.data.summary,
      topEntities: node.data.top_entities,
    })
  }

  for (const edge of communityGraphData.edges) {
    if (graph.hasNode(edge.data.source) && graph.hasNode(edge.data.target)) {
      try {
        graph.addEdge(edge.data.source, edge.data.target, {
          size: Math.max(0.8, Math.min(3, Math.sqrt(edge.data.weight) * 0.5)),
          color: '#28231a',
        })
      } catch {
        // duplicate edge
      }
    }
  }

  return graph
}

export function createEntityNodeReducer(graph: Graph, state: EntityVisualState) {
  return (node: string, data: Record<string, any>) => {
    const res = { ...data }
    const type = graph.getNodeAttribute(node, 'nodeType')
    const activeTypes = state.activeTypes()

    if (activeTypes.size < state.totalEntityTypes && !activeTypes.has(type)) {
      res.hidden = true
      return res
    }

    const focusedNode = state.focusedNode()
    if (focusedNode) {
      if (node === focusedNode) {
        res.zIndex = 2
        res.size = (res.size as number) * 1.6
        res.forceLabel = true
        res.labelColor = '#000000'
        res.labelBgColor = 'rgba(255, 255, 255, 0.95)'
      } else if (state.focusedNeighbors.has(node)) {
        res.zIndex = 1
        res.forceLabel = true
        res.labelColor = 'rgba(255, 255, 255, 0.92)'
        res.labelBgColor = 'rgba(var(--cp-paper-deep-rgb), 0.82)'
      } else {
        res.hidden = true
      }
      return res
    }

    if (state.chatFocusedNodes.size > 0) {
      if (state.chatFocusedNodes.has(node)) {
        res.zIndex = 2
        res.size = (res.size as number) * 1.6
        res.forceLabel = true
        res.labelColor = '#000000'
        res.labelBgColor = 'rgba(255, 255, 255, 0.95)'
      } else if (state.chatFocusedNeighbors.has(node)) {
        res.zIndex = 1
        res.forceLabel = true
        res.labelColor = 'rgba(255, 255, 255, 0.92)'
        res.labelBgColor = 'rgba(var(--cp-paper-deep-rgb), 0.82)'
      } else {
        res.hidden = true
      }
      return res
    }

    if (state.searchMatches.size > 0) {
      if (state.searchMatches.has(node)) {
        res.zIndex = 1
        res.color = lightenHex(res.color as string, 0.3)
        res.forceLabel = true
        res.labelColor = 'rgba(255, 255, 255, 0.9)'
      } else {
        res.color = 'rgba(var(--cp-ink-rgb), 0.15)'
        res.size = 1.5
        res.label = ''
      }
      return res
    }

    if (state.hoveredNode() === node) {
      res.forceLabel = true
      res.labelColor = '#000000'
      res.labelBgColor = 'rgba(255, 255, 255, 0.92)'
    }

    return res
  }
}

export function createEntityEdgeReducer(graph: Graph, state: EntityVisualState) {
  return (edge: string, data: Record<string, any>) => {
    const res = { ...data }
    const focusedNode = state.focusedNode()

    if (focusedNode) {
      if (graph.extremities(edge).includes(focusedNode)) {
        res.color = '#8a7a5a'
        res.size = 1.5
        res.zIndex = 1
      } else {
        res.hidden = true
      }
      return res
    }

    if (state.chatFocusedNodes.size > 0) {
      const [src, tgt] = graph.extremities(edge)
      if (state.chatFocusedNodes.has(src) || state.chatFocusedNodes.has(tgt)) {
        res.color = '#8a7a5a'
        res.size = 1.5
        res.zIndex = 1
      } else {
        res.hidden = true
      }
      return res
    }

    if (state.searchMatches.size > 0) {
      const [src, tgt] = graph.extremities(edge)
      if (!state.searchMatches.has(src) || !state.searchMatches.has(tgt)) {
        res.hidden = true
      } else {
        res.color = '#4d4430'
      }
      return res
    }

    const hoveredNode = state.hoveredNode()
    if (hoveredNode) {
      const [src, tgt] = graph.extremities(edge)
      if (src === hoveredNode || tgt === hoveredNode) {
        res.color = '#8a7a5a'
        res.size = 1.5
        res.zIndex = 1
        return res
      }
    }

    const [src, tgt] = graph.extremities(edge)
    if (!state.hubNodes.has(src) || !state.hubNodes.has(tgt)) {
      res.hidden = true
    }

    return res
  }
}

export function createCommunityNodeReducer(state: CommunityVisualState) {
  return (node: string, data: Record<string, any>) => {
    const res = { ...data }
    const hoveredNode = state.hoveredNode()
    if (hoveredNode) {
      if (hoveredNode === node) {
        res.zIndex = 2
        res.size = (res.size as number) * 1.18
        res.forceLabel = true
        res.labelColor = '#000000'
        res.labelBgColor = 'rgba(255, 255, 255, 0.95)'
      } else if (state.hoveredNeighbors.has(node)) {
        res.zIndex = 1
        res.forceLabel = true
        res.labelColor = 'rgba(255, 255, 255, 0.92)'
      } else {
        res.color = 'rgba(var(--cp-ink-rgb), 0.30)'
        res.label = ''
      }
    }
    if (state.searchMatches.size > 0) {
      if (state.searchMatches.has(node)) {
        res.forceLabel = true
        res.zIndex = 1
      } else {
        res.color = 'rgba(var(--cp-ink-rgb), 0.15)'
        res.size = 3
        res.label = ''
      }
    }
    return res
  }
}

export function createCommunityEdgeReducer(graph: Graph, state: CommunityVisualState) {
  return (edge: string, data: Record<string, any>) => {
    const res = { ...data }
    if (state.searchMatches.size > 0) {
      const [src, tgt] = graph.extremities(edge)
      if (!state.searchMatches.has(src) && !state.searchMatches.has(tgt)) {
        res.hidden = true
      }
    }
    return res
  }
}
