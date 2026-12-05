/* Command map → Find by clothing: alert subjects seen on any camera wearing these colours.
   Searches the capture basket's stills of red-alert subjects only (never live video); every search is
   audit-logged. Colours shift with light, so a hit is a lead to look at, not an identification. */
import { useState } from 'react'
import { Card, Icons, timeAgo } from './ui'
import { EmptyState, ErrorState } from './ds'
import { captureImageUrl, searchCapturesByClothing } from '../services/api'

// The names utils/face_attributes.py gives a colour.
const CLOTH_COLOURS = ['black', 'white', 'grey', 'red', 'brown', 'orange', 'yellow', 'green', 'teal', 'blue', 'purple', 'pink']

function Pick({ label, value, onChange }) {
  return (
    <label className="field">
      <span>{label}</span>
      <select className="input" value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Any</option>
        {CLOTH_COLOURS.map((c) => <option key={c} value={c}>{c}</option>)}
      </select>
    </label>
  )
}

export function ClothingFinder({ onResults, onPick }) {
  const [upper, setUpper] = useState('')
  const [lower, setLower] = useState('')
  const [hours, setHours] = useState(24)
  const [res, setRes] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const search = async (e) => {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      const r = await searchCapturesByClothing(upper, lower, hours)
      setRes(r.results)
      onResults?.(r.results)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }
  const clear = () => { setRes(null); onResults?.([]) }

  return (
    <Card title="Find by clothing" sub="Alert subjects on any camera" flush
      actions={res && <button type="button" className="btn btn-sm" onClick={clear}>Clear</button>}>
      <form className="cf-form" onSubmit={search}>
        <Pick label="Top" value={upper} onChange={setUpper} />
        <Pick label="Bottom" value={lower} onChange={setLower} />
        <label className="field">
          <span>Within</span>
          <select className="input" value={hours} onChange={(e) => setHours(Number(e.target.value))}>
            <option value={1}>1 hour</option><option value={6}>6 hours</option>
            <option value={24}>24 hours</option><option value={168}>7 days</option>
          </select>
        </label>
        <button type="submit" className="btn btn-primary btn-sm" disabled={busy || (!upper && !lower)}>
          <Icons.search /> {busy ? 'Searching…' : 'Search'}
        </button>
      </form>
      {error && <ErrorState compact message={error} />}
      {res && res.length === 0 && (
        <EmptyState compact icon={Icons.search} title="Nobody found">
          Only people who raised a red alert are searched. Colours change with light: try a neighbouring colour.
        </EmptyState>
      )}
      {res && res.length > 0 && (
        <>
          <p className="meta cf-note">{res.length} sighting{res.length === 1 ? '' : 's'} · a lead, not an identification: compare the photos.</p>
          <ul className="cf-list">
            {res.map((c) => (
              <li key={c.id}>
                <button type="button" className="cf-item" onClick={() => onPick?.(c)}
                  aria-label={`Show ${c.camera_name || c.camera_id} on the map`}>
                  <img src={captureImageUrl(c.id, 96)} alt="" loading="lazy" />
                  <span>
                    <b>{c.subject?.name || c.person_name || 'Unknown person'}</b>
                    <span className="meta">{c.camera_name || c.camera_location || c.camera_id} · {timeAgo(c.timestamp)}</span>
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
    </Card>
  )
}
