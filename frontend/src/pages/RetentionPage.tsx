import { useEffect, useMemo, useState } from 'react';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  retentionApi,
  type RetentionCleanupMode,
  type RetentionPolicy,
  type RetentionScope,
} from '../api/retention';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { ErrorState } from '../components/ErrorState';
import { LoadingState } from '../components/LoadingState';
import { StatusBadge } from '../components/StatusBadge';
import { useT } from '../i18n/useI18n';

const PRESET_DAYS = [7, 14, 30, 60, 90, 180] as const;

const ALL_SCOPES: RetentionScope[] = [
  'expired',
  'events',
  'artifacts',
  'health_checks',
  'queue',
  'dlq_archived',
  'inbox',
  'audit',
];

const SCOPE_KEY_MAP: Record<RetentionScope, keyof RetentionPolicy> = {
  expired: 'clean_expired',
  events: 'clean_events',
  artifacts: 'clean_artifacts',
  health_checks: 'clean_health_checks',
  queue: 'clean_queue',
  dlq_archived: 'clean_dlq_archived',
  inbox: 'clean_inbox',
  audit: 'clean_audit',
};

const DEFAULT_FORM: RetentionPolicy = {
  enabled: false,
  cleanup_mode: 'partial',
  events_retention_days: 30,
  artifacts_retention_days: 30,
  health_checks_retention_days: 7,
  queue_retention_days: 30,
  audit_retention_days: 180,
  clean_expired: true,
  clean_events: true,
  clean_artifacts: true,
  clean_health_checks: true,
  clean_queue: false,
  clean_dlq_archived: false,
  clean_inbox: true,
  clean_audit: false,
  event_statuses: [],
  preserve_pinned: true,
  auto_interval_hours: 24,
  selected_scopes: ['expired', 'events', 'artifacts', 'health_checks', 'inbox'],
  last_run_at: null,
  next_run_at: null,
  last_run_status: null,
  last_run_trigger: null,
  last_run_summary: null,
  updated_at: null,
};

function clampDays(raw: string, min = 1, max = 3650): number {
  const num = Number.parseInt(raw, 10);
  if (Number.isNaN(num)) return min;
  return Math.max(min, Math.min(max, num));
}

