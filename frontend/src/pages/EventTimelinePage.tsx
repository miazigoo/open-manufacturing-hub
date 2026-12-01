import { useEffect, useMemo, useState } from 'react';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import { Artifact, ArtifactSummary, EventStep } from '../api/client';
import { artifactsApi } from '../api/artifacts';
import { eventsApi } from '../api/events';
import { ArtifactViewer } from '../components/ArtifactViewer';
import { DiffViewer } from '../components/DiffViewer';
import { EmptyState } from '../components/EmptyState';
import { ErrorState } from '../components/ErrorState';
import { JsonBlock } from '../components/JsonBlock';
import { LoadingState } from '../components/LoadingState';
import { ReplayActions } from '../components/ReplayActions';
import { StatusBadge } from '../components/StatusBadge';
import { TimelineStep } from '../components/TimelineStep';
import { errorHelp } from '../features/help/errorHelp';
import { useT } from '../i18n/useI18n';
import { formatDateTime, formatDuration } from '../utils';

export function EventTimelinePage() {
  const t = useT();
  const { eventId = '' } = useParams();
  const queryClient = useQueryClient();
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
  const [selectedArtifactId, setSelectedArtifactId] = useState<string | null>(null);
  const [diffBase, setDiffBase] = useState<Artifact | ArtifactSummary | null>(null);
  const [diffCompareId, setDiffCompareId] = useState('');
  const pages = useInfiniteQuery({
    queryKey: ['event-overview', eventId],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => eventsApi.overview(eventId, { brief: true, before: pageParam }, { signal }),
    getNextPageParam: (last) => last.next_runs_cursor ?? undefined,
    enabled: Boolean(eventId),
  });
  const overview = pages.data?.pages[0];
  const runs = useMemo(() => pages.data?.pages.flatMap((page) => page.runs) ?? [], [pages.data]);
  const [compareRunId, setCompareRunId] = useState('');
  const diff = useQuery({
    queryKey: ['artifact-diff', diffBase?.id, diffCompareId],
    queryFn: () => artifactsApi.diff(diffBase?.id ?? '', diffCompareId),
    enabled: Boolean(diffBase?.id && diffCompareId),
  });

  const pinMutation = useMutation({
    mutationFn: () => overview?.event.pinned ? eventsApi.unpin(eventId) : eventsApi.pin(eventId),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['event-overview', eventId] }),
  });

  const activeId = runs.find((run) => run.id === selectedRunId)?.id ?? runs[0]?.id;
  const metadata = useQuery({
    queryKey: ['run-metadata', eventId, activeId],
    queryFn: ({ signal }) => eventsApi.runMetadata(eventId, activeId!, signal),
    enabled: Boolean(activeId),
  });
  const selectedRun = metadata.data ?? null;
  const compareId = compareRunId || activeId;
  const comparison = useQuery({
    queryKey: ['run-metadata', eventId, compareId],
    queryFn: ({ signal }) => eventsApi.runMetadata(eventId, compareId!, signal),
    enabled: Boolean(diffBase && compareId),
  });

  const selectedStep: EventStep | null = useMemo(() => {
    if (!selectedRun?.steps.length) return null;
    return selectedRun.steps.find((step) => step.id === selectedStepId) ?? selectedRun.steps[0] ?? null;
  }, [selectedRun, selectedStepId]);

  const selectedArtifact: Artifact | ArtifactSummary | null = useMemo(() => {
    const artifacts = selectedStep?.artifacts ?? [];
    return artifacts.find((artifact) => artifact.id === selectedArtifactId) ?? artifacts[0] ?? null;
  }, [selectedStep, selectedArtifactId]);

  useEffect(() => {
    const artifacts = selectedStep?.artifacts ?? [];
    if (!artifacts.length) {
      if (selectedArtifactId !== null) setSelectedArtifactId(null);
      return;
    }
    if (!selectedArtifactId || !artifacts.some((artifact) => artifact.id === selectedArtifactId)) {
      setSelectedArtifactId(artifacts[0].id);
    }
  }, [selectedStep, selectedArtifactId]);

  const allArtifacts = comparison.data?.artifacts ?? [];
  const requestArtifact = selectedStep?.artifacts.find((artifact) => artifact.artifact_type === 'outgoing_request' || artifact.artifact_type === 'dry_run_request') ?? null;
  const responseArtifact = selectedStep?.artifacts.find((artifact) => artifact.artifact_type === 'incoming_response') ?? null;
  const externalErrorArtifact = selectedStep?.artifacts.find((artifact) => artifact.artifact_type === 'external_error') ?? null;

  if (pages.isLoading) return <LoadingState label={t('timeline.loading')} />;
  if (pages.error && !overview) return <ErrorState error={pages.error} />;
  if (!overview) return <EmptyState title={t('timeline.notFound')} />;

  const { event } = overview;
  const failedStep = selectedRun?.steps.find((step) => step.status === 'failed');
  const selectedErrorHelp = errorHelp(selectedStep?.error_code ?? failedStep?.error_code);

  return (
    <div className="timeline-page">
      <header className="timeline-hero">
        <div>
          <Link className="ghost-link" to="/events">← {t('nav.events')}</Link>
          <span className="eyebrow">{t('timeline.eyebrow')}</span>
          <h1>{event.event_type} <span>#{event.entity_id ?? event.id.slice(0, 8)}</span></h1>
          <div className="hero-meta">
            <StatusBadge status={event.status} />
            <span>{event.source_system} → {event.target_system ?? t('common.unknown')}</span>
            <span>{t('events.correlationId')}: <strong>{event.correlation_id ?? '—'}</strong></span>
            <span>{t('timeline.pinned')}: <strong>{event.pinned ? t('common.yes') : t('common.no')}</strong></span>
          </div>
        </div>
        <button className="primary-button" onClick={() => pinMutation.mutate()}>{event.pinned ? t('timeline.unpin') : t('timeline.pin')}</button>
      </header>

      {overview.queue_item && (
        <section className="panel queue-timeline-panel">
          <div className="panel-toolbar">
            <div><span className="eyebrow">Queue Item</span><h2>Runtime processing state</h2></div>
            <StatusBadge status={overview.queue_item.status} label={overview.queue_item.status} />
          </div>
          <div className="metadata-grid compact-grid no-margin">
            <span>Attempts<strong>{overview.queue_item.attempts}/{overview.queue_item.max_attempts}</strong></span>
            <span>Next retry<strong>{overview.queue_item.next_retry_at ?? '—'}</strong></span>
            <span>Locked by<strong>{overview.queue_item.locked_by ?? '—'}</strong></span>
          </div>
          {overview.queue_item.last_error && <div className="error-state compact">{overview.queue_item.last_error}</div>}
        </section>
      )}

      <div className="timeline-layout">
        <aside className="run-rail" data-tour="timeline-runs">
          <h2>{t('timeline.runs')}</h2>
          {runs.map((run) => (
            <button
              key={run.id}
              className={`run-card ${run.id === selectedRun?.id ? 'selected' : ''}`}
              onClick={() => {
                setSelectedRunId(run.id);
                setSelectedStepId(null);
                setSelectedArtifactId(null);
              }}
            >
              <span>{t('timeline.run', { number: run.run_number })}</span>
              <strong>{run.mode.replaceAll('_', ' ')}</strong>
              <small>{formatDateTime(run.started_at)} · {formatDuration(run.started_at, run.finished_at)}</small>
              <StatusBadge status={run.status} compact />
            </button>
          ))}
          {pages.hasNextPage && (
            <button
              className="ghost-button"
              style={{ width: '100%', marginTop: '0.5rem', marginBottom: '0.5rem' }}
              onClick={() => void pages.fetchNextPage()}
              disabled={pages.isFetchingNextPage}
            >
              {pages.isFetchingNextPage ? t('common.loading') : 'Показать более ранние запуски'}
            </button>
          )}
          {pages.isFetchNextPageError && <ErrorState error={pages.error} />}
          {selectedRun && (
            <ReplayActions
              key={event.id}
              eventId={event.id}
              selectedRun={selectedRun}
              selectedStep={selectedStep}
              selectedArtifact={selectedArtifact}
              onReplayCreated={() => {
                setSelectedRunId(null);
                setSelectedStepId(null);
                setSelectedArtifactId(null);
              }}
            />
          )}
        </aside>

        <section className="timeline-main" data-tour="timeline-steps">
          {metadata.isLoading ? <LoadingState /> : metadata.error ? <ErrorState error={metadata.error} /> : selectedRun ? (
            <>
              <div className="run-header">
                <div>
                  <h2>{t('timeline.run', { number: selectedRun.run_number })} · {selectedRun.mode}</h2>
                  <p>{formatDateTime(selectedRun.started_at)} · {t('timeline.duration')} {formatDuration(selectedRun.started_at, selectedRun.finished_at)}</p>
                  <p>{selectedRun.workflow_name ? `${selectedRun.workflow_name} v${selectedRun.workflow_version ?? 1}` : t('timeline.legacyPipeline')} · {t('nav.mappings')} {Object.keys(selectedRun.mapping_versions_json ?? {}).length}</p>
                </div>
                <StatusBadge status={selectedRun.status} />
              </div>
              <div className="step-rail">
                {selectedRun.steps.map((step) => (
                  <TimelineStep
                    key={step.id}
                    step={step}
                    selected={step.id === selectedStep?.id}
                    onSelect={() => {
                      setSelectedStepId(step.id);
                      setSelectedArtifactId(null);
                    }}
                  />
                ))}
              </div>
              {failedStep && (
                <div className="error-callout">
                  <strong>{failedStep.human_title ?? failedStep.error_code}</strong>
                  <span>{failedStep.human_summary ?? failedStep.error_message}</span>
                </div>
              )}
              {selectedStep && (
                <div className="step-detail-card">
                  <div className="panel-toolbar">
                    <div>
                      <span className="eyebrow">{t('timeline.selectedStep')}</span>
                      <h2>{selectedStep.step_name}</h2>
                    </div>
                    <StatusBadge status={selectedStep.status} />
                  </div>
                  <div className="metadata-grid compact-grid">
                    <span>{t('timeline.order')}<strong>{selectedStep.step_order}</strong></span>
                    <span>{t('incidents.errorCode')}<strong>{selectedStep.error_code ?? '—'}</strong></span>
                    <span>{t('timeline.artifacts')}<strong>{selectedStep.artifacts.length}</strong></span>
                  </div>
                  {selectedStep.status === 'failed' && (
                    <section className="external-error-panel">
                      <div className="panel-toolbar">
                        <div>
                          <span className="eyebrow">{t('timeline.externalError')}</span>
                          <h3>{selectedStep.human_title ?? selectedStep.error_code ?? t('common.unknownError')}</h3>
                        </div>
                        <StatusBadge status="failed" />
                      </div>
                      <div className="error-section-grid">
                        <article><span>{t('timeline.summary')}</span><p>{selectedStep.human_summary ?? selectedStep.error_message ?? '—'}</p></article>
                        <article><span>{t('timeline.normalized')}</span><p><strong>{selectedStep.error_code ?? '—'}</strong><br />{selectedStep.error_message ?? '—'}</p></article>
                        <article><span>{t('timeline.hint')}</span><p>{selectedStep.hint ?? '—'}</p></article>
                      </div>
                      {selectedStep.external_error && (
                        <div className="external-response-card">
                          <div className="metadata-grid compact-grid no-margin">
                            <span>HTTP<strong>{selectedStep.external_error.http_status ?? '—'}</strong></span>
                            <span>{t('common.type')}<strong>{selectedStep.external_error.response_content_type ?? '—'}</strong></span>
                            <span>{t('common.hash')}<strong className="mono">{selectedStep.external_error.response_body_sha256?.slice(0, 12) ?? '—'}</strong></span>
                          </div>
                          <pre>{selectedStep.external_error.response_body_preview ?? selectedStep.external_error.external_error_message ?? selectedStep.external_error.normalized_message}</pre>
                        </div>
                      )}
                      <div className="artifact-quick-grid">
                        {externalErrorArtifact && <ArtifactViewer key={externalErrorArtifact.id} artifact={externalErrorArtifact} />}
                        {requestArtifact && <ArtifactViewer key={requestArtifact.id} artifact={requestArtifact} />}
                        {responseArtifact && <ArtifactViewer key={responseArtifact.id} artifact={responseArtifact} />}
                      </div>
                      {selectedErrorHelp && (
                        <div className="timeline-help-card">
                          <h3>{selectedErrorHelp.title}</h3>
                          <ul>{selectedErrorHelp.checks.map((item) => <li key={item}>{item}</li>)}</ul>
                          <Link className="primary-link" to={selectedErrorHelp.docsUrl}>Open troubleshooting docs</Link>
                        </div>
                      )}
                    </section>
                  )}
                  <div className="artifact-tabs">
                    {selectedStep.artifacts.map((artifact) => (
                      <button
                        key={artifact.id}
                        className={artifact.id === selectedArtifact?.id ? 'active' : ''}
                        onClick={() => setSelectedArtifactId(artifact.id)}
                      >
                        {artifact.name}
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </>
          ) : <EmptyState title={t('timeline.noRuns')} detail={t('timeline.noRunsDetail')} />}
        </section>

        <aside className="artifact-column" data-tour="timeline-artifacts">
          <ArtifactViewer key={selectedArtifact?.id} artifact={selectedArtifact} onDiff={(artifact) => setDiffBase(artifact)} />
          {diffBase && (
            <section className="panel diff-selector">
              <div className="panel-toolbar">
                <h3>{t('timeline.compareArtifact')}</h3>
                <button className="ghost-button" onClick={() => setDiffBase(null)}>{t('replay.close')}</button>
              </div>
              <select aria-label={t('timeline.runs')} value={compareId ?? ''} onChange={(e) => { setCompareRunId(e.target.value); setDiffCompareId(''); }}>
                {runs.map((run) => <option key={run.id} value={run.id}>{t('timeline.run', { number: run.run_number })}</option>)}
              </select>
              <select value={diffCompareId} onChange={(event) => setDiffCompareId(event.target.value)}>
                <option value="">{t('timeline.selectArtifact')}</option>
                {allArtifacts.filter((artifact) => artifact.id !== diffBase.id).map((artifact) => (
                  <option key={artifact.id} value={artifact.id}>{artifact.name} · {artifact.artifact_type}</option>
                ))}
              </select>
              {diff.isLoading ? <LoadingState label={t('timeline.computingDiff')} /> : <DiffViewer diff={diff.data ?? null} />}
            </section>
          )}
        </aside>
      </div>
    </div>
  );
}
