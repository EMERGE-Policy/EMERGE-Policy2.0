// The robot, in the conversation column: every arm (who holds it, what it is doing), the latest actions, the
// recordings.

import { Video } from 'lucide-react'
import { fileUrl } from '../api'
import { bytes, duration, oneLine, pose } from '../format'
import type { RobotView, Status } from '../types'

export default function RobotDetails({
  folder,
  sceneText,
  robot,
  status,
  open,
  onNode,
  onVideo,
}: {
  folder: string
  sceneText: string
  robot: RobotView | null
  status: Status | null
  open: boolean
  onNode: (nodeId: string) => void
  onVideo: (url: string, caption: string) => void
}) {
  const launch = status?.launch ?? robot?.launch ?? null
  if (!launch) {
    return (
      <div className="detail">
        <p className="muted">This conversation has no robot: the main agent works alone.</p>
      </div>
    )
  }
  return (
    <div className="detail">
      <div className="detail-title">
        <h2>{sceneText}</h2>
      </div>
      <div className="detail-meta">
        <span>{open ? (status?.simulation ? `simulation ${status.simulation.phase}` : 'simulation not started') : 'conversation closed'}</span>
        {robot?.episode && <span>tick {robot.episode.tick}</span>}
        {robot?.episode?.steps != null && (
          <span>
            {robot.episode.steps}
            {robot.episode.step_limit ? ` / ${robot.episode.step_limit}` : ''} steps
          </span>
        )}
        {robot?.episode?.score != null && <span>score {robot.episode.score}</span>}
        {robot?.episode?.ended && <span>episode ended{robot.episode.end_reason ? `: ${robot.episode.end_reason}` : ''}</span>}
      </div>
      {robot &&
        Object.entries(robot.bodies).map(([body, view]) => (
          <section key={body}>
            <span className="tool-section-label">
              {body}
              {view.state ? ` · tick ${view.state.tick}` : ''}
            </span>
            {Object.keys(view.arms).map((arm) => {
              const armState = view.state?.arms[arm]
              const { holder, action } = view.actions[arm] ?? { holder: null, action: null }
              return (
                <div key={arm} className="arm-row">
                  <div>
                    <strong>{arm}</strong>
                    {holder ? (
                      <button className="chip" onClick={() => onNode(holder.node)} title={`held by ${holder.node} of run ${holder.run}`}>
                        held by {holder.node}
                      </button>
                    ) : (
                      <small>free</small>
                    )}
                  </div>
                  {armState && (
                    <p>
                      end effector {pose(armState.ee_pose)} m · gripper {armState.gripper.toFixed(2)}
                    </p>
                  )}
                  {action && (
                    <p title={action.result ?? ''}>
                      {action.action_type} · {action.status} · {oneLine(action.parameters, 70)}
                    </p>
                  )}
                </div>
              )
            })}
          </section>
        ))}
      {robot && robot.history.length > 0 && (
        <section>
          <span className="tool-section-label">Latest actions</span>
          <div className="history-list">
            {[...robot.history].reverse().map((action) => (
              <div key={`${action.body}-${action.id}`} title={action.result ?? ''}>
                <span className="muted">{action.started_at ? new Date(action.started_at).toLocaleTimeString('en-GB') : ''}</span>
                <span>{action.arm}</span>
                <span>
                  {action.action_type} <span className="muted">{oneLine(action.parameters, 50)}</span>
                </span>
                <span className={action.status === 'failed' ? 'failed' : 'muted'}>
                  {action.status}
                  {action.duration_ms != null ? ` · ${duration(action.duration_ms / 1000)}` : ''}
                </span>
              </div>
            ))}
          </div>
        </section>
      )}
      {robot && robot.videos.length > 0 && (
        <section>
          <span className="tool-section-label">Recordings</span>
          <div className="artifact-list">
            {robot.videos.map((video) => (
              <a
                key={video.path}
                href={fileUrl(folder, video.path)}
                onClick={(event) => {
                  event.preventDefault()
                  onVideo(fileUrl(folder, video.path), video.path)
                }}
              >
                <span>
                  <Video size={14} style={{ verticalAlign: -2, marginRight: 8 }} />
                  {video.path.split('/').pop()}
                </span>
                <small>{bytes(video.size)}</small>
              </a>
            ))}
          </div>
          <p className="muted">A recording is whole once its simulation has stopped.</p>
        </section>
      )}
    </div>
  )
}
