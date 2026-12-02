import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Card, Empty, Icons, Seg, Tag, timeAgo, SEVERITY_TONE, useConfirm } from '../components/ui'
import { OpsMap } from '../components/OpsMap'
import { FloorPlansCard } from '../components/FloorPlansCard'
import { PATH_COLORS, groupEvents, pathColors, pathStops, spreadCameras, travelLabel } from '../lib/mapGeo'
import { eventGroup, eventLabel, GROUPS } from '../lib/events'
import { parseTs } from '../lib/time'
import { geoLabel, isLocalDevice } from '../lib/cameras'
import { detectCameraLocation } from '../lib/geolocate'
import { can } from '../lib/permissions'
import { useToast } from '../components/Toast'
import { fetchMapCameras, fetchMapEvents, fetchMapPaths, fetchMapPolice, fetchCameraOfficerMap, locateCamera, fetchFloorPlans, updateCamera, updateFloorPlan } from '../services/api'

const RANGES = [
  { value: 1, label: '1h' },
  { value: 24, label: '24h' },
  { value: 168, label: '7d' },
]
const MAP_GROUPS = GROUPS.filter((g) => g.id !== 'all')

export function MapPage({ ctx }) {
  const { systemStatus, events: liveEvents, me, setPage, mapFocus } = ctx
  const { push: toast } = useToast()
  const [ask, confirmDialog] = useConfirm()
  const isAdmin = can(me?.role, 'camera.manage')

  const [cameras, setCameras] = useState([])
  const [events, setEvents] = useState([])
  const [officers, setOfficers] = useState({})
  const [loadError, setLoadError] = useState('')
  const [hours, setHours] = useState(24)
  const [groupsOn, setGroupsOn] = useState(() => new Set(MAP_GROUPS.map((g) => g.id).concat('other')))
  const [layers, setLayers] = useState({ alerts: true, heat: false, coverage: true, plans: true, paths: true, police: true })
  const [paths, setPaths] = useState([])
  const [police, setPolice] = useState({ stations: [], officers: [] })
  const [selectedPath, setSelectedPath] = useState(null)
  const [fitPath, setFitPath] = useState(null)
  const [plans, setPlans] = useState([])
  const [planEditId, setPlanEditId] = useState(null)
  const viewRef = useRef(null)
  const loadPlans = useCallback(() => fetchFloorPlans().then(setPlans).catch(() => {}), [])
  useEffect(() => { loadPlans() }, [loadPlans])
  const onPlanBounds = async (id, bounds) => {
    try { await updateFloorPlan(id, { bounds: bounds.map((p) => p.map((v) => Number(v.toFixed(7)))) }); loadPlans() }
    catch (e) { toast(e.message || 'Could not save the floor plan position', 'danger'); loadPlans() }
  }
  const [replay, setReplay] = useState(false)
  const [replayPct, setReplayPct] = useState(100)
  const [selectedCam, setSelectedCam] = useState(mapFocus?.cameraId || null)
  const [selectedGroup, setSelectedGroup] = useState(null)
  const [editId, setEditId] = useState(null)       // camera whose marker can be dragged
  const [placingId, setPlacingId] = useState(null) // camera waiting for a map click
  const [localFocus, setLocalFocus] = useState(null)
  const [seenFocus, setSeenFocus] = useState(mapFocus || null)
  const [loadedAt, setLoadedAt] = useState(() => Date.now())
  const [fitKick, setFitKick] = useState(0)
  const [search, setSearch] = useState('')
  const [covDraft, setCovDraft] = useState(null)   // {id, heading, fov, range_m} while editing

  const load = useCallback(() => {
    Promise.all([fetchMapCameras(), fetchMapEvents(hours), fetchCameraOfficerMap()])
      .then(([c, e, o]) => { setCameras(c); setEvents(e); setOfficers(o); setLoadError(''); setLoadedAt(Date.now()) })
      .catch((e) => setLoadError(e.message || 'Could not load map data'))
    fetchMapPaths(hours).then(setPaths).catch(() => setPaths([]))     // older APIs: no paths, map still works
    fetchMapPolice().then(setPolice).catch(() => setPolice({ stations: [], officers: [] }))
  }, [hours])

  useEffect(() => {
    load()
    const t = setInterval(load, 30000)
    return () => clearInterval(t)
  }, [load])
  // a new live alert arrived: refresh right away
  useEffect(() => { if (liveEvents?.length) load() }, [liveEvents?.length, load])
  // "View on map" / a critical alert while this page is open: adopt the new focus request during render
  if (mapFocus !== seenFocus) {
    setSeenFocus(mapFocus)
    if (mapFocus?.cameraId) { setSelectedCam(mapFocus.cameraId); setSelectedGroup(null) }
  }
  const focus = mapFocus && (!localFocus || (mapFocus.t || 0) >= (localFocus.t || 0)) ? mapFocus : localFocus
  const fitKey = fitKick * 1000 + cameras.length

  const liveIds = useMemo(() => new Set(Object.keys(systemStatus?.cameras || {})), [systemStatus])
  const statusOf = useCallback((c) => (liveIds.has(c.camera_id) ? 'live' : c.active ? 'idle' : 'off'), [liveIds])

  const located = useMemo(() => spreadCameras(cameras.filter((c) => c.lat != null && c.lng != null)), [cameras])
  const noGps = cameras.filter((c) => c.lat == null || c.lng == null)

  const visible = useMemo(() => {
    let list = events.filter((e) => groupsOn.has(eventGroup(e.event_type)))
    if (replay) {
      const cutoff = loadedAt - hours * 3600e3 + (replayPct / 100) * hours * 3600e3
      list = list.filter((e) => (parseTs(e.timestamp)?.getTime() ?? 0) <= cutoff)
    }
    return list
  }, [events, groupsOn, replay, replayPct, hours, loadedAt])
  const groups = useMemo(() => groupEvents(visible, located), [visible, located])
  const unlocated = visible.length - groups.reduce((n, g) => n + g.events.length, 0)

  const colorOf = useMemo(() => pathColors(paths), [paths])
  const path = paths.find((p) => p.id === selectedPath) || null
  const pathInfo = useMemo(() => (path ? pathStops(path.trail) : null), [path])
  const pickPath = (id) => {
    setSelectedPath(id); setSelectedCam(null); setSelectedGroup(null)
    setLayers((l) => ({ ...l, paths: true }))
    setFitPath({ id, t: Date.now() })
  }
  const cam = cameras.find((c) => c.camera_id === selectedCam) || null
  const camGroup = groups.find((g) => g.cameraId === selectedCam)
  const group = groups.find((g) => g.key === selectedGroup) || null

  const cov = covDraft && covDraft.id === cam?.camera_id
    ? covDraft
    : { id: cam?.camera_id, heading: cam?.heading ?? '', fov: cam?.fov ?? '', range_m: cam?.range_m ?? '' }
  const setCov = (next) => setCovDraft({ ...next, id: cam.camera_id })

  const focusOn = useCallback((lat, lng) => setLocalFocus({ lat, lng, t: Date.now() }), [])
  const pickCamera = (id) => {
    setSelectedCam(id); setSelectedGroup(null)
    const c = located.find((x) => x.camera_id === id)
    if (c) focusOn(c.plat, c.plng)
  }
  const pickGroup = (key) => {
    setSelectedGroup(key); setSelectedCam(null)
    const g = groups.find((x) => x.key === key)
    if (g) focusOn(g.lat, g.lng)
  }
  const pickOfficer = (o) => {
    setSelectedCam(null); setSelectedGroup(null)
    setLayers((l) => ({ ...l, police: true }))
    if (o.lat != null) focusOn(o.lat, o.lng)
  }

  const savePosition = async (c, lat, lng) => {
    try {
      await updateCamera(c.camera_id, { camera_id: c.camera_id, name: c.name, lat, lng })
      toast(`Location saved for ${c.name || c.camera_id}`, 'ok')
      setPlacingId(null); setEditId(null)
      load(); ctx.reloadCameras?.()
    } catch (e) {
      toast(e.message || 'Could not save location', 'danger')
    }
  }
  const onPlace = (lat, lng) => {
    if (!placingId) return
    const c = cameras.find((x) => x.camera_id === placingId)
    if (c) savePosition(c, Number(lat.toFixed(6)), Number(lng.toFixed(6)))
  }
  const onMove = async (id, lat, lng) => {
    const c = cameras.find((x) => x.camera_id === id)
    if (!c) return
    const ok = await ask({ title: 'Move camera', message: `Save the new location for ${c.name || id}? (${lat.toFixed(5)}, ${lng.toFixed(5)})`, confirmLabel: 'Save location' })
    if (ok) savePosition(c, Number(lat.toFixed(6)), Number(lng.toFixed(6)))
    else load()
  }
  const [locating, setLocating] = useState(false)
  const detectLocation = async (c) => {
    setLocating(true)
    try {
      const { camera, note } = await detectCameraLocation(c, { locateCamera, isLocalDevice })
      toast(`${c.name || c.camera_id}: ${geoLabel(camera).text}${note ? ` (${note})` : ''}`, note ? 'warn' : 'ok')
      load(); ctx.reloadCameras?.()
      if (camera.lat != null) focusOn(camera.lat, camera.lng)
    } catch (e) {
      toast(`Could not detect the location: ${e.message}`, 'danger')
    } finally {
      setLocating(false)
    }
  }
  const saveCoverage = async () => {
    const num = (v) => (v === '' || v == null ? null : Number(v))
    try {
      await updateCamera(cam.camera_id, { camera_id: cam.camera_id, name: cam.name, heading: num(cov.heading), fov: num(cov.fov), range_m: num(cov.range_m) })
      toast('Coverage saved', 'ok')
      load()
    } catch (e) {
      toast(e.message || 'Could not save coverage', 'danger')
    }
  }

  const toggleGroup = (id) => setGroupsOn((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n })
  const toggleLayer = (k) => setLayers((l) => ({ ...l, [k]: !l[k] }))
  const placedOfficers = police.officers.filter((o) => o.lat != null && o.lng != null)
  const camName = (id) => cameras.find((c) => c.camera_id === id)?.name || id
  const filteredCams = cameras.filter((c) => `${c.name} ${c.camera_id} ${c.location || ''}`.toLowerCase().includes(search.toLowerCase()))
  const counts = {
    live: cameras.filter((c) => statusOf(c) === 'live').length,
    off: cameras.filter((c) => statusOf(c) === 'off').length,
  }
  const officerLine = (id) => (officers[id] || []).map((o) => o.name).join(', ') || 'none assigned'

  return (
    <>
      {loadError && <div className="login-error" role="alert" style={{ marginBottom: 12 }}>{loadError} <button className="link-btn" onClick={load}>Retry</button></div>}
      <div className="ops-layout">
        <Card title="Operations map" sub={`${located.length} of ${cameras.length} cameras placed · ${counts.live} streaming · ${visible.length} alerts shown`}>
          <div className="ops-toolbar">
            <Seg options={RANGES} value={hours} onChange={setHours} />
            <div className="chip-row" role="group" aria-label="Alert types">
              {MAP_GROUPS.concat([{ id: 'other', label: 'Other' }]).map((g) => (
                <button key={g.id} type="button" className={`chip ${groupsOn.has(g.id) ? 'on' : ''}`} aria-pressed={groupsOn.has(g.id)} onClick={() => toggleGroup(g.id)}>{g.label}</button>
              ))}
            </div>
            <div className="chip-row" role="group" aria-label="Layers">
              <button type="button" className={`chip ${layers.alerts ? 'on' : ''}`} aria-pressed={layers.alerts} onClick={() => toggleLayer('alerts')}>Alerts</button>
              <button type="button" className={`chip ${layers.paths ? 'on' : ''}`} aria-pressed={layers.paths} onClick={() => toggleLayer('paths')}>Paths{paths.length ? ` (${paths.length})` : ''}</button>
              <button type="button" className={`chip ${layers.police ? 'on' : ''}`} aria-pressed={layers.police} onClick={() => toggleLayer('police')}>Police{placedOfficers.length ? ` (${placedOfficers.length})` : ''}</button>
              <button type="button" className={`chip ${layers.heat ? 'on' : ''}`} aria-pressed={layers.heat} onClick={() => toggleLayer('heat')}>Heat</button>
              <button type="button" className={`chip ${layers.coverage ? 'on' : ''}`} aria-pressed={layers.coverage} onClick={() => toggleLayer('coverage')}>Coverage</button>
              {plans.length > 0 && <button type="button" className={`chip ${layers.plans ? 'on' : ''}`} aria-pressed={layers.plans} onClick={() => toggleLayer('plans')}>Floor plans</button>}
              <button type="button" className={`chip ${replay ? 'on' : ''}`} aria-pressed={replay} onClick={() => { setReplay((r) => !r); setReplayPct(100) }}>Replay</button>
              <button type="button" className="chip" onClick={() => setFitKick((k) => k + 1)}>Fit all</button>
            </div>
          </div>
          {replay && (
            <label className="ops-replay">
              <span>Replay: alerts up to {replayPct}% of the last {hours === 168 ? '7 days' : `${hours}h`}</span>
              <input type="range" min={0} max={100} value={replayPct} onChange={(e) => setReplayPct(Number(e.target.value))} aria-label="Replay position" />
            </label>
          )}
          {placingId && <div className="ops-hint" role="status">Click the map to place <b>{cameras.find((c) => c.camera_id === placingId)?.name}</b>. <button className="link-btn" onClick={() => setPlacingId(null)}>Cancel</button></div>}
          {planEditId && <div className="ops-hint" role="status">Drag the square corners onto the building, or the round centre to move the plan. Each drag is saved. <button className="link-btn" onClick={() => setPlanEditId(null)}>Done</button></div>}
          {editId && <div className="ops-hint" role="status">Drag the highlighted camera marker to its real position. <button className="link-btn" onClick={() => setEditId(null)}>Done</button></div>}
          <OpsMap
            cameras={located} statusOf={statusOf} groups={groups} layers={layers}
            selectedId={selectedCam} focus={focus} editId={editId} placingId={placingId} fitKey={fitKey}
            onSelectCamera={pickCamera} onSelectGroup={pickGroup} onMoveCamera={onMove} onPlace={onPlace}
            plans={layers.plans ? plans : []} planEditId={planEditId} onPlanBounds={onPlanBounds} viewRef={viewRef}
            paths={paths} selectedPathId={selectedPath} onSelectPath={pickPath} fitPath={fitPath}
            police={layers.police ? { stations: police.stations, officers: placedOfficers } : null}
          />
          <div className="map-legend" style={{ marginTop: 10 }}>
            <span className="key"><span className="swatch" style={{ background: 'var(--ok)' }} /> Streaming</span>
            <span className="key"><span className="swatch" style={{ background: 'var(--warn)' }} /> Enabled, no signal</span>
            <span className="key"><span className="swatch" style={{ background: 'var(--text-3)' }} /> Off</span>
            <span className="key"><span className="swatch" style={{ background: 'var(--danger)' }} /> Alerts (number = count)</span>
            {layers.police && police.officers.length > 0 && (
              <span className="key"><span className="swatch" style={{ background: '#1e5bd8' }} /> Police officer (dashed line = assigned camera) · ★ station</span>
            )}
            {paths.length > 0 && (
              <span className="key">
                <span className="swatch swatch--line" style={{ background: PATH_COLORS.watchlist[0] }} /> Watchlist
                <span className="swatch swatch--line" style={{ background: PATH_COLORS.associate[0] }} /> Associate
                <span className="swatch swatch--line" style={{ background: PATH_COLORS.armed[0] }} /> Armed
                <span className="swatch swatch--line" style={{ background: PATH_COLORS.vehicle[0] }} /> Vehicle path (▲ direction, 1 2 3 order seen)
              </span>
            )}
          </div>
          {unlocated > 0 && <p className="muted" style={{ fontSize: 12 }}>{unlocated} alert(s) come from cameras without a location and are not drawn.</p>}
        </Card>

        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, minWidth: 0 }}>
          {path && pathInfo && (
            <Card title={path.label} sub={`${pathInfo.stops.length} camera stop(s) · ${path.status === 'active' ? 'being followed' : path.status}${path.verified ? ' · confirmed by an operator' : ' · unverified'}`}
              actions={<button type="button" className="icon-btn" aria-label="Close path" onClick={() => setSelectedPath(null)}><Icons.close /></button>}>
              <ol className="path-stops">
                {pathInfo.stops.map((st, j) => {
                  const leg = j > 0 ? pathInfo.legs[j - 1] : null
                  return (
                    <li key={`${st.camera_id}-${j}`}>
                      {leg && <span className={`path-leg ${leg.consistent ? '' : 'path-leg--bad'}`}>{travelLabel(leg.seconds)}{leg.consistent ? '' : ' · implausible'}</span>}
                      <button type="button" className="link-btn" onClick={() => pickCamera(st.camera_id)}><b>{j + 1}. {st.label}</b></button>
                      <span className="meta">{timeAgo(st.at)}{st.method ? ` · ${st.method}` : ''}{st.count > 1 ? ` · ${st.count}×` : ''}</span>
                    </li>
                  )
                })}
              </ol>
              {pathInfo.unplaced > 0 && <p className="muted" style={{ fontSize: 12 }}>{pathInfo.unplaced} sighting(s) at cameras without a location are not drawn.</p>}
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 8 }}>
                {path.incident_id && <button className="btn btn-sm btn-primary" onClick={() => setPage('incidents')}>Open incident</button>}
                <button className="btn btn-sm" onClick={() => setFitPath({ id: path.id, t: Date.now() })}>Zoom to path</button>
              </div>
            </Card>
          )}
          {(cam || group) && (
            <Card title={cam ? (cam.name || cam.camera_id) : `${group.name || 'Location'} · ${group.events.length} alert(s)`} sub={cam ? `${cam.location || 'no location name'}` : 'alerts at this point'}>
              {cam && (
                <div style={{ display: 'grid', gap: 8 }}>
                  <div className="row"><span>Status</span><Tag tone={{ live: 'ok', idle: 'warn', off: 'danger' }[statusOf(cam)]}>{{ live: 'Streaming', idle: 'Enabled, no signal', off: 'Off' }[statusOf(cam)]}</Tag></div>
                  <div className="row"><span>GPS</span><span className="mono">{cam.lat != null ? `${cam.lat.toFixed(5)}, ${cam.lng.toFixed(5)}` : 'not set'}</span></div>
                  <div className="row"><span>Position from</span><span className={`geo-${geoLabel(cam).tone}`}>{geoLabel(cam).text}</span></div>
                  <div className="row"><span>Officer</span><span>{officerLine(cam.camera_id)}</span></div>
                  <div className="row"><span>Alerts in range</span><span>{camGroup ? camGroup.events.length : 0}</span></div>
                  <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                    <button className="btn btn-sm btn-primary" onClick={() => setPage('live')}>View live</button>
                    {isAdmin && <button className="btn btn-sm" onClick={() => { setPlacingId(cam.camera_id); setEditId(null) }}>{cam.lat != null ? 'Move (click map)' : 'Set location'}</button>}
                    {isAdmin && cam.lat != null && <button className="btn btn-sm" onClick={() => { setEditId(cam.camera_id); setPlacingId(null) }}>Drag to adjust</button>}
                    {isAdmin && <button className="btn btn-sm" disabled={locating} onClick={() => detectLocation(cam)}>{locating ? 'Detecting…' : 'Detect location'}</button>}
                  </div>
                  {isAdmin && cam.lat != null && (
                    <fieldset className="ops-cov">
                      <legend>Coverage cone</legend>
                      <label>Heading°<input className="input" type="number" min={0} max={360} value={cov.heading} onChange={(e) => setCov({ ...cov, heading: e.target.value })} /></label>
                      <label>FOV°<input className="input" type="number" min={10} max={360} value={cov.fov} onChange={(e) => setCov({ ...cov, fov: e.target.value })} /></label>
                      <label>Range m<input className="input" type="number" min={5} max={500} value={cov.range_m} onChange={(e) => setCov({ ...cov, range_m: e.target.value })} /></label>
                      <button className="btn btn-sm" onClick={saveCoverage}>Save</button>
                    </fieldset>
                  )}
                </div>
              )}
              {group && group.events.slice(0, 10).map((ev) => (
                <div key={ev.alert_id} className="row">
                  <div>
                    <b>{eventLabel(ev.event_type)}</b>
                    <div className="meta">{ev.person_name ? `${ev.person_name} · ` : ''}{timeAgo(ev.timestamp)}{ev.acknowledged ? ' · acknowledged' : ''}</div>
                  </div>
                  <Tag tone={SEVERITY_TONE[ev.severity] || 'info'}>{ev.severity}</Tag>
                </div>
              ))}
              {group && <button className="btn btn-sm" style={{ marginTop: 8 }} onClick={() => setPage('alerts')}>Open in Alerts</button>}
            </Card>
          )}

          <Card title="Subject paths" sub={`each subject in the order cameras saw them · last ${hours === 168 ? '7 days' : `${hours}h`}`}>
            {paths.length === 0 && <Empty icon={Icons.eye}>Nobody followed across cameras in this window</Empty>}
            {paths.slice(0, 12).map((p) => {
              const { stops } = pathStops(p.trail)
              return (
                <button key={p.id} type="button" className={`row ops-camrow ${p.id === selectedPath ? 'on' : ''}`} onClick={() => pickPath(p.id)}>
                  <span style={{ textAlign: 'left', minWidth: 0 }}>
                    <b><span className="track-dot" style={{ background: colorOf[p.id] }} />{p.label}</b>
                    <span className="meta" style={{ display: 'block' }}>{stops.map((st) => st.label).join(' → ') || 'no camera location'} · {timeAgo(p.last_seen)}</span>
                  </span>
                  <Tag tone={p.status === 'active' ? 'danger' : 'muted'}>{p.status === 'active' ? 'Live' : p.status}</Tag>
                </button>
              )
            })}
          </Card>

          <Card title="Police" sub={`${police.officers.length} officer(s) · ${police.stations.length} station(s) · criminal and weapon alerts page the camera's officers`}>
            {police.officers.length === 0 && (
              <Empty icon={Icons.users}>No police officers yet. Run <code>make police</code> to add officers for the laptop camera.</Empty>
            )}
            {police.officers.map((o) => (
              <button key={o.id} type="button" className="row ops-camrow" onClick={() => pickOfficer(o)}>
                <span style={{ textAlign: 'left', minWidth: 0 }}>
                  <b>{o.rank ? `${o.rank} ` : ''}{o.name}</b>
                  <span className="meta" style={{ display: 'block' }}>
                    {o.station || 'no station'} · {o.cameras.length ? `covers ${o.cameras.map((id) => camName(id)).join(', ')}` : 'no camera assigned'}
                    {o.location_source === 'station' ? ' · at station (no recent GPS)' : o.location_source ? '' : ' · no position'}
                  </span>
                </span>
                <Tag tone={{ available: 'ok', on_duty: 'info', busy: 'warn' }[o.duty_status] || 'muted'}>{String(o.duty_status).replace('_', ' ')}</Tag>
              </button>
            ))}
          </Card>

          <Card title="Cameras" sub={`${counts.off} off · ${noGps.length} without location`}>
            <input className="input" placeholder="Search cameras" aria-label="Search cameras" value={search} onChange={(e) => setSearch(e.target.value)} style={{ marginBottom: 8 }} />
            {cameras.length === 0 && <Empty icon={Icons.camera}>No cameras registered</Empty>}
            <div className="ops-camlist">
              {filteredCams.map((c) => (
                <button key={c.camera_id} type="button" className={`row ops-camrow ${c.camera_id === selectedCam ? 'on' : ''}`} onClick={() => (c.lat != null ? pickCamera(c.camera_id) : setSelectedCam(c.camera_id))}>
                  <span style={{ textAlign: 'left' }}>
                    <b>{c.name || c.camera_id}</b>
                    <span className="meta" style={{ display: 'block' }}>{c.lat != null ? `${c.lat.toFixed(4)}, ${c.lng.toFixed(4)}` : 'No location set'} · {officerLine(c.camera_id)}</span>
                  </span>
                  <Tag tone={{ live: 'ok', idle: 'warn', off: 'muted' }[statusOf(c)]}>{{ live: 'Live', idle: 'No video', off: 'Paused' }[statusOf(c)]}</Tag>
                </button>
              ))}
            </div>
          </Card>

          {isAdmin && (
            <FloorPlansCard plans={plans} editId={planEditId} setEditId={(id) => { setPlanEditId(id); if (id) setLayers((l) => ({ ...l, plans: true })) }}
              viewRef={viewRef} reload={loadPlans} toast={toast} />
          )}

          <Card title="Latest alerts" sub={`last ${hours === 168 ? '7 days' : `${hours}h`}`}>
            {visible.length === 0 && <Empty icon={Icons.eye}>No alerts in this window</Empty>}
            {visible.slice(0, 8).map((ev) => (
              <button key={ev.alert_id} type="button" className="row ops-camrow" onClick={() => {
                const g = groups.find((x) => x.events.some((e) => e.alert_id === ev.alert_id))
                if (g) pickGroup(g.key)
              }}>
                <span style={{ textAlign: 'left' }}>
                  <b>{eventLabel(ev.event_type)}</b>
                  <span className="meta" style={{ display: 'block' }}>{ev.camera_name || ev.camera_id} · {timeAgo(ev.timestamp)}</span>
                </span>
                <Tag tone={SEVERITY_TONE[ev.severity] || 'info'}>{ev.severity}</Tag>
              </button>
            ))}
          </Card>
        </div>
      </div>
      {confirmDialog}
    </>
  )
}