export function RetentionPage() {
  const t = useT();
  const queryClient = useQueryClient();
  const [form, setForm] = useState<RetentionPolicy>(DEFAULT_FORM);
  const [initialized, setInitialized] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [lastCleanupCount, setLastCleanupCount] = useState<number | null>(null);
  const [policySavedNotice, setPolicySavedNotice] = useState(false);

  const policyQuery = useQuery({
    queryKey: ['retention-policy'],
    queryFn: retentionApi.getPolicy,
  });

  useEffect(() => {
    if (policyQuery.data && !initialized) {
      setForm(policyQuery.data);
      setInitialized(true);
    }
  }, [policyQuery.data, initialized]);

  const activeScopes = useMemo<RetentionScope[]>(() => {
    if (form.cleanup_mode === 'all') return ALL_SCOPES;
    return ALL_SCOPES.filter((scope) => Boolean(form[SCOPE_KEY_MAP[scope]]));
  }, [form]);

  const previewRequest = useMemo(
    () => ({
      cleanup_mode: form.cleanup_mode,
      scopes: activeScopes,
      events_retention_days: form.events_retention_days,
      artifacts_retention_days: form.artifacts_retention_days,
      health_checks_retention_days: form.health_checks_retention_days,
      queue_retention_days: form.queue_retention_days,
      audit_retention_days: form.audit_retention_days,
      event_statuses: form.event_statuses,
      preserve_pinned: form.preserve_pinned,
    }),
    [form, activeScopes],
  );

  const previewQuery = useQuery({
    queryKey: ['retention-preview', previewRequest],
    queryFn: () => retentionApi.preview(previewRequest),
    placeholderData: keepPreviousData,
  });

  const savePolicy = useMutation({
    mutationFn: () =>
      retentionApi.updatePolicy({
        enabled: form.enabled,
        cleanup_mode: form.cleanup_mode,
        events_retention_days: form.events_retention_days,
        artifacts_retention_days: form.artifacts_retention_days,
        health_checks_retention_days: form.health_checks_retention_days,
        queue_retention_days: form.queue_retention_days,
        audit_retention_days: form.audit_retention_days,
        clean_expired: form.clean_expired,
        clean_events: form.clean_events,
        clean_artifacts: form.clean_artifacts,
        clean_health_checks: form.clean_health_checks,
        clean_queue: form.clean_queue,
        clean_dlq_archived: form.clean_dlq_archived,
        clean_inbox: form.clean_inbox,
        clean_audit: form.clean_audit,
        event_statuses: form.event_statuses,
        preserve_pinned: form.preserve_pinned,
        auto_interval_hours: form.auto_interval_hours,
      }),
    onSuccess: (saved) => {
      setForm(saved);
      setPolicySavedNotice(true);
      queryClient.invalidateQueries({ queryKey: ['retention-policy'] });
      queryClient.invalidateQueries({ queryKey: ['retention-preview'] });
    },
  });

  const cleanup = useMutation({
    mutationFn: () => retentionApi.cleanup(previewRequest),
    onSuccess: (res) => {
      setConfirmOpen(false);
      setLastCleanupCount(res.deleted?.total ?? 0);
      queryClient.invalidateQueries({ queryKey: ['retention-preview'] });
      queryClient.invalidateQueries({ queryKey: ['retention-policy'] });
      queryClient.invalidateQueries({ queryKey: ['events-journal'] });
      queryClient.invalidateQueries({ queryKey: ['events-dashboard-summary'] });
      queryClient.invalidateQueries({ queryKey: ['audit-stats'] });
    },
  });

  if (policyQuery.isLoading || (previewQuery.isLoading && !previewQuery.data)) {
    return <LoadingState label={t('retention.loading')} />;
  }
  if (policyQuery.error) return <ErrorState error={policyQuery.error} />;
  if (previewQuery.error) return <ErrorState error={previewQuery.error} />;

  const preview = previewQuery.data;
  const plannedTotal = preview?.planned_total ?? 0;

  function patchForm(patch: Partial<RetentionPolicy>) {
    setPolicySavedNotice(false);
    setForm((prev) => ({ ...prev, ...patch }));
  }

  function applyPresetToJournal(days: number) {
    patchForm({
      events_retention_days: days,
      artifacts_retention_days: days,
      queue_retention_days: days,
    });
  }

  function applyPresetToAll(days: number) {
    patchForm({
      events_retention_days: days,
      artifacts_retention_days: days,
      health_checks_retention_days: days,
      queue_retention_days: days,
      audit_retention_days: days,
    });
  }

  const scopeRows: Array<{
    scope: RetentionScope;
    label: string;
    total: number;
    aged: number;
    selected: number;
  }> = [
    {
      scope: 'expired',
      label: t('retention.scopeExpired'),
      total: (preview?.expired_artifacts ?? 0) + (preview?.expired_events ?? 0),
      aged: (preview?.expired_artifacts ?? 0) + (preview?.expired_events ?? 0),
      selected: preview?.selected_counts?.expired ?? 0,
    },
    {
      scope: 'events',
      label: t('retention.scopeEvents'),
      total: preview?.totals?.events ?? 0,
      aged: preview?.aged_events ?? 0,
      selected: preview?.selected_counts?.events ?? 0,
    },
    {
      scope: 'artifacts',
      label: t('retention.scopeArtifacts'),
      total: preview?.totals?.artifacts ?? 0,
      aged: preview?.aged_artifacts ?? 0,
      selected: preview?.selected_counts?.artifacts ?? 0,
    },
    {
      scope: 'health_checks',
      label: t('retention.scopeHealthChecks'),
      total: preview?.totals?.health_checks ?? 0,
      aged: preview?.expired_health_checks ?? 0,
      selected: preview?.selected_counts?.health_checks ?? 0,
    },
    {
      scope: 'queue',
      label: t('retention.scopeQueue'),
      total: preview?.totals?.queue_messages ?? 0,
      aged: preview?.aged_queue_messages ?? 0,
      selected: preview?.selected_counts?.queue ?? 0,
    },
    {
      scope: 'dlq_archived',
      label: t('retention.scopeDlqArchived'),
      total: preview?.totals?.dlq_archived ?? 0,
      aged: preview?.aged_dlq_archived ?? 0,
      selected: preview?.selected_counts?.dlq_archived ?? 0,
    },
    {
      scope: 'inbox',
      label: t('retention.scopeInbox'),
      total: preview?.totals?.inbox_records ?? 0,
      aged: preview?.aged_inbox_records ?? 0,
      selected: preview?.selected_counts?.inbox ?? 0,
    },
    {
      scope: 'audit',
      label: t('retention.scopeAudit'),
      total: preview?.totals?.audit_events ?? 0,
      aged: preview?.aged_audit_events ?? 0,
      selected: preview?.selected_counts?.audit ?? 0,
    },
  ];

  const statusFilterValue = form.event_statuses.length > 0 ? 'completed_only' : 'all';
  const lastRunAt = cleanup.data?.last_run_at ?? policyQuery.data?.last_run_at ?? null;

  return (
    <div className="page-stack">
      <header className="hero-panel retention-hero">
        <div>
          <span className="eyebrow">{t('retention.eyebrow')}</span>
          <h1>{t('retention.title')}</h1>
          <p>{t('retention.subtitle')}</p>
        </div>
        <div className="action-row wrap-actions">
          <StatusBadge
            status={form.enabled ? 'enabled' : 'disabled'}
            label={`${t('retention.autoEnabledLabel')}: ${form.enabled ? t('retention.autoEnabled') : t('retention.autoDisabled')}`}
          />
        </div>
      </header>

      <section className="metric-grid">
        <div className="metric-card warn">
          <span>{t('retention.plannedTotal')}</span>
          <strong>{plannedTotal}</strong>
        </div>
        <div className="metric-card">
          <span>{t('retention.agedEvents')}</span>
          <strong>{preview?.aged_events ?? 0}</strong>
        </div>
        <div className="metric-card">
          <span>{t('retention.agedArtifacts')}</span>
          <strong>{preview?.aged_artifacts ?? 0}</strong>
        </div>
        <div className="metric-card">
          <span>{t('retention.expiredHealthChecks')}</span>
          <strong>{preview?.expired_health_checks ?? 0}</strong>
        </div>
        <div className="metric-card">
          <span>{t('retention.agedQueue')}</span>
          <strong>{preview?.aged_queue_messages ?? 0}</strong>
        </div>
        <div className="metric-card info">
          <span>{t('retention.pinnedSkipped')}</span>
          <strong>{preview?.pinned_skipped ?? 0}</strong>
        </div>
      </section>

      <section className="panel retention-panel">
        <div className="panel-toolbar">
          <div>
            <h2>{t('retention.policyTitle')}</h2>
            <p className="microcopy">{t('retention.policySubtitle')}</p>
          </div>
          <span className="microcopy">
            {t('retention.lastRunLabel')}:{' '}
            {lastRunAt ? new Date(lastRunAt).toLocaleString() : t('retention.lastRunNever')}
          </span>
        </div>

        <div className="action-row wrap-actions" style={{ marginBottom: '1rem' }}>
          <label className="check-row">
            <input
              type="checkbox"
              checked={form.enabled}
              onChange={(event) => patchForm({ enabled: event.target.checked })}
            />
            {t('retention.autoEnabledLabel')}
          </label>
          <label className="check-row">
            <input
              type="checkbox"
              checked={form.preserve_pinned}
              onChange={(event) => patchForm({ preserve_pinned: event.target.checked })}
            />
            {t('retention.preservePinned')}
          </label>
        </div>

        <div style={{ marginBottom: '1rem' }}>
          <span className="microcopy">{t('retention.quickPresets')}</span>
          <div className="action-row wrap-actions" style={{ marginTop: '0.4rem' }}>
            {PRESET_DAYS.map((days) => (
              <button
                key={days}
                type="button"
                className={form.events_retention_days === days ? 'primary-button' : 'ghost-button'}
                onClick={() => applyPresetToJournal(days)}
              >
                {days}
              </button>
            ))}
            <button
              type="button"
              className="ghost-button"
              onClick={() => applyPresetToAll(form.events_retention_days)}
            >
              {t('retention.applyAllPresets', { days: form.events_retention_days })}
            </button>
          </div>
        </div>

        <div className="form-grid dense-form-grid" style={{ marginBottom: '1.25rem' }}>
          <label>
            {t('retention.daysEvents')}
            <input
              type="number"
              min={1}
              max={3650}
              value={form.events_retention_days}
              onChange={(event) => patchForm({ events_retention_days: clampDays(event.target.value) })}
            />
          </label>
          <label>
            {t('retention.daysArtifacts')}
            <input
              type="number"
              min={1}
              max={3650}
              value={form.artifacts_retention_days}
              onChange={(event) => patchForm({ artifacts_retention_days: clampDays(event.target.value) })}
            />
          </label>
          <label>
            {t('retention.daysHealthChecks')}
            <input
              type="number"
              min={1}
              max={3650}
              value={form.health_checks_retention_days}
              onChange={(event) => patchForm({ health_checks_retention_days: clampDays(event.target.value) })}
            />
          </label>
          <label>
            {t('retention.daysQueue')}
            <input
              type="number"
              min={1}
              max={3650}
              value={form.queue_retention_days}
              onChange={(event) => patchForm({ queue_retention_days: clampDays(event.target.value) })}
            />
          </label>
          <label>
            {t('retention.daysAudit')}
            <input
              type="number"
              min={1}
              max={3650}
              value={form.audit_retention_days}
              onChange={(event) => patchForm({ audit_retention_days: clampDays(event.target.value) })}
            />
          </label>
          <label>
            {t('retention.autoIntervalHours')}
            <input
              type="number"
              min={1}
              max={720}
              value={form.auto_interval_hours}
              onChange={(event) => patchForm({ auto_interval_hours: clampDays(event.target.value, 1, 720) })}
            />
          </label>
        </div>

        <div style={{ marginBottom: '1rem' }}>
          <span className="microcopy">{t('retention.modeTitle')}</span>
          <div
            className="segmented-control"
            style={{ gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', marginTop: '0.4rem' }}
          >
            {(['all', 'partial'] as RetentionCleanupMode[]).map((mode) => (
              <button
                key={mode}
                type="button"
                className={form.cleanup_mode === mode ? 'active' : undefined}
                onClick={() => patchForm({ cleanup_mode: mode })}
              >
                {mode === 'all' ? t('retention.modeAll') : t('retention.modePartial')}
              </button>
            ))}
          </div>
        </div>

        <div className="form-grid dense-form-grid" style={{ marginBottom: '1rem' }}>
          <label>
            {t('retention.statusFilterLabel')}
            <select
              value={statusFilterValue}
              onChange={(event) =>
                patchForm({
                  event_statuses: event.target.value === 'completed_only' ? ['success', 'expired'] : [],
                })
              }
            >
              <option value="all">{t('retention.statusFilterAll')}</option>
              <option value="completed_only">{t('retention.statusFilterCompletedOnly')}</option>
            </select>
          </label>
        </div>

        <div className="metadata-grid compact-grid no-margin" style={{ marginBottom: '1.25rem' }}>
          {scopeRows.map((row) => {
            const fieldKey = SCOPE_KEY_MAP[row.scope];
            const checked = form.cleanup_mode === 'all' ? true : Boolean(form[fieldKey]);
            return (
              <article key={row.scope} className="builder-help-card">
                <label className="check-row">
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={form.cleanup_mode === 'all'}
                    onChange={(event) =>
                      patchForm({
                        [fieldKey]: event.target.checked,
                      } as Partial<RetentionPolicy>)
                    }
                  />
                  <strong>{row.label}</strong>
                </label>
                <span className="microcopy">
                  {t('retention.scopePreviewStats', {
                    total: row.total,
                    aged: row.aged,
                    selected: row.selected,
                  })}
                </span>
              </article>
            );
          })}
        </div>

        <div className="action-row wrap-actions">
          <button
            type="button"
            className="ghost-button"
            onClick={() => savePolicy.mutate()}
            disabled={savePolicy.isPending}
          >
            {t('retention.savePolicy')}
          </button>
          <button
            type="button"
            className="primary-button danger-button"
            onClick={() => setConfirmOpen(true)}
            disabled={cleanup.isPending || activeScopes.length === 0 || plannedTotal === 0}
          >
            {t('retention.runCleanup')} ({plannedTotal})
          </button>
        </div>

        {plannedTotal === 0 && (
          <p className="microcopy" style={{ marginTop: '0.75rem' }}>
            {t('retention.nothingSelected')}
          </p>
        )}

        {savePolicy.error && <ErrorState error={savePolicy.error} />}
        {cleanup.error && <ErrorState error={cleanup.error} />}
        {policySavedNotice && (
          <div className="success-note" style={{ marginTop: '0.75rem' }}>
            {t('retention.policySaved')}
          </div>
        )}
        {lastCleanupCount !== null && (
          <div className="success-note" style={{ marginTop: '0.75rem' }}>
            {t('retention.completed', { count: lastCleanupCount })}
          </div>
        )}
      </section>

      <ConfirmDialog
        open={confirmOpen}
        title={t('retention.confirmTitle')}
        description={t('retention.confirmDescription', { count: plannedTotal })}
        confirmLabel={t('retention.confirmButton')}
        cancelLabel={t('retention.cancel')}
        tone="danger"
        loading={cleanup.isPending}
        onConfirm={() => cleanup.mutate()}
        onCancel={() => setConfirmOpen(false)}
      />
    </div>
  );
}
