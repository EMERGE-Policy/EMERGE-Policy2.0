// Where everything of a run's graph goes, read as the main agent made it: in stages, one for each commit, left to
// right; in bands, one for each body, top to bottom.
//
// A node's stage is the commit that gave it its instance (`<id>@v<n>`), or, waiting for a node of a later commit,
// that node's. Within a stage, columns follow its start edges: a node stands one column after the latest of the
// stage's nodes it waits for. A node bound to a body (`params.body`) stands in that body's band; one bound to none
// (a check, code) on the shared line between the bands. A start edge from an earlier stage is no wait: the node was
// drawn after that result, and it is drawn so, dashed, through one point on the stage's left border.
//
// A node of a type that takes requests (a grasp preview) is no step: it works for the nodes connected to it, and
// hangs on them, on the outer side of their band, instead of taking a place of its own; one working for nodes of
// several bodies hangs in each of their bands.

import type { NodeState, SpecNode } from '../../types'

export const CARD_WIDTH = 216
export const CARD_HEIGHT = 78
export const CHECK_WIDTH = 190
export const CHECK_HEIGHT = 52
export const STAGE_GAP = 88
// How far the bands reach beyond the first and the last stage.
export const BAND_MARGIN = 28
// The main agent's track; the stage headings hang under it.
export const TRACK_Y = 0
// How far right of its circle a helper's name and picture reach.
export const HELPER_LABEL = 230
const COLUMN_GAP = 60
const STACK_GAP = 12
const BAND_PAD = 14
// The strip on a band's outer side its helpers hang in, and how tall a helper's circle, name and picture stand.
const HELPER_STRIP = 48
export const HELPER_HEIGHT = 34
// The shared line's height when nothing stands on it: room for the lines between the bands.
const SHARED_EMPTY = 56
const HEAD_HEIGHT = 66
// Where a helper hangs, from the left of the first node it works for in a band; a second one on the same node
// hangs further along.
const HANG_X = 30
const HANG_NEXT = 150

export const SHARED = ''

export interface Point {
  x: number
  y: number
}

export interface Box extends Point {
  width: number
  height: number
}

export interface Stage {
  version: number
  draft: boolean
  left: number
  right: number
}

export interface Lane {
  // A body's name, or SHARED.
  name: string
  top: number
  bottom: number
  cardsTop: number
  // The side of the band its helpers hang on, when any do.
  helpers: 'top' | 'bottom' | null
}

export interface Hang {
  // The circle's centre.
  at: Point
  lane: string
  // The nodes it works for in this band, left to right.
  hosts: string[]
}

export type Tone = 'met' | 'unmet' | 'waiting' | 'draft'

export interface Line {
  key: string
  d: string
  kind: 'wait' | 'after' | 'talk' | 'helper' | 'rail' | 'far'
  tone?: Tone
  // The nodes it joins: drawn stronger when one of them is chosen.
  ends: string[]
  arrow?: boolean
}

export interface Badge {
  key: string
  at: Point
  text: string
  kind: 'condition' | 'message' | 'after'
  tone?: 'unusual' | 'failure'
}

export interface Layout {
  stages: Stage[]
  lanes: Lane[]
  boxes: Map<string, Box>
  stageOf: Map<string, number>
  hangs: Map<string, Hang[]>
  lines: Line[]
  bars: { key: string; x: number; top: number; bottom: number; ends: string[] }[]
  junctions: { key: string; at: Point }[]
  badges: Badge[]
  // The connections of a node with nodes of other stages: drawn only for a node chosen, or when asked for.
  far: Line[]
  bounds: Box
}

export interface LayoutInput {
  ids: string[]
  specs: Record<string, SpecNode>
  states: Record<string, NodeState>
  // The nodes only the draft has: a stage of their own after the last commit.
  drafted: Set<string>
  version: number
  // The node types that take requests: their nodes are helpers.
  helperTypes: Set<string>
  // The robot's bodies, in its order; bodies the graph names that the robot does not come after them.
  bodies: string[]
  // How many messages went between two nodes, by `pairKey`.
  talked: Map<string, number>
}

export function sourcesOf(spec: SpecNode | undefined): string[] {
  const sources = new Set<string>()
  for (const condition of spec?.start_when?.any_of ?? []) for (const source of Object.keys(condition.all_of)) sources.add(source)
  return [...sources]
}

