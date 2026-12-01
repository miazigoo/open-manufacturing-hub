import { useEffect, useRef, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Artifact, ArtifactSummary, EventRun, EventStep, asJson } from '../api/client';
import { artifactsApi } from '../api/artifacts';
import { replayApi } from '../api/replay';
import { useT } from '../i18n/useI18n';
import { CodeEditor } from './CodeEditor';
import { LoadingState } from './LoadingState';

interface ReplayActionsProps {
  eventId: string;
  selectedRun: EventRun | null;
  selectedStep: EventStep | null;
  selectedArtifact: Artifact | ArtifactSummary | null;
  onReplayCreated?: () => void;
}

export function ReplayActions({ eventId, selectedRun, selectedStep, selectedArtifact, onReplayCreated }: ReplayActionsProps) {
  const t = useT();
  const queryClient = useQueryClient();
  const [editorOpen, setEditorOpen] = useState(false);
  const [isLoadingArtifact, setIsLoadingArtifact] = useState(false);
  const [jsonDraft, setJsonDraft] = useState('');
  const [startStep, setStartStep] = useState('validate');
  const [message, setMessage] = useState<string | null>(null);
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const [draftError, setDraftError] = useState<string | null>(null);
  const selectedArtifactIdRef = useRef<string | null>(selectedArtifact?.id ?? null);
  const fetchCounterRef = useRef(0);

  selectedArtifactIdRef.current = selectedArtifact?.id ?? null;

  useEffect(() => {
    setArtifactError(null);
    setDraftError(null);
    setEditorOpen(false);
  }, [selectedArtifact?.id]);

  function refresh() {
    queryClient.invalidateQueries({ queryKey: ['event-overview', eventId] });
    queryClient.invalidateQueries({ queryKey: ['run-metadata', eventId] });
    queryClient.invalidateQueries({ queryKey: ['timeline', eventId] });
    queryClient.invalidateQueries({ queryKey: ['events-journal'] });
    queryClient.invalidateQueries({ queryKey: ['dashboard-summary'] });
    queryClient.invalidateQueries({ queryKey: ['events'] });
  }

  const fullReplay = useMutation({
    mutationFn: () => replayApi.full(eventId),
    onSuccess: () => {
      setMessage(t('replay.fullCreated'));
      onReplayCreated?.();
      refresh();
    },
  });
  const dryRun = useMutation({
    mutationFn: () => replayApi.dryRun(eventId),
    onSuccess: () => {
      setMessage(t('replay.dryRunCompleted'));
      onReplayCreated?.();
      refresh();
    },
  });
  const fromStep = useMutation({
    mutationFn: () => replayApi.fromStep(selectedRun?.id ?? '', selectedStep?.step_name ?? ''),
    onSuccess: () => {
      setMessage(t('replay.fromStepCreated', { step: selectedStep?.step_name ?? '' }));
      onReplayCreated?.();
      refresh();
    },
  });
  const editReplay = useMutation({
    mutationFn: ({ artifactId, payload }: { artifactId: string; payload: Record<string, unknown> }) =>
      replayApi.editReplay(artifactId, payload, startStep),
    onSuccess: () => {
      setMessage(t('replay.editedCreated'));
      setDraftError(null);
      setEditorOpen(false);
      onReplayCreated?.();
      refresh();
    },
  });

  async function openEditor() {
    if (!selectedArtifact) return;
    const requestedArtifactId = selectedArtifact.id;
    const requestSeq = ++fetchCounterRef.current;
    setArtifactError(null);
    setDraftError(null);
    setIsLoadingArtifact(true);
    try {
      const fullArtifact = await queryClient.fetchQuery({
        queryKey: ['artifact-content', requestedArtifactId],
        queryFn: () => artifactsApi.get(requestedArtifactId),
        staleTime: 60_000,
      });
      if (fetchCounterRef.current !== requestSeq || selectedArtifactIdRef.current !== requestedArtifactId) {
        return;
      }
      if (fullArtifact.content_json == null) {
        throw new Error('Artifact does not contain editable JSON payload.');
      }
      setJsonDraft(asJson(fullArtifact.content_json));
      setEditorOpen(true);
    } catch (err) {
      if (fetchCounterRef.current === requestSeq && selectedArtifactIdRef.current === requestedArtifactId) {
        setArtifactError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (fetchCounterRef.current === requestSeq) {
        setIsLoadingArtifact(false);
      }
    }
  }

  function submitEditedReplay() {
    if (!selectedArtifact) {
      setDraftError(t('replay.selectArtifact'));
      return;
    }
    try {
      const parsed = JSON.parse(jsonDraft);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        setDraftError('Expected a JSON object.');
        return;
      }
      setDraftError(null);
      editReplay.mutate({ artifactId: selectedArtifact.id, payload: parsed as Record<string, unknown> });
    } catch (err) {
      setDraftError(err instanceof Error ? err.message : String(err));
    }
  }

  const mutationError = [fullReplay, dryRun, fromStep, editReplay].find((mutation) => mutation.isError)?.error;

  return (
    <section className="action-panel">
      <div>
        <span className="eyebrow">{t('replay.eyebrow')}</span>
        <h3>{t('replay.title')}</h3>
      </div>
      <div className="action-row">
        <button className="primary-button" onClick={() => fullReplay.mutate()} disabled={fullReplay.isPending}>{t('replay.replay')}</button>
        <button className="ghost-button" onClick={() => fromStep.mutate()} disabled={!selectedRun || !selectedStep || fromStep.isPending}>{t('replay.fromStep')}</button>
        <button className="ghost-button" onClick={openEditor} disabled={!selectedArtifact || isLoadingArtifact}>
          {isLoadingArtifact ? t('common.loading') : t('replay.edit')}
        </button>
        <button className="ghost-button" onClick={() => dryRun.mutate()} disabled={dryRun.isPending}>{t('replay.dryRun')}</button>
      </div>
      {isLoadingArtifact && <LoadingState label={t('common.loading')} />}
      {message && <div className="success-note">{message}</div>}
      {artifactError && (
        <div className="error-state compact action-row wrap-actions">
          <span>{artifactError}</span>
          <button type="button" className="ghost-button" onClick={openEditor} disabled={isLoadingArtifact || !selectedArtifact}>
            Повторить чтение
          </button>
        </div>
      )}
      {mutationError instanceof Error && (
        <div className="error-state compact">{mutationError.message}</div>
      )}
      {editorOpen && selectedArtifact && (
        <div className="editor-drawer">
          <div className="panel-toolbar">
            <div><h3>{t('replay.editJson')}</h3><span className="microcopy">{selectedArtifact.name}</span></div>
            <button className="ghost-button" onClick={() => setEditorOpen(false)}>{t('replay.close')}</button>
          </div>
          <label className="field-label">{t('replay.startFromStep')}<input value={startStep} onChange={(event) => setStartStep(event.target.value)} /></label>
          <CodeEditor
            value={jsonDraft}
            onChange={(value) => {
              setJsonDraft(value);
              setDraftError(null);
            }}
            language="json"
            minRows={10}
          />
          {draftError && <div className="error-state compact">{draftError}</div>}
          <button
            className="primary-button"
            onClick={submitEditedReplay}
            disabled={editReplay.isPending || isLoadingArtifact || !jsonDraft.trim()}
          >
            {editReplay.isPending ? t('common.loading') : t('replay.submitEdited')}
          </button>
        </div>
      )}
    </section>
  );
}
