import { useEffect, useRef, useState } from 'react'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'
import { fovPolygon, pathColors, pathStops, travelLabel } from '../lib/mapGeo'
import { floorPlanImageUrl } from '../services/api'

// Self-hosted tiles can be set at build time: VITE_MAP_TILES=https://tiles.example/{z}/{x}/{y}.png
const TILE_URL = import.meta.env.VITE_MAP_TILES || 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
const SEV_COLOR = { critical: '#e5534b', high: '#f0935a', medium: '#d9a531', low: '#7d9475', info: '#7d9475' }

const camIcon = (status, selected) => L.divIcon({
  className: '',
  html: `<div class="ops-cam ops-cam--${status}${selected ? ' ops-cam--sel' : ''}"></div>`,
  iconSize: [22, 22], iconAnchor: [11, 11],
})

const esc = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]))
const clock = (ts) => { const d = new Date(/Z|[+-]\d\d:?\d\d$/.test(ts || '') ? ts : `${ts}Z`); return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) }

// Stop pins sit up-left of the camera point, so the alert-count badge on the camera stays visible.
const stopIcon = (n, color, { first, last, live }) => L.divIcon({
  className: '',
  html: `<div class="ops-stop${first ? ' ops-stop--first' : ''}${last ? ' ops-stop--last' : ''}${live ? ' ops-stop--live' : ''}" style="--c:${color}">${n}</div>`,
  iconSize: [24, 24], iconAnchor: [30, 30],
})

const arrowIcon = (bearing, color) => L.divIcon({
  className: '',
  html: `<div class="ops-arrow" style="--c:${color};transform:rotate(${bearing.toFixed(0)}deg)">▲</div>`,
  iconSize: [18, 18], iconAnchor: [9, 9],
})

const alertIcon = (g, fresh) => L.divIcon({
  className: '',
  html: `<div class="ops-alert${fresh ? ' ops-alert--pulse' : ''}" style="--c:${SEV_COLOR[g.severity] || SEV_COLOR.low}">${g.events.length}</div>`,
  iconSize: [30, 30], iconAnchor: [15, 15],
})

const DUTY_COLOR = { available: '#22a06b', on_duty: '#1e5bd8', busy: '#d9822b', off_duty: '#7a7f87' }
const initials = (name) => String(name || '?').split(/\s+/).map((w) => w[0]).join('').slice(0, 2).toUpperCase()

const officerIcon = (o) => L.divIcon({
  className: 'officer-pin',
  html: `<span style="background:${DUTY_COLOR[o.duty_status] || DUTY_COLOR.off_duty}">${esc(initials(o.name))}</span>`,
  iconSize: [26, 26], iconAnchor: [13, 13],
})

const stationIcon = L.divIcon({ className: '', html: '<div class="ops-station">★</div>', iconSize: [24, 24], iconAnchor: [12, 12] })

