// What the background does with a project's cards: the Wiki detail pane when no card is open.

import type {
  TargetId,
  WikiDedupStatus,
  WikiLedgerSummary,
  WikiListResponse,
  WikiPipelineStatus,
  WikiPublicationUsage,
} from '../api/types';
import {formatCount} from '../text';
import {Badge, type Tone} from './Badge';
import {ProjectSkipPaths} from './ProjectSkipPaths';
import {SectionHead} from './SectionHead';
import {WikiV1MigrationBanner, generatedChips} from './WikiCardActions';

interface StatusItem {
  key: string;
  label: string;
  count: number;
  tone: Tone;
  hint: string;
  always?: boolean;
  /** Finished work: folded away from what still runs or waits. */
  done?: boolean;
}

function defaultPipeline(ledger: WikiLedgerSummary): WikiPipelineStatus {
  return {
    compileQueued: ledger.compileJobs, compileClaimed: 0, compileDeferred: 0, compileCapacityHeld: 0,
    verifyQueued: ledger.verifyJobs, verifyClaimed: 0, verifyDeferred: 0, verifyDone: 0, verifyDropped: 0,
    inboxPending: 0, retiredCount: 0,
  };
}

function defaultDedup(ledger: WikiLedgerSummary): WikiDedupStatus {
  return {queued: ledger.dedupPairs, claimed: 0, done: 0, merged: 0, keptSeparate: 0, cooling: false, coolingEngines: []};
}

function pipelineItems(ledger: WikiLedgerSummary, pipe: WikiPipelineStatus | undefined): StatusItem[] {
  const p = pipe ?? defaultPipeline(ledger);
  return [
    {key: 'compileQueued', label: 'Compile 대기', count: p.compileQueued, tone: 'muted', hint: '카드 생성이나 갱신을 기다리는 compile 작업 수입니다.', always: true},
    {key: 'compileClaimed', label: 'Compile 처리 중', count: p.compileClaimed, tone: 'muted', hint: '백그라운드 워커가 지금 카드를 만들거나 갱신하고 있는 작업 수입니다.'},
    {key: 'compileDeferred', label: 'Compile 보류', count: p.compileDeferred, tone: 'amber', hint: 'CLI를 쉬게 하는 중이거나 일시 오류가 나는 등의 이유로 재시도를 기다리는 compile 작업 수입니다.'},
    {key: 'capacityHeld', label: '용량 보류', count: p.compileCapacityHeld, tone: 'amber', hint: '위키 카드 수나 전체 크기가 저장 한도에 가까워 새 카드 추출을 미룬 compile 작업 수입니다.'},
    {key: 'verifyQueued', label: '검수 대기', count: p.verifyQueued, tone: 'muted', hint: '검수 대기열에 들어 있는 작업 수입니다.', always: true},
    {key: 'verifyClaimed', label: '검수 처리 중', count: p.verifyClaimed, tone: 'muted', hint: '백그라운드 워커가 지금 검수하고 있는 작업 수입니다.'},
    {key: 'verifyDeferred', label: '검수 보류', count: p.verifyDeferred, tone: 'amber', hint: 'CLI를 잠시 쓸 수 없거나 응답 시간을 넘기는 등의 이유로 재시도를 기다리는 검수 작업 수입니다.'},
    {key: 'verifyDropped', label: '검수 중단', count: p.verifyDropped, tone: 'muted', hint: '워커가 중단되는 등의 이유로 재시도 한도를 넘어 중단된 검수 작업 수입니다.'},
    {key: 'publishTxns', label: '게시 중', count: ledger.publishTxns, tone: 'muted', hint: '카드 파일을 게시하고 있는 작업 수입니다.', always: true},
    {key: 'refreshEvents', label: '원문 변경 반영 대기', count: ledger.refreshEvents, tone: 'muted', hint: '원문이 바뀌어 카드 자동 갱신을 기다리는 이벤트 수입니다.', always: true},
    {key: 'inboxPending', label: '편집 기록 대기', count: p.inboxPending, tone: 'muted', hint: '훅이 기록했지만 아직 위키 작업 기록으로 옮기지 않은 편집 이벤트 수입니다.'},
  ];
}

