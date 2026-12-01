import { FormEvent, useState } from 'react';
import { Link, useLocation, useParams, useSearchParams } from 'react-router-dom';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { asJson } from '../api/client';
import { enterpriseRuntimeApi } from '../api/enterpriseRuntime';
import type { QueueMessage, QueueMessageSummary, QueueStatus } from '../api/enterpriseRuntime';
import { CodeEditor } from '../components/CodeEditor';
import { EmptyState } from '../components/EmptyState';
import { ErrorState } from '../components/ErrorState';
import { JsonBlock } from '../components/JsonBlock';
import { LoadingState } from '../components/LoadingState';
import { StatusBadge } from '../components/StatusBadge';
import { useI18n } from '../i18n/useI18n';

type RuntimeView = 'queue' | 'dlq' | 'monitor' | 'objects' | 'resolvers' | 'transforms' | 'rules';

const titleKeys: Record<RuntimeView, { title: string; subtitle: string }> = {
  queue: { title: 'queueTitle', subtitle: 'queueSubtitle' },
  dlq: { title: 'dlqTitle', subtitle: 'dlqSubtitle' },
  monitor: { title: 'monitorTitle', subtitle: 'monitorSubtitle' },
  objects: { title: 'objectsTitle', subtitle: 'objectsSubtitle' },
  resolvers: { title: 'resolversTitle', subtitle: 'resolversSubtitle' },
  transforms: { title: 'transformsTitle', subtitle: 'transformsSubtitle' },
  rules: { title: 'rulesTitle', subtitle: 'rulesSubtitle' },
};

const runtimeQueryKeys = ['runtime-queue', 'runtime-dlq', 'runtime-monitor', 'runtime-objects', 'runtime-resolvers', 'runtime-transforms', 'runtime-rules', 'runtime-cache'];

function parseObject(value: string, label: string): Record<string, unknown> {
  const parsed = JSON.parse(value || '{}') as unknown;
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error(`${label} must be a JSON object.`);
  return parsed as Record<string, unknown>;
}

function queueTone(status: QueueStatus) {
  if (status === 'completed') return 'ok';
  if (status === 'failed' || status === 'dlq') return 'error';
  if (status === 'retry_waiting') return 'retry_waiting';
  if (status === 'processing') return 'processing';
  if (status === 'cancelled') return 'cancelled';
  return 'pending';
}

export function EnterpriseRuntimePage({ view }: { view: RuntimeView }) {
  const queryClient = useQueryClient();
  const { t } = useI18n();
  const [result, setResult] = useState<unknown>(null);
  const install = useMutation({
    mutationFn: enterpriseRuntimeApi.installPresets,
    onSuccess: (data) => {
      setResult(data);
      runtimeQueryKeys.forEach((key) => queryClient.invalidateQueries({ queryKey: [key] }));
    },
  });
  const meta = titleKeys[view];

  return (
    <div className="page-stack enterprise-runtime-page">
      <section className="page-header enterprise-hero">
        <span className="eyebrow">{t('integration.enterprisePolish.enterpriseRuntime')}</span>
        <h1>{t(`integration.enterprisePolish.${meta.title}`)}</h1>
        <p>{t(`integration.enterprisePolish.${meta.subtitle}`)}</p>
        <div className="hero-meta">
          <button className="primary-button" onClick={() => install.mutate()} disabled={install.isPending}>{t('integration.enterprisePolish.installPresets')}</button>
          <span className="microcopy">{t('integration.enterprisePolish.runtimeStack')}</span>
        </div>
        {install.error instanceof Error && <div className="error-state compact">{install.error.message}</div>}
      </section>

      {view === 'queue' && <QueuePanel onResult={setResult} />}
      {view === 'dlq' && <DlqPanel onResult={setResult} />}
      {view === 'monitor' && <MonitorPanel />}
      {view === 'objects' && <ObjectsPanel />}
      {view === 'resolvers' && <ResolversPanel onResult={setResult} />}
      {view === 'transforms' && <TransformsPanel onResult={setResult} />}
      {view === 'rules' && <RulesPanel onResult={setResult} />}

      {result !== null && <JsonBlock title={t('integration.enterprisePolish.runtimeResult')} value={(result as Record<string, unknown>) ?? {}} searchable={false} />}
    </div>
  );
}

