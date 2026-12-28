import {useCallback, useEffect, useMemo, useRef, useState} from 'preact/hooks';
import {
  ApiError,
  applyWikiRecompile,
  applyWikiReverify,
  createUiComment,
  deleteUiComment,
  exchangeLaunchCode,
  getInstallLearning,
  getInstallRecalls,
  getOverview,
  getRuntime,
  getRuntimeDisk,
  getSession,
  getUiComments,
  getWikiCard,
  getWikiList,
  getWikiSource,
  previewWikiRecompile,
  previewWikiReverify,
  putPreferences,
  reconcileOverview,
  runQueryPlayground,
  updateUiComment,
  upgradeServer,
} from './api/client';
import {SseCoordinator, type SseStatus} from './api/sse';
import {OverviewRescan, RefreshGate, runRescan, type RescanMode} from './overviewRefresh';
import type {
  OverviewResponse,
  SessionMeta,
  TabId,
  UiComment,
  UiCommentContext,
  UiCommentElement,
  UiCommentStatus,
  UiPreferences,
  WorktreeNode,
} from './api/types';
import {installElementPicker} from './commentPicker';
import {AlertBanner} from './components/AlertBanner';
import {cardHash} from './components/SafeMarkdown';
import {SidebarTree} from './components/SidebarTree';
import {Topbar} from './components/Topbar';
import {UiCommentsDrawer} from './components/UiCommentsDrawer';
import {OverviewPage} from './pages/OverviewPage';
import {RecallPage} from './pages/RecallPage';
import {RuntimePage} from './pages/RuntimePage';
import {SettingsPage} from './pages/SettingsPage';
import {WikiPage} from './pages/WikiPage';
import {isTab, isTargetId, routeHash, useRoute} from './router';
import {alertsInScope, findGroup, findNode} from './scope';
import {safeText} from './text';

type Boot =
  | {state: 'booting'}
  | {state: 'signed_out'}
  | {state: 'failed'; message: string}
  | {state: 'ready'; session: SessionMeta};

