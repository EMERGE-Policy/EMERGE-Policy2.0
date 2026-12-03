// How numbers, times and names read on the page.

export function duration(seconds: number): string {
  if (!isFinite(seconds) || seconds < 0) return '—'
  if (seconds < 10) return `${seconds.toFixed(1)}s`
  if (seconds < 60) return `${Math.round(seconds)}s`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ${Math.round(seconds % 60)}s`
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`
}

export function tokens(count: number): string {
  if (count < 1000) return `${count}`
  if (count < 1_000_000) return `${(count / 1000).toFixed(count < 10_000 ? 1 : 0)}k`
  return `${(count / 1_000_000).toFixed(2)}M`
}

export function bytes(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  if (size < 1024 ** 3) return `${(size / 1024 / 1024).toFixed(1)} MB`
  return `${(size / 1024 ** 3).toFixed(2)} GB`
}

export function ago(seconds: number, now: number): string {
  const elapsed = now - seconds
  if (elapsed < 60) return 'just now'
  if (elapsed < 3600) return `${Math.floor(elapsed / 60)} min ago`
  if (elapsed < 86400) return `${Math.floor(elapsed / 3600)} h ago`
  const date = new Date(seconds * 1000)
  return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

// A time from a start, as a clock reads it: "8:04", "1:06:08".
export function sinceStart(seconds: number): string {
  const total = Math.max(0, Math.round(seconds))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const rest = String(total % 60).padStart(2, '0')
  return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`
}

export function clock(seconds: number | null | undefined): string {
  if (!seconds) return ''
  return new Date(seconds * 1000).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

export function shortId(id: string | null | undefined, length = 8): string {
  return id ? id.slice(0, length) : ''
}

// A launch as its environment names its scene (`RobotChoice` from /api/robots: the group, e.g. a task, and the scene,
// e.g. a layout): the first scene whose configuration has every value the launch gives (a launch recorded by an
// older driver gives fewer). Without one, the launch's own configuration.
export function launchText(
  launch: { driver: string; config: Record<string, unknown> } | null | undefined,
  robots: { driver: string; scenes: { group: string; name: string; config: Record<string, unknown> }[] }[] = [],
): string {
  if (!launch) return 'no robot'
  const given = Object.entries(launch.config)
  const scene = robots
    .find((robot) => robot.driver === launch.driver)
    ?.scenes.find((item) => given.every(([key, value]) => item.config[key] === value))
  const parts = scene ? [scene.group, scene.name] : given.map(([key, value]) => `${key} ${value}`)
  return [launch.driver, ...parts].join(' · ')
}

export function oneLine(value: unknown, limit = 120): string {
  const text = typeof value === 'string' ? value : JSON.stringify(value)
  const flat = (text ?? '').replace(/\s+/g, ' ').trim()
  return flat.length > limit ? flat.slice(0, limit - 1) + '…' : flat
}

export function pose(values: number[] | undefined, digits = 3): string {
  if (!values) return '—'
  return values
    .slice(0, 3)
    .map((value) => value.toFixed(digits))
    .join(', ')
}