export function OpsMap({
  cameras, statusOf, groups, layers, selectedId, focus, editId, placingId,
  onSelectCamera, onSelectGroup, onMoveCamera, onPlace, fitKey,
  plans = [], planEditId = null, onPlanBounds, viewRef,
  paths = [], selectedPathId = null, onSelectPath, fitPath = null,
  police = null,
}) {
  const hostRef = useRef(null)
  const mapRef = useRef(null)
  const layerRef = useRef({ cams: null, alerts: null, heat: null, fov: null, plans: null, planEdit: null, paths: null, police: null })
  const cbRef = useRef({})
  const tiles = useRef({ ok: 0, err: 0 })
  const [offline, setOffline] = useState(false)

  useEffect(() => { cbRef.current = { onSelectCamera, onSelectGroup, onMoveCamera, onPlace, onPlanBounds, onSelectPath } })

  // create the map once
  useEffect(() => {
    const map = L.map(hostRef.current, { zoomControl: true, attributionControl: true }).setView([23.8103, 90.4125], 13)
    const tl = L.tileLayer(TILE_URL, { maxZoom: 19, attribution: '© OpenStreetMap contributors' }).addTo(map)
    tl.on('tileload', () => { tiles.current.ok += 1; setOffline(false) })
    tl.on('tileerror', () => { tiles.current.err += 1; if (tiles.current.ok === 0 && tiles.current.err >= 3) setOffline(true) })
    const lr = layerRef.current
    lr.plans = L.layerGroup().addTo(map)          // under everything else: plans are the backdrop
    lr.planEdit = L.layerGroup().addTo(map)
    lr.heat = L.layerGroup().addTo(map)
    lr.fov = L.layerGroup().addTo(map)
    lr.paths = L.layerGroup().addTo(map)          // lines under the camera markers, stops above them
    lr.police = L.layerGroup().addTo(map)
    lr.cams = L.layerGroup().addTo(map)
    lr.alerts = L.layerGroup().addTo(map)
    map.on('click', (e) => cbRef.current.onPlace?.(e.latlng.lat, e.latlng.lng))
    mapRef.current = map
    if (viewRef) viewRef.current = { bounds: () => map.getBounds() }
    return () => { map.remove(); mapRef.current = null }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // floor plans; the one being adjusted gets corner handles (stretch) and a centre handle (move)
  useEffect(() => {
    const lr = layerRef.current
    lr.plans.clearLayers(); lr.planEdit.clearLayers()
    plans.forEach((p) => {
      const overlay = L.imageOverlay(floorPlanImageUrl(p), p.bounds, { opacity: p.opacity, interactive: false, className: 'floor-plan' }).addTo(lr.plans)
      if (p.id !== planEditId) return
      let [[s, w], [n, e]] = p.bounds
      const handle = (cls) => L.divIcon({ className: `plan-handle ${cls}`, iconSize: [16, 16] })
      const sw = L.marker([s, w], { draggable: true, icon: handle('corner'), zIndexOffset: 900 })
      const ne = L.marker([n, e], { draggable: true, icon: handle('corner'), zIndexOffset: 900 })
      const mid = L.marker([(s + n) / 2, (w + e) / 2], { draggable: true, icon: handle('move'), zIndexOffset: 900 })
      const outline = L.rectangle(p.bounds, { color: '#3b82f6', weight: 1.5, dashArray: '4 4', fill: false, interactive: false })
      const apply = () => {
        const b = [[Math.min(s, n), Math.min(w, e)], [Math.max(s, n), Math.max(w, e)]]
        overlay.setBounds(L.latLngBounds(b)); outline.setBounds(b)
        return b
      }
      sw.on('drag', () => { ({ lat: s, lng: w } = sw.getLatLng()); mid.setLatLng([(s + n) / 2, (w + e) / 2]); apply() })
      ne.on('drag', () => { ({ lat: n, lng: e } = ne.getLatLng()); mid.setLatLng([(s + n) / 2, (w + e) / 2]); apply() })
      mid.on('drag', () => {
        const c = mid.getLatLng(); const dy = c.lat - (s + n) / 2; const dx = c.lng - (w + e) / 2
        s += dy; n += dy; w += dx; e += dx
        sw.setLatLng([s, w]); ne.setLatLng([n, e]); apply()
      })
      const done = () => cbRef.current.onPlanBounds?.(p.id, apply())
      ;[sw, ne, mid].forEach((m) => { m.on('dragend', done); m.addTo(lr.planEdit) })
      outline.addTo(lr.planEdit)
    })
  }, [plans, planEditId])

  // cameras + coverage cones
  useEffect(() => {
    const lr = layerRef.current
    lr.cams.clearLayers(); lr.fov.clearLayers()
    cameras.forEach((c) => {
      const status = statusOf(c)
      const m = L.marker([c.plat, c.plng], { icon: camIcon(status, c.camera_id === selectedId), draggable: c.camera_id === editId, zIndexOffset: 100 })
      m.bindTooltip(c.name || c.camera_id, { direction: 'top', offset: [0, -10] })
      m.on('click', () => cbRef.current.onSelectCamera?.(c.camera_id))
      m.on('dragend', () => { const p = m.getLatLng(); cbRef.current.onMoveCamera?.(c.camera_id, p.lat, p.lng) })
      m.addTo(lr.cams)
      if (layers.coverage && c.heading != null) {
        L.polygon(fovPolygon(c), { color: '#22c55e', weight: 1, fillOpacity: 0.12, interactive: false }).addTo(lr.fov)
      }
    })
  }, [cameras, statusOf, selectedId, editId, layers.coverage])

  // subjects followed from camera to camera: a line per subject, an arrow per leg (direction of
  // travel), a numbered pin per camera in the order they were seen there
  useEffect(() => {
    const lr = layerRef.current
    lr.paths.clearLayers()
    if (!layers.paths) return
    const fresh = (ts) => Date.now() - new Date(/Z|[+-]\d\d:?\d\d$/.test(ts || '') ? ts : `${ts}Z`).getTime() < 5 * 60 * 1000
    const colors = pathColors(paths)
    paths.forEach((p) => {
      const color = colors[p.id]
      const { stops, legs } = pathStops(p.trail)
      if (!stops.length) return
      const sel = p.id === selectedPathId
      const dim = selectedPathId != null && !sel
      const pick = () => cbRef.current.onSelectPath?.(p.id)
      legs.forEach((leg) => {
        const line = L.polyline([[leg.from.lat, leg.from.lng], [leg.to.lat, leg.to.lng]], {
          color, weight: sel ? 6 : 4, opacity: dim ? 0.3 : 0.9,
          dashArray: p.status !== 'active' || !leg.consistent ? '8 8' : null,
          className: p.status === 'active' && fresh(leg.to.at) ? 'ops-path--live' : '',
        })
        line.bindTooltip(`<b>${esc(p.label)}</b><br>${esc(leg.from.label)} → ${esc(leg.to.label)}`
          + `${leg.seconds != null ? ` · ${travelLabel(leg.seconds)}` : ''}${leg.consistent ? '' : '<br>⚠ travel time implausible (two different people?)'}`, { sticky: true })
        line.on('click', pick).addTo(lr.paths)
        const t = 0.6
        L.marker([leg.from.lat + (leg.to.lat - leg.from.lat) * t, leg.from.lng + (leg.to.lng - leg.from.lng) * t],
          { icon: arrowIcon(leg.bearing, color), interactive: false, opacity: dim ? 0.3 : 1, zIndexOffset: 300 }).addTo(lr.paths)
      })
      stops.forEach((st, j) => {
        const last = j === stops.length - 1
        L.marker([st.lat, st.lng], {
          icon: stopIcon(j + 1, color, { first: j === 0, last, live: last && p.status === 'active' && fresh(st.until) }),
          zIndexOffset: 600 + (sel ? 100 : 0), opacity: dim ? 0.4 : 1,
        })
          .bindTooltip(`<b>${esc(p.label)}</b> · stop ${j + 1}<br>${esc(st.label)} · ${clock(st.at)}${st.until && st.until !== st.at ? `–${clock(st.until)}` : ''}`
            + `${st.method ? `<br>by ${esc(st.method)}` : ''}${st.count > 1 ? ` · seen ${st.count}×` : ''}`, { direction: 'top', offset: [0, -10] })
          .on('click', pick)
          .addTo(lr.paths)
      })
    })
  }, [paths, layers.paths, selectedPathId])

  // police: stations (★), officers coloured by duty status, a dashed line to each camera they cover
  useEffect(() => {
    const lr = layerRef.current
    lr.police.clearLayers()
    if (!police) return
    const camPos = new Map(cameras.map((c) => [c.camera_id, c]))
    police.stations.forEach((s) => {
      L.marker([s.lat, s.lng], { icon: stationIcon, zIndexOffset: 50 })
        .bindTooltip(`<b>${esc(s.name)}</b>${s.name_bn ? `<br>${esc(s.name_bn)}` : ''}`, { direction: 'top', offset: [0, -10] })
        .addTo(lr.police)
    })
    police.officers.forEach((o) => {
      const color = DUTY_COLOR[o.duty_status] || DUTY_COLOR.off_duty
      o.cameras.forEach((id) => {
        const c = camPos.get(id)
        if (!c) return
        L.polyline([[o.lat, o.lng], [c.plat, c.plng]], { color, weight: 2, opacity: 0.8, dashArray: '5 6', interactive: false }).addTo(lr.police)
      })
      const where = o.location_source === 'gps' ? `GPS ${o.seen ? clock(o.seen) : ''}` : 'at station (no recent GPS)'
      const covers = o.cameras.map((id) => camPos.get(id)?.name || id).join(', ')
      L.marker([o.lat, o.lng], { icon: officerIcon(o), zIndexOffset: 400 })
        .bindTooltip(`<b>${esc(o.rank ? `${o.rank} ` : '')}${esc(o.name)}</b>${o.badge_no ? ` · ${esc(o.badge_no)}` : ''}`
          + `<br>${esc(String(o.duty_status).replace('_', ' '))} · ${esc(where)}`
          + `${o.station ? `<br>${esc(o.station)}` : ''}${covers ? `<br>Covers: ${esc(covers)}` : ''}`, { direction: 'top', offset: [0, -12] })
        .addTo(lr.police)
    })
  }, [police, cameras])

  // zoom to a subject's whole path when it is picked in the list
  useEffect(() => {
    const map = mapRef.current
    const p = fitPath && paths.find((x) => x.id === fitPath.id)
    if (!map || !p) return
    const pts = pathStops(p.trail).stops.map((s) => [s.lat, s.lng])
    if (pts.length === 1) map.flyTo(pts[0], 17, { duration: 0.8 })
    else if (pts.length > 1) map.flyToBounds(pts, { padding: [60, 60], maxZoom: 17, duration: 0.8 })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fitPath])

  // alerts + heat
  useEffect(() => {
    const lr = layerRef.current
    lr.alerts.clearLayers(); lr.heat.clearLayers()
    groups.forEach((g) => {
      if (layers.heat) {
        L.circle([g.lat, g.lng], { radius: 25 + 18 * g.events.length, color: SEV_COLOR[g.severity], weight: 0, fillOpacity: 0.22, interactive: false }).addTo(lr.heat)
      }
      if (layers.alerts) {
        const newest = Math.max(...g.events.map((e) => new Date(/Z|[+-]\d\d:?\d\d$/.test(e.timestamp) ? e.timestamp : `${e.timestamp}Z`).getTime()))
        const fresh = Date.now() - newest < 5 * 60 * 1000 && g.events.some((e) => !e.acknowledged && e.severity === 'critical')
        L.marker([g.lat, g.lng], { icon: alertIcon(g, fresh), zIndexOffset: 500 })
          .on('click', () => cbRef.current.onSelectGroup?.(g.key))
          .addTo(lr.alerts)
      }
    })
  }, [groups, layers.alerts, layers.heat])

  // fit everything when asked
  useEffect(() => {
    const map = mapRef.current
    if (!map) return
    const pts = [...cameras.map((c) => [c.plat, c.plng]), ...groups.map((g) => [g.lat, g.lng])]
    if (pts.length === 1) map.setView(pts[0], 16)
    else if (pts.length > 1) map.fitBounds(pts, { padding: [40, 40], maxZoom: 17 })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fitKey])

  // fly to a requested camera / alert
  useEffect(() => {
    const map = mapRef.current
    if (map && focus?.lat != null && focus?.lng != null) map.flyTo([focus.lat, focus.lng], 17, { duration: 0.8 })
  }, [focus])

  // placing mode: crosshair cursor
  useEffect(() => {
    if (hostRef.current) hostRef.current.style.cursor = placingId ? 'crosshair' : ''
  }, [placingId])

  return (
    <div className="ops-map-wrap">
      <div ref={hostRef} className={`ops-map ${offline ? 'ops-map--offline' : ''}`} role="application" aria-label="Operations map" />
      {offline && (
        <div className="ops-map-note">Map tiles are unavailable (offline). Camera and alert markers still work.</div>
      )}
    </div>
  )
}