function useQueuePageNavigation() {
  const [searchParams, setSearchParams] = useSearchParams();
  const currentCursor = searchParams.get('cursor');
  const location = useLocation();
  const cursorHistory: string[] = location.state?.queueCursors ?? [];
  function movePage(cursor: string | null, history: string[]) {
    const next = new URLSearchParams(searchParams);
    if (cursor) next.set('cursor', cursor);
    else next.delete('cursor');
    setSearchParams(next, { state: { queueCursors: history } });
  }
  return { searchParams, setSearchParams, currentCursor, cursorHistory, movePage };
}

function QueuePanel({ onResult }: { onResult: (value: unknown) => void }) {
  const queryClient = useQueryClient();
  const { searchParams, setSearchParams, currentCursor, cursorHistory, movePage } = useQueuePageNavigation();
  const status = (searchParams.get('status') || '') as QueueStatus | '';
  const sort = searchParams.get('sort') || 'priority';

  const queue = useQuery({
    queryKey: ['runtime-queue-page', { status, sort, cursor: currentCursor }],
    queryFn: ({ signal }) => enterpriseRuntimeApi.queuePage({ status, sort, limit: 50, cursor: currentCursor }, { signal }),
    placeholderData: keepPreviousData,
  });
  const [form, setForm] = useState({ business_object: 'SalesOrder', operation: 'ship', priority: '50', payload_json: asJson({ order_id: 'SO-1001', warehouse_id: 'MAIN' }) });
  const [formError, setFormError] = useState<string | null>(null);
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['runtime-queue'] });
    queryClient.invalidateQueries({ queryKey: ['runtime-queue-page'] });
    queryClient.invalidateQueries({ queryKey: ['runtime-monitor'] });
  };
  const create = useMutation({ mutationFn: enterpriseRuntimeApi.createQueue, onSuccess: (data) => { onResult(data); refresh(); } });
  const processOnce = useMutation({ mutationFn: enterpriseRuntimeApi.processOnce, onSuccess: (data) => { onResult(data); refresh(); queryClient.invalidateQueries({ queryKey: ['runtime-dlq'] }); queryClient.invalidateQueries({ queryKey: ['runtime-dlq-page'] }); } });
  const processBatch = useMutation({ mutationFn: () => enterpriseRuntimeApi.processBatch(10), onSuccess: (data) => { onResult(data); refresh(); queryClient.invalidateQueries({ queryKey: ['runtime-dlq'] }); queryClient.invalidateQueries({ queryKey: ['runtime-dlq-page'] }); } });
  const retryNow = useMutation({ mutationFn: enterpriseRuntimeApi.retryNow, onSuccess: (data) => { onResult(data); refresh(); } });
  const cancel = useMutation({ mutationFn: enterpriseRuntimeApi.cancelQueue, onSuccess: (data) => { onResult(data); refresh(); } });
  const unlock = useMutation({ mutationFn: enterpriseRuntimeApi.unlockQueue, onSuccess: (data) => { onResult(data); refresh(); } });
  const dlq = useMutation({ mutationFn: (id: string) => enterpriseRuntimeApi.moveToDlq(id, 'Manual operator escalation'), onSuccess: (data) => { onResult(data); refresh(); queryClient.invalidateQueries({ queryKey: ['runtime-dlq'] }); queryClient.invalidateQueries({ queryKey: ['runtime-dlq-page'] }); } });

  const handleFilterChange = (newStatus: QueueStatus | '', newSort: string) => {
    const next = new URLSearchParams(searchParams);
    next.delete('cursor');
    if (newStatus) next.set('status', newStatus); else next.delete('status');
    if (newSort && newSort !== 'priority') next.set('sort', newSort); else next.delete('sort');
    setSearchParams(next);
  };

  if (queue.isLoading) return <LoadingState label="Loading queue" />;
  if (queue.error) return <ErrorState error={queue.error} />;

  function submit(event: FormEvent) {
    event.preventDefault();
    setFormError(null);
    try {
      create.mutate({ business_object: form.business_object, operation: form.operation, priority: Number(form.priority) || 100, payload_json: parseObject(form.payload_json, 'Payload') });
    } catch (error) {
      setFormError(error instanceof Error ? error.message : 'Payload JSON is invalid.');
    }
  }

  const rows = queue.data?.items ?? [];
  const actionError = create.error ?? processOnce.error ?? processBatch.error ?? retryNow.error ?? cancel.error ?? unlock.error ?? dlq.error;

  return (
    <section className="runtime-grid">
      <form className="panel stack-form runtime-control-card" onSubmit={submit}>
        <span className="eyebrow">Manual enqueue</span>
        <h2>Create queue message</h2>
        <label className="field-label">Business object<input value={form.business_object} onChange={(event) => setForm({ ...form, business_object: event.target.value })} /></label>
        <label className="field-label">Operation<input value={form.operation} onChange={(event) => setForm({ ...form, operation: event.target.value })} /></label>
        <label className="field-label">Priority<input value={form.priority} onChange={(event) => setForm({ ...form, priority: event.target.value })} /></label>
        <label className="field-label">Payload JSON<CodeEditor value={form.payload_json} onChange={(value) => setForm({ ...form, payload_json: value })} language="json" minRows={7} /></label>
        {formError && <div className="error-state compact">{formError}</div>}
        {actionError instanceof Error && <div className="error-state compact">{actionError.message}</div>}
        <button className="primary-button" disabled={create.isPending}>Create message</button>
      </form>

      <section className="table-panel runtime-table-panel">
        <div className="panel-toolbar"><h2>Queue messages</h2><div className="toolbar-actions"><button className="primary-button" onClick={() => processOnce.mutate()} disabled={processOnce.isPending}>Process once</button><button className="ghost-button" onClick={() => processBatch.mutate()} disabled={processBatch.isPending}>Process batch</button><span className="microcopy">{rows.length} on page</span></div></div>
        <div className="filter-bar"><label className="field-label">Status<select value={status} onChange={(event) => handleFilterChange(event.target.value as QueueStatus | '', sort)}><option value="">All</option><option value="waiting">waiting</option><option value="processing">processing</option><option value="retry_waiting">retry waiting</option><option value="dlq">dlq</option><option value="failed">failed</option><option value="completed">completed</option><option value="cancelled">cancelled</option></select></label><label className="field-label">Sort<select value={sort} onChange={(event) => handleFilterChange(status, event.target.value)}><option value="priority">priority</option><option value="created_at">created</option><option value="next_retry_at">next retry</option><option value="attempts">attempts</option></select></label></div>
        {rows.length === 0 ? <EmptyState title="Queue is empty" detail="Incoming integration requests will appear here after endpoints receive data." actions={<><Link className="primary-button" to="/test-console">Send test request</Link><Link className="ghost-button" to="/docs/core/start/concepts">Learn about Queue</Link></>} /> : <QueueTable rows={rows} onRetry={(id) => retryNow.mutate(id)} onCancel={(id) => cancel.mutate(id)} onUnlock={(id) => unlock.mutate(id)} onDlq={(id) => dlq.mutate(id)} pending={retryNow.isPending || cancel.isPending || unlock.isPending || dlq.isPending} />}
        <div className="pagination-bar" style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', marginTop: '1rem' }}>
          <button
            className="ghost-button"
            disabled={cursorHistory.length === 0 && !currentCursor}
            onClick={() => {
              if (cursorHistory.length === 0) {
                movePage(null, []);
                return;
              }
              const newHistory = [...cursorHistory];
              const prev = newHistory.pop() ?? null;
              movePage(prev || null, newHistory);
            }}
          >
            ‹ Назад
          </button>
          <button
            className="ghost-button"
            disabled={!queue.data?.has_more}
            onClick={() => {
              if (queue.data?.next_cursor) {
                movePage(queue.data.next_cursor, [...cursorHistory, currentCursor ?? '']);
              }
            }}
          >
            Далее ›
          </button>
          <span className="microcopy">
            {cursorHistory.length > 0 ? `Страница ${cursorHistory.length + 1}` : 'Первая страница'}
          </span>
        </div>
      </section>
    </section>
  );
}

