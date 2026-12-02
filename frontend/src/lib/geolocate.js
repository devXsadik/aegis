/* This computer's own position from the browser (Wi-Fi / OS location services): tens of metres,
   far better than IP geolocation. The browser asks the user for permission the first time. */
export function browserPosition({ timeoutMs = 15000 } = {}) {
  return new Promise((resolve, reject) => {
    if (typeof navigator === 'undefined' || !navigator.geolocation) {
      reject(new Error('This browser cannot share its location'))
      return
    }
    navigator.geolocation.getCurrentPosition(
      (p) => resolve({ lat: p.coords.latitude, lng: p.coords.longitude, accuracy_m: Math.round(p.coords.accuracy) }),
      (e) => reject(new Error(e.code === 1 ? 'Location permission was denied' : 'The location could not be found')),
      { enableHighAccuracy: true, timeout: timeoutMs, maximumAge: 60000 },
    )
  })
}

/** Best position for a camera: a webcam on this computer → the browser's position (falls back to
 *  IP); anything else → IP geolocation on the server. Returns {camera, how, note}. */
export async function detectCameraLocation(cam, { locateCamera, isLocalDevice }) {
  if (isLocalDevice(cam)) {
    try {
      const pos = await browserPosition()
      return { camera: await locateCamera(cam.camera_id, pos), how: 'device' }
    } catch (e) {
      const camera = await locateCamera(cam.camera_id)
      return { camera, how: 'ip', note: `${e.message}; used the IP address instead (approximate)` }
    }
  }
  return { camera: await locateCamera(cam.camera_id), how: 'ip' }
}