const REFRESH_DEBOUNCE_MS = 500;
// The wiki list endpoint's limits (`wiki_adapters.MAX_QUERY_CHARS`, `MAX_LIST`).
const WIKI_QUERY_MAX_CHARS = 256;
const WIKI_LIST_MAX = 1000;

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.code} (${error.status})`;
  return '서버에 연결하지 못했습니다.';
}

export function App() {
  const [boot, setBoot] = useState<Boot>({state: 'booting'});

  useEffect(() => {
    let alive = true;
    void (async () => {
      await exchangeLaunchCode(launch => routeHash({
        tab: isTab(launch.tab) ? launch.tab : 'overview',
        target: isTargetId(launch.target) ? launch.target : null,
      }));
      try {
        const session = await getSession();
        if (alive) setBoot({state: 'ready', session});
      } catch (error) {
        if (!alive) return;
        if (error instanceof ApiError && (error.status === 401 || error.status === 403)) setBoot({state: 'signed_out'});
        else setBoot({state: 'failed', message: describe(error)});
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  if (boot.state === 'ready') return <Dashboard session={boot.session} />;
  return (
    <div class="boot-screen">
      <div class="card boot-card">
        <div class="brand">MemVane</div>
        {boot.state === 'booting' ? <p class="card-sub">연결 중…</p> : null}
        {boot.state === 'signed_out'
          ? <p class="card-sub">세션이 없거나 만료되었습니다. MemVane UI를 다시 열어 새 링크로 접속하세요.</p>
          : null}
        {boot.state === 'failed' ? <p class="card-sub">대시보드를 열지 못했습니다: {safeText(boot.message)}</p> : null}
      </div>
    </div>
  );
}

function useOverview(enabled: boolean, writable: boolean) {
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [rescanMode, setRescanMode] = useState<RescanMode | null>(null);
  const [autoRescanFailed, setAutoRescanFailed] = useState(false);
  const [rescan] = useState(() => new OverviewRescan());
  const snapshotState = overview?.snapshot.state;
  const autoContext = useRef({state: snapshotState, writable: enabled && writable});
  autoContext.current = {state: snapshotState, writable: enabled && writable};
  const overviewRequest = useRef(0);

  const loadOverview = useCallback(async (request: () => Promise<OverviewResponse>) => {
    const version = ++overviewRequest.current;
    try {
      const next = await request();
      if (version !== overviewRequest.current) return;
      setOverview(next);
      setLoadError(null);
      if (next.snapshot.state !== 'stale') setAutoRescanFailed(false);
    } catch (error) {
      if (version === overviewRequest.current) setLoadError(describe(error));
    }
  }, []);

  // Every GET goes through the gate: one in flight per tab, started only while the tab is visible;
  // stream events debounce into it, and a hidden tab keeps one pending refresh for its return.
  const gateRef = useRef<RefreshGate | null>(null);
  if (gateRef.current === null) {
    gateRef.current = new RefreshGate(() => (enabledRef.current ? loadOverview(getOverview) : Promise.resolve()),
      () => document.visibilityState === 'visible', undefined, REFRESH_DEBOUNCE_MS);
  }
  const gate = gateRef.current;

  const refresh = useCallback(() => {
    if (enabledRef.current) gate.request();
  }, [gate]);

  useEffect(() => {
    // visibilitychange and the focus that follows run the one pending refresh once.
    const onVisible = () => {
      if (document.visibilityState === 'visible') gate.visible();
    };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onVisible);
    return () => {
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('focus', onVisible);
    };
  }, [gate]);

  useEffect(() => {
    if (enabled) refresh();
    return () => gate.cancelScheduled();
  }, [enabled, refresh, gate]);

  const scheduleRefresh = useCallback(() => {
    if (enabledRef.current) gate.schedule();
  }, [gate]);

  // The rescan POST holds the gate (runRescan), so no GET answers after it and hides its result. A
  // refusal (409) is a notice: for another rescan running the gate refreshes once after; for a hot
  // -journal or an unverified install directory the screen stays as it is.
  const [rescanNotice, setRescanNotice] = useState<string | null>(null);
  const reconcile = useCallback(async (mode: RescanMode) => {
    if (!rescan.tryStart(mode, {...autoContext.current, visible: document.visibilityState === 'visible'})) return;
    setRescanMode(mode);
    const manual = mode === 'manual';
    if (manual) setRescanNotice(null);
    let refreshed = false;
    const version = ++overviewRequest.current;
    try {
      await runRescan(gate, reconcileOverview, {
        apply: next => {
          if (version !== overviewRequest.current) return;
          refreshed = next.snapshot.state === 'complete';
          if (refreshed) setRescanNotice(null);
          if (!manual) setAutoRescanFailed(!refreshed);
          else if (next.snapshot.state !== 'stale') setAutoRescanFailed(false);
          setOverview(next);
          setLoadError(null);
        },
        refused: message => {
          if (manual) setRescanNotice(message);
          else setAutoRescanFailed(true);
        },
        failed: error => {
          if (!manual) setAutoRescanFailed(true);
          else if (version === overviewRequest.current) setLoadError(describe(error));
        },
      });
    } finally {
      rescan.finish(refreshed);
      setRescanMode(null);
    }
  }, [gate, rescan]);

  useEffect(() => {
    if (!enabled || !writable || snapshotState !== 'stale' || rescanMode !== null) return;
    let timer: number | undefined;
    const evaluate = () => {
      window.clearTimeout(timer);
      if (document.visibilityState !== 'visible') return;
      const delay = rescan.retryDelay;
      if (delay > 0) timer = window.setTimeout(evaluate, delay);
      else void reconcile('automatic');
    };
    evaluate();
    document.addEventListener('visibilitychange', evaluate);
    window.addEventListener('focus', evaluate);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', evaluate);
      window.removeEventListener('focus', evaluate);
    };
  }, [enabled, writable, snapshotState, rescanMode, rescan, reconcile]);

  return {overview, loadError, rescanMode, reconcile, refresh, scheduleRefresh, rescanNotice, autoRescanFailed};
}

function OverviewRoute({overview, selected, loadError, rescanMode, readOnly, onReconcile, onRefresh}: {
  overview: OverviewResponse | null;
  selected: WorktreeNode | null;
  loadError: string | null;
  rescanMode: RescanMode | null;
  readOnly: boolean;
  onReconcile: () => void;
  onRefresh: () => void;
}) {
  if (overview !== null) {
    return <OverviewPage overview={overview} selected={selected} tab="overview" rescanMode={rescanMode}
      readOnly={readOnly} onReconcile={onReconcile} onRefresh={onRefresh} />;
  }
  return loadError === null ? <div class="empty-note">현황을 불러오는 중…</div> : null;
}

function useCommentsState(enabled: boolean) {
  const [open, setOpen] = useState(false);
  const [picking, setPicking] = useState(false);
  const [picked, setPicked] = useState<UiCommentElement | null>(null);
  const [comments, setComments] = useState<UiComment[]>([]);
  const [openCount, setOpenCount] = useState(0);
  const [resolvedCount, setResolvedCount] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(() => {
    if (!enabled) return;
    setLoading(true);
    void getUiComments('all').then(
      res => {
        setComments(res.comments);
        setOpenCount(res.openCount);
        setResolvedCount(res.resolvedCount);
        setError(null);
      },
      err => setError(describe(err)),
    ).finally(() => setLoading(false));
  }, [enabled]);

  useEffect(() => {
    if (!enabled) {
      setOpen(false);
      setPicking(false);
      setPicked(null);
      return;
    }
    reload();
  }, [enabled, reload]);

  useEffect(() => {
    if (!picking) return;
    return installElementPicker(
      el => { setPicked(el); setPicking(false); setOpen(true); },
      () => setPicking(false),
    );
  }, [picking]);

  return {open, setOpen, picking, setPicking, picked, setPicked, comments, openCount, resolvedCount, loading, error, reload};
}

function commentContextOf(
  tab: TabId,
  selected: WorktreeNode | null,
  projectName: string | null,
  bundleVersion: string,
  picked: UiCommentElement | null,
): Partial<UiCommentContext> {
  return {
    tab,
    routeHash: window.location.hash || `#${tab}`,
    targetId: selected?.targetId ?? null,
    projectName: selected === null ? null : (projectName ?? selected.name),
    checkoutKind: selected?.kind ?? null,
    branch: selected?.branch ?? null,
    bundleVersion,
    element: picked,
  };
}

