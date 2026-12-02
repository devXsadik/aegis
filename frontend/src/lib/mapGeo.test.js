import { describe, expect, it } from 'vitest'
import { bearingDeg, pathStops, travelLabel } from './mapGeo'

const at = (m) => `2026-12-02T10:${String(m).padStart(2, '0')}:00`

describe('bearingDeg', () => {
  it('points north, east, south and west', () => {
    expect(bearingDeg(23.80, 90.40, 23.81, 90.40)).toBeCloseTo(0, 0)
    expect(bearingDeg(23.80, 90.40, 23.80, 90.41)).toBeCloseTo(90, 0)
    expect(bearingDeg(23.81, 90.40, 23.80, 90.40)).toBeCloseTo(180, 0)
    expect(bearingDeg(23.80, 90.41, 23.80, 90.40)).toBeCloseTo(270, 0)
  })
})

describe('pathStops', () => {
  const A = { camera_id: 'a', label: 'Gate', lat: 23.80, lng: 90.40 }
  const B = { camera_id: 'b', label: 'Lobby', lat: 23.81, lng: 90.40 }

  it('joins repeated sightings at one camera into one stop and times each leg', () => {
    const { stops, legs } = pathStops([{ ...A, at: at(0) }, { ...A, at: at(2) }, { ...B, at: at(6) }])
    expect(stops.map((s) => [s.camera_id, s.count])).toEqual([['a', 2], ['b', 1]])
    expect(stops[0].until).toBe(at(2))
    expect(legs).toHaveLength(1)
    expect(legs[0].seconds).toBe(240)                 // left the gate at :02, lobby at :06
    expect(legs[0].bearing).toBeCloseTo(0, 0)          // heading north
  })

  it('skips cameras without a location and flags implausible legs', () => {
    const { stops, legs, unplaced } = pathStops([
      { ...A, at: at(0) }, { camera_id: 'x', label: 'Nowhere', lat: null, lng: null, at: at(1) },
      { ...B, at: at(1), consistent: false }])
    expect(unplaced).toBe(1)
    expect(stops).toHaveLength(2)
    expect(legs[0].consistent).toBe(false)
  })

  it('handles an empty trail', () => {
    expect(pathStops()).toEqual({ stops: [], legs: [], unplaced: 0 })
  })
})

describe('travelLabel', () => {
  it('reads like a person would say it', () => {
    expect(travelLabel(40)).toBe('40 s')
    expect(travelLabel(240)).toBe('4 min')
    expect(travelLabel(3900)).toBe('1 h 05 min')
    expect(travelLabel(null)).toBe('')
  })
})