function QueueTable({ rows, onRetry, onCancel, onUnlock, onDlq, pending }: { rows: QueueMessageSummary[]; onRetry: (id: string) => void; onCancel: (id: string) => void; onUnlock: (id: string) => void; onDlq: (id: string) => void; pending: boolean }) {
  return (
    <table>
      <thead><tr><th>Status</th><th>Object</th><th>Source → Target</th><th>Attempts</th><th>Next Retry</th><th>Error</th><th>Actions</th></tr></thead>
      <tbody>
        {rows.map((item) => (
          <tr key={item.id}>
            <td><StatusBadge status={queueTone(item.status)} label={item.status} /></td>
            <td><strong>{item.business_object}</strong><small>{item.operation} · {item.business_key ?? item.id}</small></td>
            <td>{item.source_system ?? '—'} → {item.target_system ?? '—'}</td>
            <td>{item.attempts}/{item.max_attempts}</td>
            <td>{item.next_retry_at ? new Date(item.next_retry_at).toLocaleString() : '—'}</td>
            <td>{item.last_error_message ?? item.last_error ?? '—'}<small>{item.current_step ?? ''}</small></td>
            <td><div className="action-row wrap-actions"><Link className="primary-link" to={`/runtime/queue/${item.id}`}>Details</Link>{item.timeline_link && <Link className="primary-link" to={item.timeline_link}>Timeline</Link>}<button className="ghost-button" disabled={pending} onClick={() => onRetry(item.id)}>Retry now</button><button className="ghost-button" disabled={pending} onClick={() => onUnlock(item.id)}>Unlock</button><button className="ghost-button" disabled={pending} onClick={() => onCancel(item.id)}>Cancel</button><button className="ghost-button danger" disabled={pending} onClick={() => onDlq(item.id)}>Move DLQ</button></div></td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function DlqPanel({ onResult }: { onResult: (value: unknown) => void }) {
  const queryClient = useQueryClient();
  const { searchParams, setSearchParams, currentCursor, cursorHistory, movePage } = useQueuePageNavigation();
  const includeArchived = searchParams.get('archived') === 'true';
  const [selectedDlqId, setSelectedDlqId] = useState<string | null>(null);

  const dlq = useQuery({
    queryKey: ['runtime-dlq-page', { includeArchived, cursor: currentCursor }],
    queryFn: ({ signal }) => enterpriseRuntimeApi.dlqPage({ include_archived: includeArchived, limit: 50, cursor: currentCursor }, { signal }),
    placeholderData: keepPreviousData,
  });
  const dlqDetails = useQuery({
    queryKey: ['runtime-dlq-item', selectedDlqId],
    queryFn: () => enterpriseRuntimeApi.dlqItem(selectedDlqId!),
    enabled: Boolean(selectedDlqId),
  });
  const retry = useMutation({ mutationFn: enterpriseRuntimeApi.retryDlq, onSuccess: (data) => { onResult(data); queryClient.invalidateQueries({ queryKey: ['runtime-dlq-page'] }); queryClient.invalidateQueries({ queryKey: ['runtime-queue'] }); queryClient.invalidateQueries({ queryKey: ['runtime-monitor'] }); } });
  const forceComplete = useMutation({ mutationFn: enterpriseRuntimeApi.forceCompleteDlq, onSuccess: (data) => { onResult(data); queryClient.invalidateQueries({ queryKey: ['runtime-dlq-page'] }); queryClient.invalidateQueries({ queryKey: ['runtime-queue'] }); queryClient.invalidateQueries({ queryKey: ['runtime-monitor'] }); } });
  const archive = useMutation({ mutationFn: enterpriseRuntimeApi.archiveDlq, onSuccess: (data) => { onResult(data); queryClient.invalidateQueries({ queryKey: ['runtime-dlq-page'] }); queryClient.invalidateQueries({ queryKey: ['runtime-monitor'] }); } });

  const toggleArchived = (checked: boolean) => {
    const next = new URLSearchParams(searchParams);
    next.delete('cursor');
    if (checked) next.set('archived', 'true'); else next.delete('archived');
    setSearchParams(next);
  };

  if (dlq.isLoading) return <LoadingState label="Loading DLQ" />;
  if (dlq.error) return <ErrorState error={dlq.error} />;
  const rows = dlq.data?.items ?? [];
  const actionError = retry.error ?? forceComplete.error ?? archive.error;
  return (
    <section className="table-panel runtime-table-panel">
      <div className="panel-toolbar">
        <h2>Dead letters</h2>
        <div className="toolbar-actions">
          <label className="checkbox-label" style={{ display: 'inline-flex', alignItems: 'center', gap: '0.5rem', cursor: 'pointer' }}>
            <input type="checkbox" checked={includeArchived} onChange={(e) => toggleArchived(e.target.checked)} />
            <span>Show archived</span>
          </label>
          <span className="microcopy">{rows.length} on page</span>
        </div>
      </div>
      {actionError instanceof Error && <div className="error-state compact">{actionError.message}</div>}
      {rows.length === 0 ? <EmptyState title="DLQ is empty" detail="Failed messages moved to dead letter queue will appear here with recovery actions." actions={<Link className="ghost-button" to="/docs/core/start/concepts">Learn recovery flow</Link>} /> : (
        <table>
          <thead><tr><th>Object</th><th>Reason</th><th>Attempts</th><th>Timeline</th><th>Actions</th></tr></thead>
          <tbody>{rows.map((item) => (
            <tr key={item.id}>
              <td><strong>{item.business_object}</strong><small>{item.operation}</small></td>
              <td>{item.reason}<small>{item.last_error}</small></td>
              <td>{item.attempts}</td>
              <td>{item.timeline_link ? <Link className="primary-link" to={item.timeline_link}>Timeline</Link> : '—'}</td>
              <td>
                <div className="action-row wrap-actions">
                  <button className="ghost-button" onClick={() => setSelectedDlqId(selectedDlqId === item.id ? null : item.id)}>
                    {selectedDlqId === item.id ? 'Hide payload' : 'Payload'}
                  </button>
                  <button className="ghost-button" disabled={retry.isPending} onClick={() => retry.mutate(item.id)}>Retry / Restore</button>
                  <button className="ghost-button" disabled={forceComplete.isPending} onClick={() => forceComplete.mutate(item.id)}>Force complete</button>
                  {!item.archived && <button className="ghost-button danger" disabled={archive.isPending} onClick={() => archive.mutate(item.id)}>Archive</button>}
                </div>
              </td>
            </tr>
          ))}</tbody>
        </table>
      )}
      <div className="pagination-bar" style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', marginTop: '1rem' }}>
        <button
          className="ghost-button"
          disabled={cursorHistory.length === 0 && !currentCursor}
          onClick={() => {
            if (cursorHistory.length === 0) {
              movePage(null, []);
              return;
            }
            const newHistory = [...cursorHistory];
            const prev = newHistory.pop() ?? null;
            movePage(prev || null, newHistory);
          }}
        >
          ‹ Назад
        </button>
        <button
          className="ghost-button"
          disabled={!dlq.data?.has_more}
          onClick={() => {
            if (dlq.data?.next_cursor) {
              movePage(dlq.data.next_cursor, [...cursorHistory, currentCursor ?? '']);
            }
          }}
        >
          Далее ›
        </button>
        <span className="microcopy">
          {cursorHistory.length > 0 ? `Страница ${cursorHistory.length + 1}` : 'Первая страница'}
        </span>
      </div>
      {selectedDlqId && (
        <div className="panel" style={{ marginTop: '1rem' }}>
          <div className="panel-toolbar">
            <h3>DLQ Payload inspection: {selectedDlqId}</h3>
            <button className="ghost-button" onClick={() => setSelectedDlqId(null)}>Close</button>
          </div>
          {dlqDetails.isLoading && <LoadingState label="Loading full payload..." />}
          {dlqDetails.error && <ErrorState error={dlqDetails.error} />}
          {dlqDetails.data && (
            <div className="flow-output-grid">
              <JsonBlock title="Current payload" value={dlqDetails.data.current_payload_json} searchable />
              <JsonBlock title="Original payload" value={dlqDetails.data.payload_json} searchable />
            </div>
          )}
        </div>
      )}
    </section>
  );
}

function MonitorPanel() {
  const monitor = useQuery({ queryKey: ['runtime-monitor'], queryFn: enterpriseRuntimeApi.monitor, refetchInterval: 10000 });
  const queue = useQuery({ queryKey: ['runtime-monitor-queue'], queryFn: () => enterpriseRuntimeApi.queuePage({ sort: 'created_at', limit: 20 }), refetchInterval: 10000 });
  if (monitor.isLoading && queue.isLoading) return <LoadingState label="Loading transaction monitor" />;
  const entries = Object.entries(monitor.data ?? {});
  const rows = queue.data?.items ?? [];
  return (
    <div className="page-stack">
      {monitor.error && <ErrorState error={monitor.error} />}
      {monitor.data && (
        <section className="metric-grid runtime-metrics">
          {entries.map(([key, value]) => (
            <article className={`metric-card ${key === 'dlq' || key === 'failed' ? 'bad' : key === 'retry_waiting' ? 'warn' : 'info'}`} key={key}>
              <span>{key}</span>
              <strong>{value}</strong>
            </article>
          ))}
        </section>
      )}
      <section className="table-panel runtime-table-panel">
        <div className="panel-toolbar">
          <h2>Transaction monitor</h2>
          <span className="microcopy">Queue-first runtime · latest 20</span>
        </div>
        {queue.error && <ErrorState error={queue.error} />}
        {queue.data && (
          <MonitorQueueTable rows={rows.slice(0, 20)} />
        )}
      </section>
    </div>
  );
}

function MonitorQueueTable({ rows }: { rows: QueueMessageSummary[] }) {
  return (
    <table>
      <thead><tr><th>Status</th><th>Object</th><th>Source → Target</th><th>Attempts</th><th>Next Retry</th><th>Error</th><th>Action</th></tr></thead>
      <tbody>
        {rows.map((item) => (
          <tr key={item.id}>
            <td><StatusBadge status={queueTone(item.status)} label={item.status} /></td>
            <td><strong>{item.business_object}</strong><small>{item.operation} · {item.business_key ?? item.id}</small></td>
            <td>{item.source_system ?? '—'} → {item.target_system ?? '—'}</td>
            <td>{item.attempts}/{item.max_attempts}</td>
            <td>{item.next_retry_at ? new Date(item.next_retry_at).toLocaleString() : '—'}</td>
            <td>{item.last_error_message ?? item.last_error ?? '—'}<small>{item.current_step ?? ''}</small></td>
            <td>
              <div className="action-row">
                <Link className="primary-link" to={`/runtime/queue/${item.id}`}>Открыть сообщение</Link>
                {item.timeline_link && <Link className="ghost-link" to={item.timeline_link}>Timeline</Link>}
              </div>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function ObjectsPanel() {
  const objects = useQuery({ queryKey: ['runtime-objects'], queryFn: enterpriseRuntimeApi.canonicalObjects });
  if (objects.isLoading) return <LoadingState label="Loading business objects" />;
  if (objects.error) return <ErrorState error={objects.error} />;
  const rows = objects.data ?? [];
  if (rows.length === 0) return <EmptyState title="No canonical objects" detail="Install enterprise presets to add Customer, Product, SalesOrder, Shipment, PrintJob and other canonical objects." />;
  return <section className="card-grid runtime-card-grid">{rows.map((item) => <article className="panel runtime-card" key={item.id}><span className="eyebrow">Canonical</span><h2>{item.name}</h2><p>{item.description}</p><JsonBlock title="Schema" value={item.schema_json} searchable={false} /></article>)}</section>;
}

function ResolversPanel({ onResult }: { onResult: (value: unknown) => void }) {
  const resolvers = useQuery({ queryKey: ['runtime-resolvers'], queryFn: enterpriseRuntimeApi.resolvers });
  const [payload, setPayload] = useState(asJson({ warehouse_id: 'MAIN' }));
  const [formError, setFormError] = useState<string | null>(null);
  const resolve = useMutation({ mutationFn: ({ id, input }: { id: string; input: Record<string, unknown> }) => enterpriseRuntimeApi.resolve(id, input), onSuccess: onResult });
  if (resolvers.isLoading) return <LoadingState label="Loading resolvers" />;
  if (resolvers.error) return <ErrorState error={resolvers.error} />;
  const rows = resolvers.data ?? [];
  function run(id: string) {
    setFormError(null);
    try { resolve.mutate({ id, input: parseObject(payload, 'Resolve input') }); }
    catch (error) { setFormError(error instanceof Error ? error.message : 'Resolve input is invalid.'); }
  }
  return (
    <section className="runtime-grid">
      <section className="panel stack-form runtime-control-card"><span className="eyebrow">Resolver input</span><h2>Resolve input</h2><CodeEditor value={payload} onChange={setPayload} language="json" minRows={7} />{formError && <div className="error-state compact">{formError}</div>}{resolve.error instanceof Error && <div className="error-state compact">{resolve.error.message}</div>}</section>
      {rows.length === 0 ? <EmptyState title="No resolvers" detail="Install enterprise presets to add ResolveCustomer, ResolveProduct, ResolveWarehouse and other resolvers." /> : <section className="card-grid runtime-card-grid">{rows.map((item) => <article className="panel runtime-card" key={item.id}><span className="eyebrow">{item.resolver_type}</span><h2>{item.name}</h2><p>{item.business_object}</p><button className="primary-button" disabled={resolve.isPending} onClick={() => run(item.id)}>Resolve</button><JsonBlock title="Config" value={item.config_json} searchable={false} /></article>)}</section>}
    </section>
  );
}

function TransformsPanel({ onResult }: { onResult: (value: unknown) => void }) {
  const transforms = useQuery({ queryKey: ['runtime-transforms'], queryFn: enterpriseRuntimeApi.transforms });
  const [value, setValue] = useState('  hello OMH  ');
  const apply = useMutation({ mutationFn: (name: string) => enterpriseRuntimeApi.applyTransform({ name, value, params: { old: 'OMH', new: 'Enterprise Runtime', separator: ' ' } }), onSuccess: onResult });
  if (transforms.isLoading) return <LoadingState label="Loading transforms" />;
  if (transforms.error) return <ErrorState error={transforms.error} />;
  return (
    <section className="page-stack">
      <section className="panel runtime-control-card"><label className="field-label">Input<input value={value} onChange={(event) => setValue(event.target.value)} /></label>{apply.error instanceof Error && <div className="error-state compact">{apply.error.message}</div>}</section>
      <section className="card-grid runtime-card-grid">{(transforms.data ?? []).map((item) => <article className="panel runtime-card" key={item.name}><h2>{item.name}</h2><p>{item.description}</p><button className="ghost-button" disabled={apply.isPending} onClick={() => apply.mutate(item.name)}>Apply</button></article>)}</section>
    </section>
  );
}

function RulesPanel({ onResult }: { onResult: (value: unknown) => void }) {
  const rules = useQuery({ queryKey: ['runtime-rules'], queryFn: enterpriseRuntimeApi.businessRules });
  const [payload, setPayload] = useState(asJson({ status: 'cancelled', order_id: 'SO-1001' }));
  const [formError, setFormError] = useState<string | null>(null);
  const runRule = useMutation({ mutationFn: ({ id, input }: { id: string; input: Record<string, unknown> }) => enterpriseRuntimeApi.runBusinessRule(id, input), onSuccess: onResult });
  if (rules.isLoading) return <LoadingState label="Loading business rules" />;
  if (rules.error) return <ErrorState error={rules.error} />;
  const rows = rules.data ?? [];
  function run(id: string) {
    setFormError(null);
    try { runRule.mutate({ id, input: parseObject(payload, 'Rule payload') }); }
    catch (error) { setFormError(error instanceof Error ? error.message : 'Rule payload is invalid.'); }
  }
  return (
    <section className="runtime-grid">
      <section className="panel stack-form runtime-control-card"><span className="eyebrow">Rule payload</span><h2>Run rule</h2><CodeEditor value={payload} onChange={setPayload} language="json" minRows={7} />{formError && <div className="error-state compact">{formError}</div>}{runRule.error instanceof Error && <div className="error-state compact">{runRule.error.message}</div>}</section>
      {rows.length === 0 ? <EmptyState title="No business rules" detail="Install enterprise presets to add the default operational rules." /> : <section className="card-grid runtime-card-grid">{rows.map((item) => <article className="panel runtime-card" key={item.id}><span className="eyebrow">{item.status}</span><h2>{item.name}</h2><p>{item.business_object ?? 'Any object'} · {item.operation ?? 'Any operation'}</p><button className="primary-button" disabled={runRule.isPending} onClick={() => run(item.id)}>Run rule</button><JsonBlock title="Rules" value={item.rules_json} searchable={false} /></article>)}</section>}
    </section>
  );
}

export const IntegrationQueuePage = () => <EnterpriseRuntimePage view="queue" />;
export const DeadLetterQueuePage = () => <EnterpriseRuntimePage view="dlq" />;
export const TransactionMonitorPage = () => <EnterpriseRuntimePage view="monitor" />;
export const BusinessObjectsPage = () => <EnterpriseRuntimePage view="objects" />;
export const ResolversPage = () => <EnterpriseRuntimePage view="resolvers" />;
export const TransformationLibraryPage = () => <EnterpriseRuntimePage view="transforms" />;
export const BusinessRulesPage = () => <EnterpriseRuntimePage view="rules" />;


export function QueueItemDetailsPage() {
  const { queueId } = useParams();
  const item = useQuery({ queryKey: ['runtime-queue-item', queueId], queryFn: () => enterpriseRuntimeApi.queueItem(queueId!), enabled: Boolean(queueId) });
  if (item.isLoading) return <LoadingState label="Loading queue item" />;
  if (item.error) return <ErrorState error={item.error} />;
  if (!item.data) return <ErrorState error={new Error('Queue item not found')} />;
  return (
    <div className="page-stack">
      <section className="page-header enterprise-hero"><span className="eyebrow">Queue Item</span><h1>{item.data.business_object}</h1><p>{item.data.operation} · {item.data.business_key ?? item.data.id}</p><div className="hero-meta"><StatusBadge status={queueTone(item.data.status)} label={item.data.status} /><span className="microcopy">Attempts {item.data.attempts}/{item.data.max_attempts}</span>{item.data.timeline_link && <Link className="primary-link" to={item.data.timeline_link}>Open timeline</Link>}</div></section>
      <section className="metadata-grid"><span>Source<strong>{item.data.source_system ?? '—'}</strong></span><span>Target<strong>{item.data.target_system ?? '—'}</strong></span><span>Next retry<strong>{item.data.next_retry_at ?? '—'}</strong></span><span>Locked by<strong>{item.data.locked_by ?? '—'}</strong></span><span>Current step<strong>{item.data.current_step ?? '—'}</strong></span><span>Last error<strong>{item.data.last_error_message ?? item.data.last_error ?? '—'}</strong></span></section>
      <section className="flow-output-grid"><JsonBlock title="Current payload" value={item.data.payload_json} searchable /><JsonBlock title="Original payload" value={item.data.original_payload_json} searchable /></section>
    </div>
  );
}