// What a node waits for of each node it waits for: the outcome, '*' for any; with several start edges, the first.
export function wantsOf(spec: SpecNode | undefined): Map<string, string> {
  const wants = new Map<string, string>()
  for (const condition of spec?.start_when?.any_of ?? []) {
    for (const [source, want] of Object.entries(condition.all_of)) if (!wants.has(source)) wants.set(source, want)
  }
  return wants
}

export function peersOf(id: string, specs: Record<string, SpecNode>): string[] {
  const peers = new Set(specs[id]?.connected ?? [])
  for (const [other, spec] of Object.entries(specs)) if (spec.connected?.includes(id)) peers.add(other)
  peers.delete(id)
  return [...peers].filter((peer) => specs[peer])
}

export function pairKey(a: string, b: string) {
  return a < b ? `${a}|${b}` : `${b}|${a}`
}

export function bodyOf(spec: SpecNode | undefined): string {
  const body = spec?.params?.body
  return typeof body === 'string' ? body : SHARED
}

export function versionOf(instanceId: string | undefined): number | null {
  const found = /@v(\d+)$/.exec(instanceId ?? '')
  return found ? Number(found[1]) : null
}

function curve(a: Point, b: Point): string {
  if (Math.abs(a.y - b.y) < 0.5) return `M${a.x} ${a.y} L${b.x} ${b.y}`
  const dx = Math.max(24, (b.x - a.x) * 0.5)
  return `M${a.x} ${a.y} C${a.x + dx} ${a.y} ${b.x - dx} ${b.y} ${b.x} ${b.y}`
}

