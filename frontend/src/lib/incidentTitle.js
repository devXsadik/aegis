/* Incident titles are copied from the alert message, which is written for SMS: GPS twice, a Maps
   link, "(Camera: laptop)", the enrolment id, SHOUTING. The list shows those details in their own
   columns, so the title keeps only what happened and to whom. */

const ACRONYMS = /\b(GPS|ID|CCTV|ANPR|PTZ|FIR|SMS|DMP)\b/gi

function sentenceCase(s) {
  const lower = s.toLowerCase().replace(ACRONYMS, (m) => m.toUpperCase())
  return lower.charAt(0).toUpperCase() + lower.slice(1)
}

export function incidentTitle(inc) {
  let t = String(inc?.title || '').trim()
  if (!t) return String(inc?.incident_type || 'Incident').replace(/_/g, ' ').toLowerCase().replace(/^\w/, (c) => c.toUpperCase())
  t = t
    .replace(/\s*[—–-]\s*GPS:.*$/i, '')                 // "— GPS: 23.8, 90.4 | Map: https://…"
    .replace(/\s*\|\s*GPS:[^|]*/gi, '')                 // "| GPS: 23.8, 90.4"
    .replace(/\s*\|?\s*Map:\s*\S+/gi, '')               // "| Map: https://…"
    .replace(/https?:\/\/\S+/g, '')
    .replace(/\s*\(Camera:[^)]*\)/gi, '')               // "(Camera: laptop)"
    .replace(/\s*\((?:P|V)-[0-9A-F]{6,}\)/g, '')        // enrolment ids: shown on the detail page
  const loc = String(inc?.camera_location || '').trim()
  if (loc) t = t.replace(new RegExp(`\\s+at\\s+${loc.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`, 'i'), '')
  // "Suspicious: erratic_movement" → "Suspicious: erratic movement"
  t = t.replace(/\b([a-z]+(?:_[a-z]+)+)\b/g, (m) => m.replace(/_/g, ' '))
  // "WATCHLIST MATCH (unverified): Name" → "Watchlist match (unverified): Name"; names keep their case
  t = t.replace(/^[A-Z][A-Z0-9]+(?:\s+[A-Z0-9]+)*\b/, (m) => (m.length > 3 ? sentenceCase(m) : m))
  return t.replace(/\s{2,}/g, ' ').replace(/[\s|:—–-]+$/, '').trim() || String(inc?.title)
}
