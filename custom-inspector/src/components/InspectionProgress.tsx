/**
 * Live inspection progress: phase checklist + progress bar + Cancel + Disconnect.
 *
 * Shown while a job is running.
 *
 * Cancel stops the backend job only — the MCP session and any OAuth tokens stay
 * in place, so the user can re-run without re-authenticating. Disconnect also
 * cancels the job and then tears down the browser session (the rarer action —
 * kept on the right as the "leave everything" escape hatch).
 */

import type { JobStatus } from '../utils/apiClient.js'

const PHASES: Array<{ key: string; label: string }> = [
  { key: 'load_config', label: 'Load configuration' },
  { key: 'auth_discovery', label: 'Authentication discovery' },
  { key: 'mcp_discovery', label: 'Connect & discover capabilities' },
  { key: 'llm_analysis', label: 'LLM analysis' },
  { key: 'attribute_extraction', label: 'Attribute extraction' },
  { key: 'generate_report', label: 'Report generation' },
]

interface InspectionProgressProps {
  status: JobStatus | null
  onDisconnect: () => void
  /**
   * Cancel the running inspection job but keep the connection. Optional so a
   * caller that wants only Disconnect does not have to wire a separate handler.
   */
  onCancel?: () => void
  isCancelling?: boolean
}

export function InspectionProgress({ status, onDisconnect, onCancel, isCancelling }: InspectionProgressProps) {
  const currentPhase = status?.current_phase ?? 'pending'
  const progress = status?.progress ?? 0
  const currentIndex = PHASES.findIndex((p) => p.key === currentPhase)

  return (
    <div className="p-3 bg-blue-50 border border-blue-200 rounded space-y-3">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span className="inline-block w-2 h-2 rounded-full bg-green-500 animate-pulse shrink-0" />
          <span className="text-xs font-medium text-blue-900 truncate">
            Connected — {status?.phase_label ?? 'Starting inspection…'}
          </span>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {onCancel && (
            <button
              type="button"
              onClick={onCancel}
              disabled={isCancelling}
              title="Stop this inspection — the connection and any tokens stay in place"
              className="px-3 py-1.5 bg-white text-red-700 border border-red-200 text-xs font-medium rounded hover:bg-red-50 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              {isCancelling ? 'Cancelling…' : 'Cancel inspection'}
            </button>
          )}
          <button
            type="button"
            onClick={onDisconnect}
            disabled={isCancelling}
            title="Cancel the inspection and close the MCP session"
            className="px-3 py-1.5 bg-red-600 text-white text-xs font-medium rounded hover:bg-red-700 disabled:bg-gray-300 disabled:cursor-not-allowed"
          >
            {isCancelling ? 'Disconnecting…' : 'Disconnect'}
          </button>
        </div>
      </div>

      {/* Progress bar */}
      <div className="w-full h-1.5 bg-blue-100 rounded-full overflow-hidden">
        <div
          className="h-full bg-blue-600 rounded-full transition-all duration-500"
          style={{ width: `${Math.round(progress * 100)}%` }}
        />
      </div>

      {/* Phase checklist */}
      <ul className="space-y-0.5">
        {PHASES.map((phase, i) => {
          const isDone = currentPhase === 'done' || (currentIndex >= 0 && i < currentIndex)
          const isCurrent = phase.key === currentPhase
          return (
            <li key={phase.key} className="flex items-center gap-2 text-xs">
              <span className="w-4 text-center">
                {isDone ? '✅' : isCurrent ? '⏳' : '○'}
              </span>
              <span className={isCurrent ? 'font-medium text-blue-900' : isDone ? 'text-blue-700' : 'text-blue-400'}>
                {phase.label}
              </span>
            </li>
          )
        })}
      </ul>
    </div>
  )
}
