/** `Oct 1, 2026 · 20:04` for a digest timestamp, or an empty string when unparsable. */
export function formatDigestWhen(iso: string, locale = 'en-US'): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) {
    return ''
  }
  const day = date.toLocaleDateString(locale, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  })
  const time = date.toLocaleTimeString(locale, {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
  return `${day} · ${time}`
}

/** Server timestamps without an offset are UTC. */
function utcDate(iso: string): Date {
  return new Date(/(Z|[+-]\d{2}:?\d{2})$/.test(iso) ? iso : `${iso}Z`)
}

/** A zone the platform can format in, or undefined so the browser's own zone is used. */
function usableZone(zone: string | null | undefined): string | undefined {
  if (!zone) {
    return undefined
  }
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: zone })
    return zone
  } catch {
    return undefined
  }
}

function monthDayTime(date: Date, locale: string, zone?: string): string {
  return date.toLocaleString(locale, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
    timeZone: zone,
  })
}

/** The short name of the zone at this instant, such as `GMT+8`. */
function zoneName(date: Date, locale: string, zone: string): string {
  const part = new Intl.DateTimeFormat(locale, { timeZone: zone, timeZoneName: 'short' })
    .formatToParts(date)
    .find((item) => item.type === 'timeZoneName')
  return part?.value ?? zone
}

/** The calendar day in a zone, so two instants compare by the day they fall on there. */
function dayKey(date: Date, zone?: string): string {
  return date.toLocaleDateString('en-CA', { timeZone: zone })
}

/** The clock time in a zone, with seconds when they are needed to tell two times apart. */
function clock(date: Date, zone: string | undefined, seconds: boolean): string {
  return date.toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    second: seconds ? '2-digit' : undefined,
    hourCycle: 'h23',
    timeZone: zone,
  })
}

/**
 * `Sep 16, 08:00 GMT+8` for the due time, and the collection time when it differs:
 * the clock alone on the same day, else the day as well. Both are shown in the
 * schedule's zone when it is known, else in the browser's. Times that differ only
 * within the due minute carry seconds.
 */
export function formatScheduleTimes(
  scheduledFor: string,
  collectedAt: string | null,
  locale = 'en-US',
  zone?: string | null,
): { scheduled: string; collected: string | null } {
  const due = utcDate(scheduledFor)
  if (Number.isNaN(due.getTime())) {
    return { scheduled: scheduledFor, collected: null }
  }
  const tz = usableZone(zone)
  const dueText = monthDayTime(due, locale, tz)
  const scheduled = tz === undefined ? dueText : `${dueText} ${zoneName(due, locale, tz)}`
  const ran = collectedAt === null ? null : utcDate(collectedAt)
  const wholeSecond = (date: Date) => Math.trunc(date.getTime() / 1000)
  if (ran === null || Number.isNaN(ran.getTime()) || wholeSecond(ran) === wholeSecond(due)) {
    return { scheduled, collected: null }
  }
  // Within the due minute only the seconds can tell the two apart.
  if (monthDayTime(ran, locale, tz) === dueText) {
    return { scheduled, collected: clock(ran, tz, true) }
  }
  return {
    scheduled,
    collected:
      dayKey(ran, tz) === dayKey(due, tz)
        ? clock(ran, tz, false)
        : monthDayTime(ran, locale, tz),
  }
}

/** `20:04` clock label for a message timestamp, or an empty string. */
export function formatClock(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) {
    return ''
  }
  return date.toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}