function useDashboardSse(handlers: {
  scheduleRefresh: () => void;
  reloadComments: () => void;
  onIdle: (value: number | null) => void;
  onEvents: () => void;
  onRuntime: () => void;
  onBundleUpdate: (version: string) => void;
  onDraining: (reason: string) => void;
}): SseStatus {
  const [sse, setSse] = useState<SseStatus>('connecting');
  const ref = useRef(handlers);
  ref.current = handlers;
  useEffect(() => {
    const coordinator = new SseCoordinator();
    const offStatus = coordinator.onStatus(setSse);
    const offEvent = coordinator.onEvent(event => {
      const h = ref.current;
      if (event.type === 'heartbeat') h.onIdle(event.data.idleSecondsRemaining);
      else if (event.type === 'events_updated') { h.scheduleRefresh(); h.onEvents(); }
      else if (event.type === 'runtime_updated') { h.scheduleRefresh(); h.onRuntime(); }
      else if (event.type === 'session_started') h.scheduleRefresh();
      else if (event.type === 'bundle_update_available') h.onBundleUpdate(event.data.installedVersion);
      else if (event.type === 'comments_updated') h.reloadComments();
      else if (event.type === 'server_draining') h.onDraining(event.data.reason);
    });
    coordinator.start();
    return () => {
      offStatus();
      offEvent();
      coordinator.dispose();
    };
  }, []);
  return sse;
}

function PickBanner({picking, onCancel}: {picking: boolean; onCancel: () => void}) {
  if (!picking) return null;
  return (
    <div class="ui-pick-banner" data-ui-comments-chrome="true" role="status">
      <span>코멘트를 남길 화면 요소를 클릭하세요 (Esc 또는 취소 버튼으로 종료)</span>
      <button type="button" class="btn btn-sm" onClick={onCancel}>취소</button>
    </div>
  );
}

