/**
 * Small 3D force layout for a few hundred nodes (the lexicon graph).
 *
 * O(n²) repulsion + springs along links + gravity to the centre, run to rest
 * synchronously: 220 nodes × 320 ticks ≈ 15M pair steps, ~60 ms. Seeded, so
 * the same graph always lands in the same shape (the reader's mental map
 * survives a reload).
 */
export interface Layout3d {
  /** x, y, z per node */
  pos: Float32Array
}

function rng(seed: number) {
  let s = seed >>> 0 || 1
  return () => {
    s ^= s << 13
    s ^= s >>> 17
    s ^= s << 5
    return (s >>> 0) / 4294967296
  }
}

export function layout3d(
  n: number,
  links: ArrayLike<number>,   // flat index pairs
  weight: ArrayLike<number>,  // per node, bigger = pulled closer to the centre
  opts: { radius?: number; ticks?: number; seed?: number } = {},
): Layout3d {
  const R = opts.radius ?? 300
  const ticks = opts.ticks ?? 320
  const rand = rng(opts.seed ?? 7)
  const pos = new Float32Array(n * 3)
  const vel = new Float32Array(n * 3)
  for (let i = 0; i < n; i++) {
    // uniform in a ball
    const u = rand() * 2 - 1
    const t = rand() * Math.PI * 2
    const r = R * Math.cbrt(rand())
    const s = Math.sqrt(1 - u * u)
    pos[i * 3] = r * s * Math.cos(t)
    pos[i * 3 + 1] = r * s * Math.sin(t)
    pos[i * 3 + 2] = r * u
  }
  let maxW = 1
  for (let i = 0; i < n; i++) maxW = Math.max(maxW, weight[i] || 0)

  // dense graphs (6k links on 220 nodes) need weak springs and a strong push,
  // otherwise the hubs collapse into one blob
  const repulse = 9000
  const springLen = 120
  const springK = 0.004
  for (let k = 0; k < ticks; k++) {
    const alpha = 1 - k / ticks
    // repulsion
    for (let i = 0; i < n; i++) {
      const ix = pos[i * 3], iy = pos[i * 3 + 1], iz = pos[i * 3 + 2]
      for (let j = i + 1; j < n; j++) {
        let dx = ix - pos[j * 3], dy = iy - pos[j * 3 + 1], dz = iz - pos[j * 3 + 2]
        let d2 = dx * dx + dy * dy + dz * dz
        if (d2 < 1) { dx = rand() - 0.5; dy = rand() - 0.5; dz = rand() - 0.5; d2 = 1 }
        if (d2 > 160000) continue // beyond 400 units the push is negligible
        const f = (repulse * alpha) / d2
        const d = Math.sqrt(d2)
        const fx = (dx / d) * f, fy = (dy / d) * f, fz = (dz / d) * f
        vel[i * 3] += fx; vel[i * 3 + 1] += fy; vel[i * 3 + 2] += fz
        vel[j * 3] -= fx; vel[j * 3 + 1] -= fy; vel[j * 3 + 2] -= fz
      }
    }
    // springs
    for (let e = 0; e + 1 < links.length; e += 2) {
      const a = links[e], b = links[e + 1]
      if (a === b || a >= n || b >= n) continue
      const dx = pos[b * 3] - pos[a * 3], dy = pos[b * 3 + 1] - pos[a * 3 + 1], dz = pos[b * 3 + 2] - pos[a * 3 + 2]
      const d = Math.sqrt(dx * dx + dy * dy + dz * dz) || 1
      const f = (d - springLen) * springK * alpha
      const fx = (dx / d) * f, fy = (dy / d) * f, fz = (dz / d) * f
      vel[a * 3] += fx; vel[a * 3 + 1] += fy; vel[a * 3 + 2] += fz
      vel[b * 3] -= fx; vel[b * 3 + 1] -= fy; vel[b * 3 + 2] -= fz
    }
    // gravity: heavy nodes sink to the middle, light ones float outward
    for (let i = 0; i < n; i++) {
      const g = 0.0015 + 0.006 * ((weight[i] || 0) / maxW)
      vel[i * 3] -= pos[i * 3] * g * alpha
      vel[i * 3 + 1] -= pos[i * 3 + 1] * g * alpha
      vel[i * 3 + 2] -= pos[i * 3 + 2] * g * alpha
    }
    for (let i = 0; i < n * 3; i++) {
      vel[i] *= 0.6
      // clamp a single step so a close pair cannot fling a node away
      const v = Math.max(-12, Math.min(12, vel[i]))
      pos[i] += v
    }
  }
  // normalise: centre, then scale so the 95th-percentile node sits at R
  let cx = 0, cy = 0, cz = 0
  for (let i = 0; i < n; i++) { cx += pos[i * 3]; cy += pos[i * 3 + 1]; cz += pos[i * 3 + 2] }
  cx /= n || 1; cy /= n || 1; cz /= n || 1
  const dist: number[] = []
  for (let i = 0; i < n; i++) {
    pos[i * 3] -= cx; pos[i * 3 + 1] -= cy; pos[i * 3 + 2] -= cz
    dist.push(Math.hypot(pos[i * 3], pos[i * 3 + 1], pos[i * 3 + 2]))
  }
  dist.sort((a, b) => a - b)
  const p95 = dist[Math.floor(dist.length * 0.95)] || 1
  const k = R / p95
  for (let i = 0; i < n * 3; i++) pos[i] *= k
  return { pos }
}
