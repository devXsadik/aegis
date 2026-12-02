import { describe, expect, it } from 'vitest'
import { incidentTitle } from './incidentTitle'

describe('incidentTitle', () => {
  it('drops GPS, map links, camera and enrolment id from an SMS-style alert message', () => {
    const inc = {
      camera_location: 'Local',
      title: 'WATCHLIST MATCH (unverified): Hanjala Habib Sadik (P-961846FC) at Local (Camera: laptop) — GPS: 23.81030, 90.41250 | Map: https://www.google.com/maps?q=23.8103,90.4125 | GPS: 23.81030, 90.41250',
    }
    expect(incidentTitle(inc)).toBe('Watchlist match (unverified): Hanjala Habib Sadik')
  })

  it('reads snake_case reasons as words and keeps the location when it is not the camera', () => {
    expect(incidentTitle({ camera_location: 'Local', title: 'Suspicious: erratic_movement at Local | GPS: 23.81030, 90.41250' }))
      .toBe('Suspicious: erratic movement')
    expect(incidentTitle({ camera_location: 'Gate', title: 'WEAPON DETECTED: blade (churi) (in hand) at Lobby' }))
      .toBe('Weapon detected: blade (churi) (in hand) at Lobby')
  })

  it('falls back to the type for an empty title and leaves a plain title alone', () => {
    expect(incidentTitle({ incident_type: 'FALL_SUSPECTED' })).toBe('Fall suspected')
    expect(incidentTitle({ title: 'Robbery reported at Gulshan-2 market' })).toBe('Robbery reported at Gulshan-2 market')
  })
})
