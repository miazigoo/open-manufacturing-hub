import { request } from './client';

export type RetentionScope =
  | 'expired'
  | 'events'
  | 'artifacts'
  | 'health_checks'
  | 'queue'
  | 'dlq_archived'
  | 'inbox'
  | 'audit';

export type RetentionCleanupMode = 'all' | 'partial';

export interface RetentionPolicy {
  enabled: boolean;
  cleanup_mode: RetentionCleanupMode;
  events_retention_days: number;
  artifacts_retention_days: number;
  health_checks_retention_days: number;
  queue_retention_days: number;
  audit_retention_days: number;
  clean_expired: boolean;
  clean_events: boolean;
  clean_artifacts: boolean;
  clean_health_checks: boolean;
  clean_queue: boolean;
  clean_dlq_archived: boolean;
  clean_inbox: boolean;
  clean_audit: boolean;
  event_statuses: string[];
  preserve_pinned: boolean;
  auto_interval_hours: number;
  selected_scopes: RetentionScope[];
  last_run_at: string | null;
  next_run_at: string | null;
  last_run_status: string | null;
  last_run_trigger: string | null;
  last_run_summary: Record<string, number> | null;
  updated_at: string | null;
}

export type RetentionPolicyUpdate = Partial<
  Omit<RetentionPolicy, 'selected_scopes' | 'last_run_at' | 'next_run_at' | 'last_run_status' | 'last_run_trigger' | 'last_run_summary' | 'updated_at'>
>;

export interface RetentionCleanupRequest {
  cleanup_mode?: RetentionCleanupMode;
  scopes?: RetentionScope[];
  events_retention_days?: number;
  artifacts_retention_days?: number;
  health_checks_retention_days?: number;
  queue_retention_days?: number;
  audit_retention_days?: number;
  event_statuses?: string[];
  preserve_pinned?: boolean;
  dry_run?: boolean;
}

export interface RetentionPreview {
  expired_artifacts: number;
  expired_events: number;
  pinned_skipped: number;
  expired_health_checks: number;
  health_checks_retention_days: number;
  aged_artifacts: number;
  aged_events: number;
  retention_artifacts_days: number;
  retention_events_days: number;
  aged_inbox_records?: number;
  aged_queue_messages?: number;
  aged_dlq_archived?: number;
  aged_audit_events?: number;
  queue_retention_days?: number;
  audit_retention_days?: number;
  enabled?: boolean;
  cleanup_mode?: RetentionCleanupMode;
  selected_scopes?: RetentionScope[];
  event_statuses?: string[];
  preserve_pinned?: boolean;
  auto_interval_hours?: number;
  selected_counts?: Record<RetentionScope, number>;
  planned_total?: number;
  totals?: {
    events: number;
    artifacts: number;
    health_checks: number;
    queue_messages: number;
    dlq_archived: number;
    inbox_records: number;
    audit_events: number;
  };
  last_run_at?: string | null;
  next_run_at?: string | null;
  last_run_status?: string | null;
  last_run_trigger?: string | null;
  last_run_summary?: Record<string, number> | null;
  dry_run?: boolean;
  deleted?: Record<string, number>;
}

function buildPreviewQuery(params?: RetentionCleanupRequest): string {
  if (!params) return '';
  const search = new URLSearchParams();
  if (params.cleanup_mode) search.set('cleanup_mode', params.cleanup_mode);
  if (params.scopes) {
    for (const scope of params.scopes) search.append('scopes', scope);
  }
  if (params.events_retention_days !== undefined) search.set('events_retention_days', String(params.events_retention_days));
  if (params.artifacts_retention_days !== undefined) search.set('artifacts_retention_days', String(params.artifacts_retention_days));
  if (params.health_checks_retention_days !== undefined) search.set('health_checks_retention_days', String(params.health_checks_retention_days));
  if (params.queue_retention_days !== undefined) search.set('queue_retention_days', String(params.queue_retention_days));
  if (params.audit_retention_days !== undefined) search.set('audit_retention_days', String(params.audit_retention_days));
  if (params.event_statuses) {
    for (const st of params.event_statuses) search.append('event_statuses', st);
  }
  if (params.preserve_pinned !== undefined) search.set('preserve_pinned', String(params.preserve_pinned));
  const qs = search.toString();
  return qs ? `?${qs}` : '';
}

export const retentionApi = {
  getPolicy: () => request<RetentionPolicy>('/api/retention/policy'),
  updatePolicy: (payload: RetentionPolicyUpdate) =>
    request<RetentionPolicy>('/api/retention/policy', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  preview: (params?: RetentionCleanupRequest) =>
    request<RetentionPreview>(`/api/retention/preview${buildPreviewQuery(params)}`),
  cleanup: (payload?: RetentionCleanupRequest) =>
    request<RetentionPreview>('/api/retention/cleanup', {
      method: 'POST',
      body: payload ? JSON.stringify(payload) : undefined,
    }),
};