function dedupAndArchiveItems(
  ledger: WikiLedgerSummary,
  dedup: WikiDedupStatus | undefined,
  retiredCount: number | undefined,
  unconfirmedArchiveCount: number | undefined,
): StatusItem[] {
  const d = dedup ?? defaultDedup(ledger);
  const retired = retiredCount ?? 0;
  const unconfirmed = unconfirmedArchiveCount ?? 0;
  return [
    {key: 'dedupQueued', label: '중복 후보 대기', count: d.queued, tone: 'muted', hint: '자동 중복 판정을 기다리는 후보 쌍 수입니다.', always: true},
    {key: 'dedupClaimed', label: '중복 검토 중', count: d.claimed, tone: 'muted', hint: '백그라운드 워커가 지금 중복인지 판정하거나 병합하고 있는 쌍 수입니다.'},
    {key: 'dedupMerged', label: '중복 병합 완료', count: d.merged, tone: 'muted', hint: '고유한 내용과 출처, 별칭을 남길 카드에 옮긴 뒤 정리를 마친 중복 건수입니다.', always: true, done: true},
    {key: 'dedupSeparate', label: '중복 아님·보존', count: d.keptSeparate, tone: 'muted', hint: '중복이 아니라고 보았거나 판정을 미룬 쌍 수입니다. 새 내용이 나올 때까지 유료 판정을 다시 부르지 않습니다.', always: true, done: true},
    {key: 'retired', label: '보관 후 카드 삭제 완료', count: retired, tone: 'muted', hint: '위키에서 카드를 지우고 보관본까지 디스크에 남긴 것이 확인된 건수입니다. 색인에는 백그라운드 동기화가 따로 반영합니다.', always: true, done: true},
    {key: 'retiredUnconfirmed', label: '카드 보관본(삭제 미확정)', count: unconfirmed, tone: 'amber', hint: '.memvane/compile/retired-wiki/의 보관본 가운데 삭제가 확정됐다는 기록이 없는 파일 수입니다. 디스크에 기록됐는지 확인하지 못했거나, 삭제를 되돌렸거나, 다른 작업과 겹쳤거나, 이전 이력을 확인할 수 없는 경우입니다.'},
  ];
}

function RecheckPlan({plan}: {plan: WikiPipelineStatus['recheckPlan']}) {
  if (!plan) return null;
  const excluded = Object.values(plan.excluded).reduce((sum, count) => sum + count, 0);
  const open = (plan.states.plan_review ?? 0) + (plan.states.queued ?? 0) + (plan.states.deferred ?? 0);
  return (
    <div class="card-sub" aria-label="기존 카드 검수 계획">
      <div>기존 카드 검수 {formatCount(plan.eligible)}장 · 제외 {formatCount(excluded)}장</div>
      <div>현재 대기 또는 실행 중 {formatCount(open)}장</div>
      <div>판정이 문제없이 끝나면 카드당 최대 2회 · 총 {formatCount(plan.regularMax)}회</div>
      <div>전송 실패와 중단 뒤 재시도까지 합쳐 카드당 최대 16회 · 총 {formatCount(plan.retryMax)}회</div>
      <div>위 횟수에는 공급자 한도 확인이 포함되지 않습니다. 실제로 청구되는지는 공급자마다 다릅니다.</div>
      {plan.regenerationExtractMax > 0 ? (
        <div>인용 검사에 실패해 카드를 다시 만들 때 · 추출 최대 {formatCount(plan.regenerationExtractMax)}회 · 첫 검수 최대 {formatCount(plan.regenerationFirstReviewMax)}회</div>
      ) : null}
    </div>
  );
}

function PublicationCapacity({usage}: {usage: WikiPublicationUsage | null | undefined}) {
  if (!usage || usage.unselectedMembers === 0) return null;
  return (
    <p class="card-sub" role="status">
      게시 용량 보류 {usage.unselectedMembers.toLocaleString()}장 ({usage.unselectedBytes.toLocaleString()}바이트).
      게시 {usage.members.toLocaleString()}/{usage.totalMembers.toLocaleString()}장,
      {' '}{usage.bytes.toLocaleString()}/{usage.maxBytes.toLocaleString()}바이트.
    </p>
  );
}

