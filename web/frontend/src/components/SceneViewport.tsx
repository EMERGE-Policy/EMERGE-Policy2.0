// The robot's cameras, as the 1.0 workspace showed its scene: one camera at a time, chosen above, the frame below
// saying how fresh it is. While the simulation records, a camera's picture is its latest frame, a few a second;
// otherwise it is the latest snapshot's.

import { useRef } from 'react'
import { Camera, ChevronDown, Expand, LoaderCircle, Play } from 'lucide-react'
import { fileUrl } from '../api'
import { clock } from '../format'
import type { RobotView, Status } from '../types'

export default function SceneViewport({
  folder,
  robot,
  status,
  open,
  camera,
  onCamera,
  onStart,
  onOpen,
  onError,
}: {
  folder: string
  robot: RobotView | null
  status: Status | null
  // The conversation is open: closed, this is the last it saved.
  open: boolean
  camera: string | undefined
  onCamera: (camera: string) => void
  onStart: () => void
  onOpen: () => void
  onError: (text: string) => void
}) {
  const viewport = useRef<HTMLDivElement>(null)
  const names = Object.keys(robot?.cameras ?? {})
  const selected = camera && names.includes(camera) ? camera : names[0]
  const shown = selected ? robot?.cameras[selected] : undefined
  const image = shown ? fileUrl(folder, shown.image, { version: shown.version ?? shown.tick }) : ''
  const simulation = status?.simulation ?? null
  const phase = simulation?.phase
  const starting = phase === 'starting' || phase === 'resetting'
  const launch = status?.launch ?? robot?.launch ?? null

  let overlay: { title: string; text: string; busy?: boolean; action?: 'start' | 'open' } | null = null
  if (!launch) overlay = { title: 'No robot', text: 'This conversation has no robot: the main agent works alone.' }
  else if (!open) overlay = image ? null : { title: 'Closed', text: 'This conversation is closed and saved no camera image.', action: 'open' }
  else if (starting) overlay = { title: phase === 'resetting' ? 'Resetting' : 'Starting', text: 'Starting the simulation. A simulator can take a few minutes to come up.', busy: true }
  else if (!simulation) overlay = { title: 'Scene not started', text: 'The conversation was opened without its simulation.', action: 'start' }
  else if (phase === 'exited') overlay = { title: 'Scene stopped', text: `The simulation ended${simulation.exit_code != null ? ` (exit code ${simulation.exit_code})` : ''}. Its log is in the conversation's files.`, action: 'start' }
  else if (!image) overlay = { title: 'Waiting for observation', text: 'Waiting for the simulation to publish camera images.' }

  return (
    <>
      <div className="viewport-toolbar">
        <label className="camera-select">
          <Camera size={15} />
          <select aria-label="Camera" value={selected ?? ''} disabled={!names.length} onChange={(event) => onCamera(event.target.value)}>
            {!names.length && <option value="">No cameras</option>}
            {names.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
          <ChevronDown size={13} />
        </label>
        <div className="viewport-tools" ref={viewport}>
          <button
            className="icon-button"
            aria-label="Save screenshot"
            disabled={!image}
            onClick={async () => {
              try {
                const response = await fetch(image)
                if (!response.ok) throw new Error('The camera image is not available')
                const url = URL.createObjectURL(await response.blob())
                const link = document.createElement('a')
                link.href = url
                link.download = `${folder}-${selected}.jpg`
                link.click()
                window.setTimeout(() => URL.revokeObjectURL(url), 1000)
              } catch (error) {
                onError(String(error))
              }
            }}
          >
            <Camera size={16} />
          </button>
          <button
            className="icon-button"
            aria-label="Fullscreen"
            onClick={async () => {
              try {
                const frame = viewport.current?.closest('.scene-viewport')
                if (document.fullscreenElement) await document.exitFullscreen()
                else await frame?.requestFullscreen()
              } catch (error) {
                onError(String(error))
              }
            }}
          >
            <Expand size={16} />
          </button>
        </div>
      </div>
      <div className="scene-image">
        {image && <img className="camera-image" src={image} alt={`${selected} of the robot`} />}
        {overlay && (
          <div className={`scene-overlay ${!open && image ? 'historical-overlay' : ''}`}>
            <div className="scene-overlay-content">
              {overlay.busy && <LoaderCircle className="spin" size={26} />}
              <h2>{overlay.title}</h2>
              <p>{overlay.text}</p>
              {overlay.action === 'start' && (
                <button className="button" onClick={onStart}>
                  <Play size={15} />
                  Start scene
                </button>
              )}
              {overlay.action === 'open' && (
                <button className="button" onClick={onOpen}>
                  <Play size={15} />
                  Open conversation
                </button>
              )}
            </div>
          </div>
        )}
        {!open && image && (
          <div className="scene-overlay historical-overlay">
            <div className="scene-overlay-content">
              <p>Conversation closed. This is its last saved observation.</p>
            </div>
          </div>
        )}
      </div>
      <footer className="viewport-footer">
        <span>
          <i className={`status-dot ${open && phase === 'running' ? '' : 'off'}`} />
          {!open ? 'Last saved frame' : shown?.live ? 'Live' : shown ? 'Latest snapshot' : 'No frame'}
          <span className="footer-divider" />
          {robot?.episode ? `tick ${robot.episode.tick}` : '—'}
        </span>
        <span>
          {launch ? launch.driver : 'no robot'}
          <span className="footer-divider" />
          {shown?.version ? clock(shown.version / 1e9) : shown ? `#${shown.tick}` : '—'}
        </span>
      </footer>
    </>
  )
}
