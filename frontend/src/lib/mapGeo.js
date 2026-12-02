// Pure geometry/grouping helpers for the operations map.
const M_PER_DEG = 111320
const SEV_RANK = { critical: 3, high: 2, medium: 1, low: 0, info: 0 }

/** Path colours on the operations map: the kind of subject first (watchlist red, associate
    orange, armed purple, vehicle amber), a lighter or darker shade for a second one of a kind. */
export const PATH_COLORS = {
  watchlist: ['#e5534b', '#ff8a80', '#b3261e'],
  associate: ['#f0935a', '#ffb77a', '#c2622a'],
  armed: ['#a371f7', '#c9a7ff', '#7d4ccf'],
  vehicle: ['#d9a531', '#f2cc60', '#a87d12'],
  other: ['#39c5cf', '#7ee0e6', '#1f8f96'],
}

/** {path id: colour} for a list of paths (from /map/paths). */
export function pathColors(paths = []) {
  const seen = {}
  const out = {}
  paths.forEach((p) => {
    const shades = PATH_COLORS[p.subject] || PATH_COLORS.other
    const n = seen[p.subject] || 0
    seen[p.subject] = n + 1
    out[p.id] = shades[n % shades.length]
  })
  return out
}

/** Cameras sharing identical coordinates are fanned out on a tiny circle so every one stays clickable. */
export function spreadCameras(cameras) {
  const groups = new Map()
  cameras.forEach((c) => {
    const key = `${c.lat.toFixed(5)},${c.lng.toFixed(5)}`
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key).push(c)
  })
  const out = []
  groups.forEach((list) => {
    list.forEach((c, i) => {
      if (list.length === 1) { out.push({ ...c, plat: c.lat, plng: c.lng, spread: false }); return }
      const ang = (2 * Math.PI * i) / list.length
      const r = 0.00018
      out.push({ ...c, plat: c.lat + r * Math.cos(ang), plng: c.lng + r * Math.sin(ang), spread: true })
    })
  })
  return out
}

/** Pie-slice polygon for a camera's field of view. */
export function fovPolygon(cam) {
  const range = cam.range_m || 40
  const half = (cam.fov || 70) / 2
  const pts = [[cam.plat, cam.plng]]
  for (let a = -half; a <= half; a += 5) {
    const bearing = ((cam.heading + a) * Math.PI) / 180
    const dLat = (range * Math.cos(bearing)) / M_PER_DEG
    const dLng = (range * Math.sin(bearing)) / (M_PER_DEG * Math.cos((cam.plat * Math.PI) / 180))
    pts.push([cam.plat + dLat, cam.plng + dLng])
  }
  return pts
}

/** Alerts grouped by camera so each camera shows one badge with a count. */
export function groupEvents(events, cams) {
  const byCam = new Map(cams.map((c) => [c.camera_id, c]))
  const groups = new Map()
  events.forEach((e) => {
    const cam = byCam.get(e.camera_id)
    const lat = cam ? cam.plat : e.lat
    const lng = cam ? cam.plng : e.lng
    if (lat == null || lng == null) return
    const key = cam ? cam.camera_id : `${Number(lat).toFixed(5)},${Number(lng).toFixed(5)}`
    if (!groups.has(key)) groups.set(key, { key, cameraId: cam?.camera_id || null, name: cam?.name || e.camera_name, lat, lng, events: [] })
    groups.get(key).events.push(e)
  })
  return [...groups.values()].map((g) => ({
    ...g,
    severity: g.events.reduce((m, e) => (SEV_RANK[e.severity] > SEV_RANK[m] ? e.severity : m), 'low'),
  }))
}


/** Compass bearing (degrees, 0 = north, clockwise) from one point to another. */
export function bearingDeg(lat1, lng1, lat2, lng2) {
  const toRad = (d) => (d * Math.PI) / 180
  const y = Math.sin(toRad(lng2 - lng1)) * Math.cos(toRad(lat2))
  const x = Math.cos(toRad(lat1)) * Math.sin(toRad(lat2)) - Math.sin(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.cos(toRad(lng2 - lng1))
  return ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360
}

/** A subject's sightings → the line the map draws: consecutive sightings at the same camera
    collapse to one stop (with first/last time and how often), stops without a position are dropped
    (counted in `unplaced`), and each leg carries its bearing and travel time. */
export function pathStops(trail = []) {
  const stops = []
  let unplaced = 0
  trail.forEach((p) => {
    if (p.lat == null || p.lng == null) { unplaced += 1; return }
    const last = stops[stops.length - 1]
    if (last && last.camera_id === p.camera_id) {
      last.until = p.at; last.count += 1
      if (p.consistent === false) last.consistent = false
      return
    }
    stops.push({ ...p, until: p.at, count: 1 })
  })
  const legs = []
  for (let i = 1; i < stops.length; i += 1) {
    const a = stops[i - 1]; const b = stops[i]
    const secs = (new Date(b.at).getTime() - new Date(a.until || a.at).getTime()) / 1000
    legs.push({ from: a, to: b, bearing: bearingDeg(a.lat, a.lng, b.lat, b.lng), seconds: Number.isFinite(secs) ? secs : null, consistent: b.consistent !== false })
  }
  return { stops, legs, unplaced }
}

/** "4 min", "1 h 05 min", "40 s": travel time between two cameras. */
export function travelLabel(seconds) {
  if (seconds == null || seconds < 0) return ''
  if (seconds < 60) return `${Math.round(seconds)} s`
  const m = Math.round(seconds / 60)
  return m >= 60 ? `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')} min` : `${m} min`
}