function DashboardCommentsDrawer({
  enabled,
  state,
  context,
}: {
  enabled: boolean;
  state: ReturnType<typeof useCommentsState>;
  context: Partial<UiCommentContext>;
}) {
  if (!enabled) return null;
  return (
    <UiCommentsDrawer
      open={state.open}
      picking={state.picking}
      comments={state.comments}
      openCount={state.openCount}
      resolvedCount={state.resolvedCount}
      loading={state.loading}
      error={state.error}
      context={context}
      picked={state.picked}
      onClose={() => state.setOpen(false)}
      onTogglePick={() => state.setPicking(prev => !prev)}
      onClearPicked={() => state.setPicked(null)}
      onCreate={async body => {
        await createUiComment(body, context);
        state.setPicked(null);
        state.reload();
      }}
      onToggleStatus={async (id, next: UiCommentStatus) => {
        await updateUiComment(id, {status: next});
        state.reload();
      }}
      onDelete={async id => {
        await deleteUiComment(id);
        state.reload();
      }}
      onNavigate={hash => {
        if (hash.startsWith('#')) window.location.hash = hash;
      }}
    />
  );
}

function DashboardTabs(props: {
  tab: TabId;
  overview: OverviewResponse | null;
  selected: WorktreeNode | null;
  loadError: string | null;
  rescanMode: RescanMode | null;
  reconcile: () => void;
  refresh: () => void;
  session: SessionMeta;
  preferences: UiPreferences;
  idle: number | null;
  eventsRefreshToken: number;
  loadRuntime: () => ReturnType<typeof getRuntime>;
  loadDisk: (refreshDisk?: boolean) => Promise<Awaited<ReturnType<typeof getRuntimeDisk>>['disk']>;
  savePreferences: (changes: Partial<Pick<UiPreferences, 'autoOpenOnSessionStart' | 'feedbackCommentsEnabled'>>) => Promise<UiPreferences>;
  onOpenCard: (path: string) => void;
}) {
  const {tab, overview, selected, session} = props;
  if (tab === 'overview') {
    return (
      <OverviewRoute overview={overview} selected={selected} loadError={props.loadError} rescanMode={props.rescanMode}
        readOnly={session.readOnly} onReconcile={props.reconcile} onRefresh={props.refresh} />
    );
  }
  if (tab === 'recall') {
    return <RecallPage selected={selected} loadRecalls={getInstallRecalls} runPlayground={runQueryPlayground} onOpenCard={props.onOpenCard} refreshToken={props.eventsRefreshToken} />;
  }
  if (tab === 'runtime') {
    return (
      <RuntimePage
        installId={selected?.installId ?? null}
        preferences={props.preferences}
        readOnly={session.readOnly}
        readOnlyReason={session.readOnlyReason}
        idleSecondsRemaining={props.idle}
        loadRuntime={props.loadRuntime}
        loadDisk={props.loadDisk}
        loadLearning={getInstallLearning}
        savePreferences={props.savePreferences}
      />
    );
  }
  return null;
}

function LoadProblems({error, targetMissing}: {error: string | null; targetMissing: boolean}) {
  return (
    <>
      {error !== null
        ? <div class="inline-error" role="alert">현황을 불러오지 못했습니다: {safeText(error)}</div>
        : null}
      {targetMissing
        ? <div class="inline-error" role="alert">선택한 대상을 찾지 못했습니다. 전체 현황을 표시합니다.</div>
        : null}
    </>
  );
}

