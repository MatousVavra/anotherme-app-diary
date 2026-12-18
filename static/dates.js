/* Local calendar-day helpers for Diary's capture date stepper. Pure functions only. */
"use strict";

export function pad(value) {
  return String(value).padStart(2, "0");
}

export function todayIso(now = new Date()) {
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

export function localDayKey(date) {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export function parseIsoDate(value) {
  const parts = String(value || "").split("-");
  if (parts.length !== 3) return null;
  const [year, month, day] = parts.map(Number);
  if (!Number.isInteger(year) || !Number.isInteger(month) || !Number.isInteger(day)) return null;
  const date = new Date(year, month - 1, day);
  if (
    date.getFullYear() !== year ||
    date.getMonth() !== month - 1 ||
    date.getDate() !== day
  ) {
    return null;
  }
  return date;
}

export function formatEntryDate(isoDate, locale = undefined) {
  const date = parseIsoDate(isoDate);
  if (!date) return "";
  return date.toLocaleDateString(locale, {
    weekday: "short",
    month: "short",
    day: "numeric",
  });
}

export function shiftBacklogDate(selectedDate, delta, today = todayIso()) {
  const todayDate = parseIsoDate(today);
  if (!todayDate) return "";
  const base = parseIsoDate(selectedDate) || todayDate;
  const candidate = new Date(base.getFullYear(), base.getMonth(), base.getDate() + delta);
  // A future entry is not a backdate: next from yesterday lands back on Today.
  if (candidate.getTime() >= todayDate.getTime()) return "";
  return localDayKey(candidate);
}