export function layout(input: LayoutInput): Layout {
  const { ids, specs, states, drafted, version, helperTypes, talked } = input
  const helperIds = ids.filter((id) => helperTypes.has(specs[id].type))
  const steps = ids.filter((id) => !helperTypes.has(specs[id].type))
  const isStep = new Set(steps)

  // Stages: the commit that made each step's instance, pulled later by what it waits for.
  const own = new Map<string, number>()
  for (const id of steps) own.set(id, drafted.has(id) ? version + 1 : (versionOf(states[id]?.instance_id) ?? Math.max(version, 1)))
  const stageOf = new Map<string, number>()
  const stageFor = (id: string, path: Set<string>): number => {
    const known = stageOf.get(id)
    if (known !== undefined) return known
    // Start edges cannot form a cycle (graph/validation.py); a draft being written still might.
    if (path.has(id)) return own.get(id)!
    path.add(id)
    let stage = own.get(id)!
    for (const source of sourcesOf(specs[id])) if (isStep.has(source)) stage = Math.max(stage, stageFor(source, path))
    path.delete(id)
    stageOf.set(id, stage)
    return stage
  }
  for (const id of steps) stageFor(id, new Set())
  const inStage = (id: string, source: string) => isStep.has(source) && stageOf.get(source) === stageOf.get(id)

  // Columns within a stage, along the stage's own start edges.
  const columnOf = new Map<string, number>()
  const columnFor = (id: string, path: Set<string>): number => {
    const known = columnOf.get(id)
    if (known !== undefined) return known
    if (path.has(id)) return 0
    path.add(id)
    const inside = sourcesOf(specs[id]).filter((source) => inStage(id, source))
    const column = inside.length ? 1 + Math.max(...inside.map((source) => columnFor(source, path))) : 0
    path.delete(id)
    columnOf.set(id, column)
    return column
  }
  for (const id of steps) columnFor(id, new Set())

  // The bands: the robot's bodies the graph uses, in its order, then any other it names; the shared line between.
  const laneOf = (id: string) => bodyOf(specs[id])
  const used = new Set(steps.map(laneOf).filter((body) => body !== SHARED))
  const bodies = [...input.bodies.filter((body) => used.has(body)), ...[...used].filter((body) => !input.bodies.includes(body)).sort()]
  const order = [...bodies]
  order.splice(bodies.length >= 2 ? Math.floor(bodies.length / 2) : bodies.length, 0, SHARED)

  // The nodes each helper works for, and so the bands with helpers hanging in them.
  const hostsOf = new Map(helperIds.map((helper) => [helper, peersOf(helper, specs).filter((peer) => isStep.has(peer))]))
  const hung = new Set([...hostsOf.values()].flat().map(laneOf))

  // Stages and their columns across: a column as wide as its widest node.
  const columnX = new Map<string, { left: number; width: number }>()
  const stages: Stage[] = []
  let x = 0
  for (const stage of [...new Set(steps.map((id) => stageOf.get(id)!))].sort((a, b) => a - b)) {
    if (stages.length) x += STAGE_GAP
    const left = x
    const mine = steps.filter((id) => stageOf.get(id) === stage)
    for (const column of [...new Set(mine.map((id) => columnOf.get(id)!))].sort((a, b) => a - b)) {
      const width = mine.some((id) => columnOf.get(id) === column && laneOf(id) !== SHARED) ? CARD_WIDTH : CHECK_WIDTH
      columnX.set(`${stage}:${column}`, { left: x, width })
      x += width + COLUMN_GAP
    }
    x -= COLUMN_GAP
    stages.push({ version: stage, draft: stage > version, left, right: x })
  }

  // Bands down: as tall as the most nodes standing together in one of their columns, with their helpers' strip.
  const stacks = new Map<string, string[]>()
  for (const id of steps) {
    const key = `${stageOf.get(id)}:${columnOf.get(id)}:${laneOf(id)}`
    stacks.set(key, [...(stacks.get(key) ?? []), id])
  }
  const lanes: Lane[] = []
  let y = TRACK_Y + HEAD_HEIGHT
  for (const [index, name] of order.entries()) {
    const height = name === SHARED ? CHECK_HEIGHT : CARD_HEIGHT
    const deepest = Math.max(0, ...[...stacks.entries()].filter(([key]) => key.split(':')[2] === name).map(([, stack]) => stack.length))
    if (!deepest) {
      lanes.push({ name, top: y, bottom: y + SHARED_EMPTY, cardsTop: y, helpers: null })
      y += SHARED_EMPTY
      continue
    }
    const helpers = hung.has(name) ? (index === order.length - 1 && order.length > 1 ? 'bottom' : 'top') : null
    const cardsTop = y + BAND_PAD + (helpers === 'top' ? HELPER_STRIP : 0)
    const bottom = cardsTop + deepest * height + (deepest - 1) * STACK_GAP + BAND_PAD + (helpers === 'bottom' ? HELPER_STRIP : 0)
    lanes.push({ name, top: y, bottom, cardsTop, helpers })
    y = bottom
  }
  const laneByName = new Map(lanes.map((lane) => [lane.name, lane]))

  const boxes = new Map<string, Box>()
  for (const [key, stack] of stacks) {
    const [stage, column, name] = key.split(':')
    const lane = laneByName.get(name)!
    const { left, width } = columnX.get(`${stage}:${column}`)!
    const [w, h] = name === SHARED ? [CHECK_WIDTH, CHECK_HEIGHT] : [CARD_WIDTH, CARD_HEIGHT]
    for (const [index, id] of stack.entries()) boxes.set(id, { x: left + (width - w) / 2, y: lane.cardsTop + index * (h + STACK_GAP), width: w, height: h })
  }
  const rightOf = (id: string): Point => {
    const box = boxes.get(id)!
    return { x: box.x + box.width, y: box.y + box.height / 2 }
  }
  const leftOf = (id: string): Point => {
    const box = boxes.get(id)!
    return { x: box.x, y: box.y + box.height / 2 }
  }
  const toneOf = (source: string, want: string, target: string): Tone => {
    if (drafted.has(target)) return 'draft'
    const state = states[source]
    if (!state || !['finished', 'failed', 'stopped', 'skipped'].includes(state.state)) return 'waiting'
    return state.state === 'finished' && (want === '*' || state.outcome === want) ? 'met' : 'unmet'
  }

  const lines: Line[] = []
  const bars: Layout['bars'] = []
  const junctions: Layout['junctions'] = []
  const badges: Badge[] = []
  // Connected nodes one waits for the other: the wait's line stands for the connection too.
  const covered = new Set<string>()

  // Within a stage, the waits. Nodes waiting for the same nodes of more than one band meet them at a bar.
  const groups = new Map<string, { sources: string[]; targets: string[] }>()
  for (const id of steps) {
    const inside = sourcesOf(specs[id]).filter((source) => inStage(id, source)).sort()
    if (!inside.length) continue
    const key = `${stageOf.get(id)}:${inside.join(',')}`
    const group = groups.get(key) ?? { sources: inside, targets: [] }
    group.targets.push(id)
    groups.set(key, group)
  }
  for (const [key, { sources, targets }] of groups) {
    const joined = targets.length > 1 && new Set(sources.map(laneOf)).size > 1
    if (joined) {
      const barX = Math.max(...sources.map((source) => rightOf(source).x)) + COLUMN_GAP / 2
      const ys = [...sources, ...targets].map((id) => leftOf(id).y)
      bars.push({ key: `bar:${key}`, x: barX, top: Math.min(...ys) - 22, bottom: Math.max(...ys) + 22, ends: [...sources, ...targets] })
      for (const source of sources) {
        const from = rightOf(source)
        const tone = toneOf(source, wantsOf(specs[targets[0]]).get(source) ?? 'success', targets[0])
        lines.push({ key: `wait:${source}>${key}`, d: `M${from.x} ${from.y} L${barX - 3} ${from.y}`, kind: 'wait', tone, ends: [source, ...targets] })
      }
      for (const target of targets) {
        const to = leftOf(target)
        const met = sources.every((source) => toneOf(source, wantsOf(specs[target]).get(source) ?? 'success', target) === 'met')
        const tone = drafted.has(target) ? 'draft' : met ? 'met' : 'waiting'
        lines.push({ key: `wait:${key}>${target}`, d: `M${barX + 3} ${to.y} L${to.x - 2} ${to.y}`, kind: 'wait', tone, ends: [...sources, target], arrow: true })
      }
    } else {
      for (const target of targets) {
        const wants = wantsOf(specs[target])
        for (const source of sources) {
          const want = wants.get(source) ?? 'success'
          const from = rightOf(source)
          const to = leftOf(target)
          const tone = toneOf(source, want, target)
          lines.push({ key: `wait:${source}>${target}`, d: curve(from, { x: to.x - 2, y: to.y }), kind: 'wait', tone, ends: [source, target], arrow: true })
          if (want !== 'success') {
            badges.push({
              key: `want:${source}>${target}`,
              at: { x: from.x + 8, y: from.y + (to.y > from.y ? 6 : -24) },
              text: want === '*' ? 'any' : want,
              kind: 'condition',
              tone: want === 'failure' ? 'failure' : 'unusual',
            })
          }
        }
      }
    }
    // The messages along the waits, beside the node they led to.
    for (const target of targets) {
      for (const source of sources) covered.add(pairKey(source, target))
      const count = sources.reduce((sum, source) => sum + (talked.get(pairKey(source, target)) ?? 0), 0)
      if (!count) continue
      const to = leftOf(target)
      badges.push({ key: `talk:${key}>${target}`, at: { x: to.x - 46, y: to.y - 24 }, text: `✉ ${count}`, kind: 'message' })
    }
  }

  // Between stages: the results the main agent drew the stage after, meeting on its left border.
  const shared = laneByName.get(SHARED)!
  for (const stage of stages.slice(1)) {
    const firsts = steps.filter((id) => stageOf.get(id) === stage.version && columnOf.get(id) === 0)
    const after = new Map<string, string>()
    for (const target of firsts) {
      for (const [source, want] of wantsOf(specs[target])) if (isStep.has(source) && stageOf.get(source)! < stage.version) after.set(source, want)
    }
    if (!after.size) continue
    const junction = { x: stage.left - STAGE_GAP / 2, y: (shared.top + shared.bottom) / 2 }
    junctions.push({ key: `junction:${stage.version}`, at: junction })
    for (const source of after.keys()) lines.push({ key: `after:${source}>${stage.version}`, d: curve(rightOf(source), junction), kind: 'after', ends: [source] })
    for (const target of firsts) {
      if (![...wantsOf(specs[target]).keys()].some((source) => after.has(source))) continue
      const to = leftOf(target)
      lines.push({ key: `after:${stage.version}>${target}`, d: curve(junction, { x: to.x - 2, y: to.y }), kind: 'after', ends: [target], arrow: true })
    }
    const unusual = [...new Set([...after.values()].filter((want) => want !== 'success'))]
    badges.push({
      key: `after:${stage.version}`,
      at: { x: junction.x - 28, y: junction.y + 9 },
      text: unusual.length ? unusual.map((want) => (want === '*' ? 'any' : want)).join(' / ') : 'success',
      kind: 'after',
      tone: unusual.includes('failure') ? 'failure' : unusual.length ? 'unusual' : undefined,
    })
  }

  // Connections between nodes of one stage: straight down between two working side by side (across the bands, or
  // one above the other in a band), else a light line.
  // Those with nodes of other stages (a node reading what an earlier one ended with) are kept aside.
  const far: Line[] = []
  const seen = new Set<string>()
  for (const id of steps) {
    for (const peer of peersOf(id, specs)) {
      const key = pairKey(id, peer)
      if (!isStep.has(peer) || seen.has(key)) continue
      seen.add(key)
      const [first, second] = boxes.get(id)!.x <= boxes.get(peer)!.x ? [id, peer] : [peer, id]
      if (stageOf.get(first) !== stageOf.get(second)) {
        far.push({ key: `far:${key}`, d: curve(rightOf(first), leftOf(second)), kind: 'far', ends: [first, second] })
        continue
      }
      if (covered.has(key)) continue
      const [upper, lower] = boxes.get(id)!.y <= boxes.get(peer)!.y ? [boxes.get(id)!, boxes.get(peer)!] : [boxes.get(peer)!, boxes.get(id)!]
      const count = talked.get(key) ?? 0
      if (columnOf.get(first) === columnOf.get(second)) {
        const lineX = upper.x + upper.width / 2
        lines.push({ key: `talk:${key}`, d: `M${lineX} ${upper.y + upper.height} L${lineX} ${lower.y}`, kind: 'talk', ends: [first, second] })
        if (count) badges.push({ key: `talk:${key}`, at: { x: lineX - 20, y: (upper.y + upper.height + lower.y) / 2 - 10 }, text: `✉ ${count}`, kind: 'message' })
      } else {
        lines.push({ key: `talk:${key}`, d: curve(rightOf(first), leftOf(second)), kind: 'talk', ends: [first, second] })
      }
    }
  }

  // Helpers, hung on their nodes: a circle in each band they work in, with a rail along the band to its nodes there.
  const hangs = new Map<string, Hang[]>()
  const onNode = new Map<string, number>()
  for (const helper of helperIds) {
    const byLane = new Map<string, string[]>()
    for (const host of hostsOf.get(helper)!) byLane.set(laneOf(host), [...(byLane.get(laneOf(host)) ?? []), host])
    const mine: Hang[] = []
    for (const [name, hosts] of byLane) {
      hosts.sort((a, b) => boxes.get(a)!.x - boxes.get(b)!.x)
      const lane = laneByName.get(name)!
      const nth = onNode.get(hosts[0]) ?? 0
      onNode.set(hosts[0], nth + 1)
      const top = lane.helpers !== 'bottom'
      // The circle in the strip's middle; a rail just off the cards' edge runs to the nodes beyond the first.
      const at = {
        x: boxes.get(hosts[0])!.x + HANG_X + nth * HANG_NEXT,
        y: top ? lane.top + BAND_PAD + HELPER_HEIGHT / 2 : lane.bottom - BAND_PAD - HELPER_HEIGHT / 2,
      }
      const edge = (box: Box) => (top ? box.y : box.y + box.height)
      const rail = edge(boxes.get(hosts[0])!) + (top ? -7 : 7)
      const circle = at.y + (top ? 12 : -12)
      if (hosts.length > 1) {
        const last = boxes.get(hosts[hosts.length - 1])!
        lines.push({ key: `rail:${helper}:${name}`, d: `M${at.x} ${circle} L${at.x} ${rail} L${last.x + HANG_X} ${rail}`, kind: 'rail', ends: [helper, ...hosts] })
      }
      for (const [index, host] of hosts.entries()) {
        const box = boxes.get(host)!
        const hx = index ? box.x + HANG_X : at.x
        lines.push({ key: `helper:${helper}>${host}`, d: `M${hx} ${index ? rail : circle} L${hx} ${edge(box)}`, kind: 'helper', ends: [helper, host] })
      }
      mine.push({ at, lane: name, hosts })
    }
    hangs.set(helper, mine)
  }

  const reach = Math.max(
    0,
    ...stages.map((stage) => stage.right),
    ...[...hangs.values()].flat().map((hang) => hang.at.x + HELPER_LABEL - BAND_MARGIN),
  )
  const bottom = lanes.length ? lanes[lanes.length - 1].bottom : TRACK_Y + HEAD_HEIGHT
  return {
    stages,
    lanes,
    boxes,
    stageOf,
    hangs,
    lines,
    bars,
    junctions,
    badges,
    far,
    bounds: { x: -BAND_MARGIN, y: TRACK_Y - 24, width: reach + 2 * BAND_MARGIN, height: bottom - TRACK_Y + 32 },
  }
}