type StatusRow = Pick<StatusItem, 'key' | 'label' | 'count' | 'tone' | 'hint'>;

function StatusTable({label, rows}: {label: string; rows: readonly StatusRow[]}) {
  if (rows.length === 0) return null;
  return (
    <div class="table-wrap wiki-status-table">
      <table aria-label={label}>
        <tbody>
          {rows.map(row => (
            <tr key={row.key}>
              <th scope="row"><Badge tone={row.count > 0 ? row.tone : 'muted'}>{row.label}</Badge></th>
              <td class="mono">{formatCount(row.count)}</td>
              <td class="muted">{row.hint}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function DedupCooling({dedup}: {dedup: WikiDedupStatus | undefined}) {
  const engines = dedup?.coolingEngines ?? [];
  if (!dedup?.cooling && engines.length === 0) return null;
  return (
    <p class="card-sub">
      <Badge tone="amber">중복 검토 보류(CLI 쉬는 중)</Badge>{' '}
      {engines.length > 0
        ? `중복 판정에 쓰는 CLI를 잠시 쉬게 하는 중: ${engines.join(', ')}`
        : '중복 판정에 쓰는 CLI를 잠시 쉬게 하는 중입니다. 시간이 지나면 자동으로 다시 시작합니다.'}
    </p>
  );
}

function ProcessingStatus({list}: {list: WikiListResponse}) {
  const items = [
    ...pipelineItems(list.ledger, list.pipelineStatus),
    ...dedupAndArchiveItems(list.ledger, list.dedupStatus, list.retiredCount,
      list.retiredUnconfirmedCount ?? list.pipelineStatus?.retiredUnconfirmedCount),
  ].filter(item => item.always || item.count > 0);
  const generated = list.generatedSummary;
  return (
    <>
      <WikiV1MigrationBanner ledger={list.ledger} />
      <PublicationCapacity usage={list.publicationUsage} />
      <DedupCooling dedup={list.dedupStatus} />
      <RecheckPlan plan={list.pipelineStatus?.recheckPlan} />
      {generated === undefined || generated.total === 0 ? null : (
        <>
          <h3 class="sub-title">generated {formatCount(generated.total)}건</h3>
          <StatusTable label="generated 카드 자동 처리 상태"
            rows={generatedChips(generated).map(({title, ...chip}) => ({...chip, hint: title}))} />
        </>
      )}
      <h3 class="sub-title">작업</h3>
      <StatusTable label="작업 대기열·중복·보관 현황" rows={items.filter(item => !item.done)} />
      <details class="card-sub">
        <summary>완료·보관</summary>
        <StatusTable label="완료·보관" rows={items.filter(item => item.done)} />
      </details>
    </>
  );
}

export function WikiProcessing(props: {
  targetId: TargetId;
  name: string;
  worktree: boolean;
  readOnly: boolean;
  refreshToken: number;
  /** The latest list answer; null until the first one. */
  list: WikiListResponse | null;
  onApplied?: (() => void) | undefined;
  skipPathsDraft: string | undefined;
  onSkipPathsDraft: (lines: string | undefined) => void;
}) {
  const {list, worktree} = props;
  return (
    <section class="card" aria-label="위키 자동 처리 상태">
      <SectionHead title={`위키 처리 현황 · ${props.name}`} help={<>
        <p>위키 생성·검수·재검수·중복 정리·1.x 이관은 백그라운드에서 자동으로 처리하며 대시보드를 닫아도 계속됩니다.</p>
        <p>카드와 원문은 선택한 체크아웃에서 읽습니다.</p>
      </>} />
      {worktree
        ? <p class="card-sub" title={list === null ? undefined : `ledger: ${list.ledgerFrom}`}>Compile·Backfill·위키 작업 기록은 main checkout 기준</p>
        : null}
      {list === null ? null : <ProcessingStatus list={list} />}
      <ProjectSkipPaths key={props.targetId} targetId={props.targetId} worktree={worktree} readOnly={props.readOnly}
        refreshToken={props.refreshToken} onApplied={props.onApplied}
        draft={props.skipPathsDraft} onDraft={props.onSkipPathsDraft} />
    </section>
  );
}
