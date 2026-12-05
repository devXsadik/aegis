/* Aegis service worker: phone notifications for responders (backend/services/web_push.py).
   A push carries no data on purpose; on a push we ask our own API (with the signed-in
   session cookie) for this officer's alerts and show the newest one still to do. */
const API = '/api/v1/responder/alerts?hours=1'
const LABEL = {
  CRIMINAL_DETECTED: 'Watchlist match', WEAPON_DETECTED: 'Weapon', PERSON_TRACKED: 'Tracked subject',
  FALL_SUSPECTED: 'Possible fall', SUSPICIOUS_BEHAVIOR: 'Suspicious behaviour', FIRE_DETECTED: 'Fire or smoke',
  FIRE_SMOKE_DETECTED: 'Fire or smoke', ASSOCIATE_CRIMINAL: 'Criminal associate', FIGHT_SUSPECTED: 'Possible fight',
}

/* The photo as a data URL: the notification itself loads images without the session cookie. */
async function photo(url) {
  try {
    const r = await fetch(url, { credentials: 'include' })
    if (!r.ok) return undefined
    const bytes = new Uint8Array(await r.arrayBuffer())
    let bin = ''
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
    return `data:image/jpeg;base64,${btoa(bin)}`
  } catch { return undefined }
}

self.addEventListener('install', () => self.skipWaiting())
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()))

self.addEventListener('push', (event) => {
  event.waitUntil((async () => {
    let title = 'New alert'
    let body = 'Open Aegis to see it.'
    let tag = 'aegis-alert'
    let image, mapsUrl
    try {
      const r = await fetch(API, { credentials: 'include', cache: 'no-store' })
      if (r.ok) {
        const a = (await r.json()).alerts.find((x) => x.status !== 'resolved')
        if (a) {
          const what = LABEL[a.type] || a.type.replace(/_/g, ' ').toLowerCase()
          title = `${what}${a.person_name && a.person_name !== 'Unknown' ? `: ${a.person_name}` : ''}`
          body = `${a.camera}${a.location && a.location !== a.camera ? ` · ${a.location}` : ''} · ${a.severity}`
          tag = `aegis-alert-${a.id}`
          // The subject's photo (capture basket) and directions: an officer can act from the lock screen.
          if (a.capture_id) image = await photo(`/api/v1/captures/${a.capture_id}/image?w=480`)
          mapsUrl = a.maps_url || undefined
        }
      } else if (r.status === 401) {
        body = 'Sign in to Aegis to see it.'
      }
    } catch { /* offline: the generic notice still tells them to look */ }
    await self.registration.showNotification(title, {
      body, tag, image, renotify: true, requireInteraction: true, icon: '/logo-seal.svg', badge: '/favicon.svg',
      vibrate: [300, 120, 300, 120, 300], data: { url: '/#/respond', maps: mapsUrl },
      actions: mapsUrl ? [{ action: 'open', title: 'Open' }, { action: 'directions', title: 'Directions' }] : [],
    })
  })())
})

self.addEventListener('notificationclick', (event) => {
  event.notification.close()
  event.waitUntil((async () => {
    if (event.action === 'directions' && event.notification.data?.maps) {
      return self.clients.openWindow(event.notification.data.maps)
    }
    const url = event.notification.data?.url || '/#/respond'
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
    const tab = open.find((c) => new URL(c.url).origin === self.location.origin)
    if (tab) { await tab.focus(); return tab.navigate(url) }
    return self.clients.openWindow(url)
  })())
})
