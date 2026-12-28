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

function monthDayTime(date: Date, locale: string): string {
  return date.toLocaleString(locale, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

/**
 * `Sep 16, 08:00` for the due time, and the collection time when it differs: the
 * clock alone on the same day, else the day as well. Times that differ only within
 * the due minute carry seconds.
 */
export function formatScheduleTimes(
  scheduledFor: string,
  collectedAt: string | null,
  locale = 'en-US',
): { scheduled: string; collected: string | null } {
  const due = utcDate(scheduledFor)
  if (Number.isNaN(due.getTime())) {
    return { scheduled: scheduledFor, collected: null }
  }
  const scheduled = monthDayTime(due, locale)
  const ran = collectedAt === null ? null : utcDate(collectedAt)
  const wholeSecond = (date: Date) => Math.trunc(date.getTime() / 1000)
  if (ran === null || Number.isNaN(ran.getTime()) || wholeSecond(ran) === wholeSecond(due)) {
    return { scheduled, collected: null }
  }
  // Within the due minute only the seconds can tell the two apart.
  if (monthDayTime(ran, locale) === scheduled) {
    return {
      scheduled,
      collected: ran.toLocaleTimeString('en-US', {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
      }),
    }
  }
  return {
    scheduled,
    collected:
      ran.toDateString() === due.toDateString()
        ? formatClock(ran.toISOString())
        : monthDayTime(ran, locale),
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
