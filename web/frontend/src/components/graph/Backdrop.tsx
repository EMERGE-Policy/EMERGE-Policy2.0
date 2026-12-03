// What the graph is drawn on, behind its nodes, in the flow's own coordinates: the bodies' bands, the main agent's
// track with a mark for each commit and, under it, each stage's heading in the main agent's words; every line
// between the nodes, the bars where they meet, the counts of the messages along them; and the messages crossing
// now, each a dot travelling. Nothing here is clicked but the headings, which show their words in full on hover.

import { useId } from 'react'
import type { Node, NodeProps } from '@xyflow/react'
import { SHARED, STAGE_GAP, TRACK_Y, type Layout, type Line } from './stages'

export interface Heading {
  version: number
  draft: boolean
  // When it was committed, from the run's start; null for the draft.
  when: string | null
  said: string
  left: number
  width: number
}

export interface Travel {
  id: number
  d: string
  what: string
}

export interface BackdropData extends Record<string, unknown> {
  layout: Layout
  headings: Heading[]
  // The nodes chosen or pointed at: their lines drawn stronger, their connections with other stages drawn.
  focus: string[]
  // Every connection with another stage drawn, asked for.
  far: boolean
  travels: Travel[]
}

const ARROWS = ['met', 'waiting', 'unmet', 'draft', 'after'] as const

function lineClass(line: Line, focus: Set<string>) {
  const focused = line.ends.some((end) => focus.has(end))
  return ['graph-line', line.kind, line.tone ?? '', focused ? 'focus' : focus.size ? 'dim' : ''].join(' ')
}

function arrowOf(line: Line) {
  if (!line.arrow) return undefined
  return line.kind === 'after' ? 'after' : (line.tone ?? 'waiting')
}

export function Backdrop({ data }: NodeProps<Node<BackdropData>>) {
  const { layout, headings, travels } = data
  const id = useId().replace(/:/g, '')
  const focus = new Set(data.focus)
  const { bounds } = layout
  const right = bounds.x + bounds.width
  const marker = (name: string | undefined) => (name ? `url(#${id}-${name})` : undefined)
  return (
    <div className="backdrop" style={{ width: bounds.width, height: bounds.height }}>
      <svg width={bounds.width} height={bounds.height} viewBox={`${bounds.x} ${bounds.y} ${bounds.width} ${bounds.height}`}>
        <defs>
          {ARROWS.map((name) => (
            <marker key={name} id={`${id}-${name}`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0 0L10 5L0 10z" className={`arrow-head ${name}`} />
            </marker>
          ))}
        </defs>
        {layout.lanes
          .filter((lane) => lane.name !== SHARED)
          .map((lane) => (
            <rect key={lane.name} className="band" x={bounds.x} y={lane.top + 4} width={bounds.width} height={lane.bottom - lane.top - 8} rx={16} />
          ))}
        <line className="track" x1={bounds.x} x2={right} y1={TRACK_Y} y2={TRACK_Y} />
        {layout.stages.map((stage, index) => {
          const x = index ? stage.left - STAGE_GAP / 2 : stage.left - 14
          return (
            <g key={stage.version}>
              {index > 0 && <line className="separator" x1={x} x2={x} y1={TRACK_Y + 6} y2={bounds.y + bounds.height - 6} />}
              <circle className={`commit ${stage.draft ? 'draft' : ''}`} cx={x} cy={TRACK_Y} r={5} />
            </g>
          )
        })}
        {(data.far ? layout.far : layout.far.filter((line) => line.ends.some((end) => focus.has(end)))).map((line) => (
          <path key={line.key} d={line.d} className="graph-line far" />
        ))}
        {layout.lines.map((line) => (
          <path key={line.key} d={line.d} className={lineClass(line, focus)} markerEnd={marker(arrowOf(line))} />
        ))}
        {layout.bars.map((bar) => (
          <rect
            key={bar.key}
            className={`join-bar ${bar.ends.some((end) => focus.has(end)) ? 'focus' : ''}`}
            x={bar.x - 2}
            y={bar.top}
            width={4}
            height={bar.bottom - bar.top}
            rx={2}
          />
        ))}
        {layout.junctions.map((junction) => (
          <circle key={junction.key} className="junction" cx={junction.at.x} cy={junction.at.y} r={4} />
        ))}
        {travels.map((travel) => (
          <g key={travel.id} className={`travel ${travel.what}`}>
            <path d={travel.d} />
            <circle r={4.5}>
              <animateMotion dur="0.9s" fill="freeze" path={travel.d} />
            </circle>
          </g>
        ))}
      </svg>
      {headings.map((heading) => (
        <div
          key={heading.version}
          className={`stage-heading ${heading.draft ? 'draft' : ''}`}
          style={{ left: heading.left - bounds.x, top: TRACK_Y + 12 - bounds.y, width: heading.width }}
          title={heading.said || undefined}
        >
          <b>
            {heading.draft ? 'Draft' : `v${heading.version}`}
            <span>{heading.draft ? 'not committed yet' : `drawn at ${heading.when}`}</span>
          </b>
          {heading.said && <p>{heading.said}</p>}
        </div>
      ))}
      {layout.badges.map((badge) => (
        <span
          key={badge.key}
          className={`graph-badge ${badge.kind} ${badge.tone ?? ''}`}
          style={{ left: badge.at.x - bounds.x, top: badge.at.y - bounds.y }}
        >
          {badge.text}
        </span>
      ))}
    </div>
  )
}
