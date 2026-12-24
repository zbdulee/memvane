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
    {key: 'compileQueued', label: 'Compile 대기', count: p.compileQueued, tone: 'muted', hint: '원장에서 생성·갱신을 기다리는 compile 작업 수입니다.', always: true},
    {key: 'compileClaimed', label: 'Compile 처리 중', count: p.compileClaimed, tone: 'muted', hint: '백그라운드 worker가 현재 생성·갱신 중인 작업 수입니다.'},
    {key: 'compileDeferred', label: 'Compile 보류', count: p.compileDeferred, tone: 'amber', hint: '일시 오류·엔진 식힘 등으로 재시도 대기 중인 compile 작업 수입니다.'},
    {key: 'capacityHeld', label: '용량 보류', count: p.compileCapacityHeld, tone: 'amber', hint: '자원·비용 상한에 따라 다음 주기로 보류된 compile 작업 수입니다.'},
    {key: 'verifyQueued', label: '검수 대기', count: p.verifyQueued, tone: 'muted', hint: '원장 검수 대기열에 등록된 작업 수입니다.', always: true},
    {key: 'verifyClaimed', label: '검수 처리 중', count: p.verifyClaimed, tone: 'muted', hint: '백그라운드 worker가 현재 검수 중인 작업 수입니다.'},
    {key: 'verifyDeferred', label: '검수 보류', count: p.verifyDeferred, tone: 'amber', hint: '엔진 일시 불가·시간 초과 등으로 재시도 대기 중인 검수 작업 수입니다.'},
    {key: 'verifyDropped', label: '검수 중단', count: p.verifyDropped, tone: 'muted', hint: '워커 중단 등으로 재시도 한도를 초과해 중단된 검수 작업 수입니다.'},
    {key: 'publishTxns', label: '게시 진행', count: ledger.publishTxns, tone: 'muted', hint: '원자적 게시가 진행 중인 트랜잭션 수입니다.', always: true},
    {key: 'refreshEvents', label: '원문 변경 대기', count: ledger.refreshEvents, tone: 'muted', hint: '원문 변경으로 자동 갱신을 기다리는 이벤트 수입니다.', always: true},
    {key: 'inboxPending', label: '인박스 대기', count: p.inboxPending, tone: 'muted', hint: '훅이 기록해 아직 원장에 흡수 전인 편집 이벤트 수입니다.'},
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
    {key: 'dedupClaimed', label: '중복 검토 중', count: d.claimed, tone: 'muted', hint: '백그라운드 worker가 현재 중복 여부를 판정·병합 중인 쌍 수입니다.'},
    {key: 'dedupMerged', label: '중복 병합 완료', count: d.merged, tone: 'muted', hint: '고유 내용·출처·별칭을 보존 카드에 반영한 뒤 정리 완료된 중복 건수입니다.', always: true, done: true},
    {key: 'dedupSeparate', label: '중복 아님·보존', count: d.keptSeparate, tone: 'muted', hint: '중복 아님·판정 유보로 기록되어 새 내용 관측 전까지 재호출을 생략하는 쌍 수입니다.', always: true, done: true},
    {key: 'retired', label: '보관 후 카드 삭제 완료', count: retired, tone: 'muted', hint: '활성 위키 파일 제거와 보관·디렉터리 영속성이 확정된 삭제 영수증만 집계한 수입니다. 색인 반영은 별도의 백그라운드 동기화로 이어집니다.', always: true, done: true},
    {key: 'retiredUnconfirmed', label: '카드 보관본(삭제 미확정)', count: unconfirmed, tone: 'amber', hint: '.memvane/compile/retired-wiki/에 남아 있으나 확정 영수증이 없는 복구본(디렉터리 동기화 미확정·롤백·경합·이전 이력 미확인) 수입니다.'},
  ];
}

function RecheckPlan({plan}: {plan: WikiPipelineStatus['recheckPlan']}) {
  if (!plan) return null;
  const excluded = Object.values(plan.excluded).reduce((sum, count) => sum + count, 0);
  const open = (plan.states.plan_review ?? 0) + (plan.states.queued ?? 0) + (plan.states.deferred ?? 0);
  return (
    <div class="card-sub" aria-label="기존 카드 소급 검수 계획">
      <div>소급 검수 {formatCount(plan.eligible)}장 · 제외 {formatCount(excluded)}장</div>
      <div>현재 대기 또는 실행 중 {formatCount(open)}장</div>
      <div>정상 판정 최대 카드당 2회 · 총 {formatCount(plan.regularMax)}회</div>
      <div>전송 실패 및 중단 재시도 포함 최대 카드당 16회 · 총 {formatCount(plan.retryMax)}회</div>
      <div>공급자 한도 확인은 별도이며 실제 청구 여부는 공급자에 따라 달라집니다.</div>
      {plan.regenerationExtractMax > 0 ? (
        <div>인용 사전검사 실패로 재생성 · 추출 최대 {formatCount(plan.regenerationExtractMax)}회 · 첫 검수 최대 {formatCount(plan.regenerationFirstReviewMax)}회</div>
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
      <Badge tone="amber">중복 검토 보류(식힘 중)</Badge>{' '}
      {engines.length > 0
        ? `중복 판정 엔진 식힘 대기 중: ${engines.join(', ')}`
        : '중복 판정이 일시 식힘 대기 중이며 시간이 지나면 자동으로 재개됩니다.'}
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
      <StatusTable label="원장 큐·중복·보관 현황" rows={items.filter(item => !item.done)} />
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
}) {
  const {list, worktree} = props;
  return (
    <section class="card" aria-label="위키 원장 자동 처리 상태">
      <SectionHead title={`위키 처리 현황 · ${props.name}`} help={<>
        <p>위키 생성·검수·재검수·중복 정리·1.x 이관은 백그라운드에서 자동 처리되며 대시보드를 닫아도 이어집니다.</p>
        <p>카드와 원문은 선택한 체크아웃에서 읽습니다.</p>
      </>} />
      {worktree
        ? <p class="card-sub" title={list === null ? undefined : `ledger: ${list.ledgerFrom}`}>Compile·Backfill·위키 원장 기록은 main checkout 기준</p>
        : null}
      {list === null ? null : <ProcessingStatus list={list} />}
      <ProjectSkipPaths key={props.targetId} targetId={props.targetId} worktree={worktree} readOnly={props.readOnly}
        refreshToken={props.refreshToken} onApplied={props.onApplied} />
    </section>
  );
}
