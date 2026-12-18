import assert from 'node:assert/strict'
import { test } from 'node:test'

import { parseIsoDate, shiftBacklogDate, todayIso } from '../../static/dates.js'

test('date stepper moves one local day back and returns to today without a future date', () => {
  const today = '2026-12-18'
  assert.equal(shiftBacklogDate('', -1, today), '2026-12-17')
  assert.equal(shiftBacklogDate('2026-12-17', -1, today), '2026-12-16')
  assert.equal(shiftBacklogDate('2026-12-16', 1, today), '2026-12-17')
  assert.equal(shiftBacklogDate('2026-12-17', 1, today), '')
  assert.equal(shiftBacklogDate('2026-12-18', 1, today), '')
  assert.equal(shiftBacklogDate('not-a-date', -1, today), '2026-12-17')
})

test('date parsing validates real local calendar dates', () => {
  assert.equal(parseIsoDate('2026-02-30'), null)
  assert.equal(parseIsoDate('2026-12-18')?.getDate(), 18)
  assert.equal(todayIso(new Date(2026, 11, 18)), '2026-12-18')
})