function Dashboard({session}: {session: SessionMeta}) {
  const route = useRoute();
  const showingSettings = route.tab === 'settings';
  const {overview, loadError, rescanMode, reconcile, refresh, scheduleRefresh, rescanNotice, autoRescanFailed} =
    useOverview(!showingSettings, !session.readOnly);
  const manualRescan = () => void reconcile('manual');
  const [idle, setIdle] = useState<number | null>(session.idleSecondsRemaining);
  const [preferences, setPreferences] = useState<UiPreferences>(session.preferences);
  const [eventsRefreshToken, setEventsRefreshToken] = useState(0);
  const refreshAfterWikiAction = useCallback(() => {
    setEventsRefreshToken(n => n + 1);
    refresh();
  }, [refresh]);
  const [runtimeRefreshToken, setRuntimeRefreshToken] = useState(0);
  const [latestInstalled, setLatestInstalled] = useState<string | null>(session.latestInstalledVersion ?? null);
  const [upgrading, setUpgrading] = useState(false);
  const [drainNotice, setDrainNotice] = useState<string | null>(null);
  const commentsEnabled = Boolean(preferences.feedbackCommentsEnabled);
  const commentsState = useCommentsState(commentsEnabled);

  const sse = useDashboardSse({
    scheduleRefresh,
    reloadComments: commentsState.reload,
    onIdle: setIdle,
    onEvents: () => setEventsRefreshToken(n => n + 1),
    onRuntime: () => setRuntimeRefreshToken(n => n + 1),
    onBundleUpdate: setLatestInstalled,
    onDraining: reason => {
      if (reason === 'bundle_upgraded') {
        setDrainNotice(notice => notice ?? '새 버전으로 전환 중입니다. 새로 열린 대시보드 탭을 사용하세요.');
      }
    },
  });

  useEffect(() => {
    const timer = window.setInterval(() => setIdle(value => (value === null ? null : Math.max(0, value - 1))), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const projects = overview?.projects ?? [];
  const selected = useMemo(() => findNode(projects, route.target), [projects, route.target]);
  const projectName = selected === null ? null : findGroup(projects, selected.installId)?.main.name ?? null;
  const alerts = overview === null ? [] : alertsInScope(overview, selected);

  const loadRuntime = useCallback(() => {
    void runtimeRefreshToken;
    return getRuntime();
  }, [runtimeRefreshToken]);

  const loadDisk = useCallback(async (refreshDisk = false) => (await getRuntimeDisk(refreshDisk)).disk, []);

  const savePreferences = useCallback(async (changes: Partial<Pick<UiPreferences, 'autoOpenOnSessionStart' | 'feedbackCommentsEnabled'>>) => {
    const updated = await putPreferences(changes);
    setPreferences(updated);
    return updated;
  }, []);

  const openCardRequest = useRef(0);
  const openWikiCard = useCallback((path: string) => {
    if (selected === null) return;
    const targetId = selected.targetId;
    const request = ++openCardRequest.current;
    const origin = window.location.hash;
    const rel = path.startsWith('.memvane/wiki/') ? path.slice('.memvane/wiki/'.length) : path;
    // Recall events may name a card as `<wiki_collection>/<rel>`; the Wiki list keys cards by `<rel>`.
    // A card that really lives under such a directory keeps its rel: the list is asked first.
    const parts = rel.split('/');
    const prefixed = parts.length >= 2 && (parts[0]?.endsWith('-wiki') === true || parts[0] === selected.name);
    const open = (cardRel: string) => {
      if (request !== openCardRequest.current || window.location.hash !== origin) return;
      const hash = cardHash(targetId, cardRel);
      if (hash !== null) window.location.hash = `${hash}&from=recall`;
    };
    if (!prefixed) {
      open(rel);
      return;
    }
    const stripped = parts.slice(1).join('/');
    if (rel.length > WIKI_QUERY_MAX_CHARS) {
      open(stripped);
      return;
    }
    getWikiList(targetId, {status: 'all', q: rel, limit: WIKI_LIST_MAX}).then(
      response => open(response.cards.some(card => card.rel === rel) ? rel : stripped),
      () => open(stripped),
    );
  }, [selected]);

  const triggerUpgrade = useCallback(() => {
    setUpgrading(true);
    setDrainNotice(null);
    void upgradeServer({tab: route.tab, targetId: selected?.targetId ?? null}).then(
      () => setDrainNotice('새 버전으로 전환 중입니다. 새로 열린 대시보드 탭을 사용하세요.'),
      () => {
        setUpgrading(false);
        setDrainNotice(notice => notice ?? '새 탭이 열렸는지 확인하지 못했습니다. 터미널에서 새 버전 번들 디렉터리로 이동해 python3 -B entry/run.py ui open --no-open을 실행하세요. SSH로 접속 중이라면 안내된 포트를 포워딩한 뒤 수동 접속 주소를 여세요.');
      },
    );
  }, [route.tab, selected?.targetId]);

  const commentCtx = commentContextOf(route.tab, selected, projectName, session.bundleVersion, commentsState.picked);
  const drawer = <DashboardCommentsDrawer enabled={commentsEnabled} state={commentsState} context={commentCtx} />;

  const topbar = (
    <Topbar
      tab={route.tab}
      selected={selected}
      projectName={projectName}
      session={session}
      sse={sse}
      idleSecondsRemaining={idle}
      latestInstalledVersion={latestInstalled}
      upgrading={upgrading}
      onUpgrade={triggerUpgrade}
      commentsEnabled={commentsEnabled}
      openCommentCount={commentsState.openCount}
      commentsOpen={commentsState.open}
      picking={commentsState.picking}
      onToggleComments={() => commentsState.setOpen(prev => !prev)}
      onTogglePick={() => commentsState.setPicking(prev => !prev)}
    />
  );
  const pickBanner = <PickBanner picking={commentsEnabled && commentsState.picking} onCancel={() => commentsState.setPicking(false)} />;
  const drainBanner = drainNotice ? <div class="alert-banner" role="status">{safeText(drainNotice)}</div> : null;
  if (showingSettings) {
    return (
      <div class="app-shell app-shell-global">
        {topbar}
        <main class="main-wrap">
          <div class="main-scroll">
            {pickBanner}
            {drainBanner}
            <SettingsPage />
          </div>
        </main>
        {drawer}
      </div>
    );
  }
  const overviewLoading = overview === null && loadError === null;
  const notices = (
    <>
      {pickBanner}
      {drainBanner}
      <AlertBanner
        alerts={alerts}
        snapshot={overview?.snapshot ?? null}
        sse={sse}
        onReconcile={manualRescan}
        rescanMode={rescanMode}
        rescanNotice={rescanNotice}
        showStaleNotice={autoRescanFailed && rescanMode !== 'automatic'}
      />
      <LoadProblems error={loadError} targetMissing={route.target !== null && overview !== null && selected === null} />
    </>
  );
  if (route.tab === 'wiki') {
    return (
      <div class="app-shell app-shell-wiki">
        {topbar}
        <WikiPage
          projects={projects}
          selected={selected}
          overviewLoading={overviewLoading}
          refreshToken={eventsRefreshToken}
          readOnly={session.readOnly}
          readOnlyReason={session.readOnlyReason ?? null}
          onSynced={refresh}
          onRestored={refresh}
          loadList={getWikiList}
          loadCard={getWikiCard}
          loadSource={getWikiSource}
          previewRecompile={previewWikiRecompile}
          applyRecompile={applyWikiRecompile}
          onRecompiled={refreshAfterWikiAction}
          reverify={{preview: previewWikiReverify, apply: applyWikiReverify, onQueued: refreshAfterWikiAction}}
        >
          {notices}
        </WikiPage>
        {drawer}
      </div>
    );
  }
  return (
    <div class="app-shell">
      {topbar}
      <SidebarTree
        projects={projects}
        tab={route.tab}
        selected={selected?.targetId ?? null}
        readOnly={session.readOnly}
        readOnlyReason={session.readOnlyReason ?? null}
        onSynced={refresh}
        onRestored={refresh}
        loading={overviewLoading}
      />
      <main class="main-wrap">
        <div class="main-scroll">
          {notices}
          <DashboardTabs
            tab={route.tab}
            overview={overview}
            selected={selected}
            loadError={loadError}
            rescanMode={rescanMode}
            reconcile={manualRescan}
            refresh={refresh}
            session={session}
            preferences={preferences}
            idle={idle}
            eventsRefreshToken={eventsRefreshToken}
            loadRuntime={loadRuntime}
            loadDisk={loadDisk}
            savePreferences={savePreferences}
            onOpenCard={openWikiCard}
          />
        </div>
      </main>
      {drawer}
    </div>
  );
}
