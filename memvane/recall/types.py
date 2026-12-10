"""Recall result limits, result values and fixed diagnostic errors."""
from __future__ import annotations


class VectorUnavailable(Exception):
    """No query vector for this prompt; serve the published lexical lists."""
    no_query_vector = True

MAX_ROWS = 5
HYBRID_LIST_LIMIT = 20
RRF_K = 60
ROW_KEYS = frozenset({"scope", "generation", "path", "hash", "body", "score"})


class ReaderResult:
    """One read of the selected view (``api.query_endpoint``); frozen, equal by fields.

    ``rows`` are the fused rows in rank order; ``data_generation`` the pinned
    generation they come from; ``semantic_status`` how the semantic list ran;
    ``title_only`` the paths answered by title only; ``source_locations`` the
    stored source spans by card path; ``checkout_digest`` the checkout observed
    by the handle that opened the search pin; ``source_revisions`` the
    published source path, digest and byte length tuples by card path.
    """

    __slots__ = ('store_format', 'endpoint_id', 'reader_epoch', 'data_generation', 'rows',
                 'semantic_status', 'title_only', 'source_locations', 'checkout_digest',
                 'source_revisions')

    def __init__(self, store_format, endpoint_id, reader_epoch, data_generation, rows,
                 semantic_status, title_only, source_locations, checkout_digest, source_revisions=None):
        values = (store_format, endpoint_id, reader_epoch, data_generation, rows,
                  semantic_status, title_only, source_locations, checkout_digest, source_revisions)
        for name, value in zip(self.__slots__, values):
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        raise AttributeError(f'cannot assign to field {name!r}')

    def __delattr__(self, name):
        raise AttributeError(f'cannot delete field {name!r}')

    def _values(self):
        return tuple(getattr(self, name) for name in self.__slots__)

    def __eq__(self, other):
        return self._values() == other._values() if type(other) is ReaderResult else NotImplemented

    def __hash__(self):
        return hash(self._values())


def _frozen(value):
    """A read-only copy: mappings become ``MappingProxyType``, sequences tuples."""
    from types import MappingProxyType
    if isinstance(value, dict):
        return MappingProxyType({str(key): _frozen(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(item) for item in value)
    return value


def _plain(value):
    """The JSON-ready copy of a ``_frozen`` value."""
    from types import MappingProxyType
    if isinstance(value, (dict, MappingProxyType)):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


class DryRunRecallResult:
    """One dry run of the selected recall (``api.dry_run_recall``); frozen, equal by fields.

    ``route``: the route state the target classified as (``candidate``,
    ``worktree``, ``preview`` or a non-selected state); ``linked`` whether a
    linked worktree's own view answered. ``outcome`` is ``served``, ``empty``
    or ``refused`` with ``reason`` (the final reason or fixed refusal code).
    The four stages: ``lexical_lists`` (per FTS query its rows with bm25
    ``score`` and ``rank``), ``semantic_list`` (rows with ``cosine`` and
    ``rank``, or None), ``fused_list`` (RRF ``rrfScore`` and ``rank``) and
    ``selector_result`` (``ran``, ``reason``, ``checkpoint``, ``final`` cards
    and ``decisions``: each pool card's selection or drop reason).
    ``semantic_status`` is ``complete``, ``partial``, ``lexical_only``,
    ``provider_absent`` (or a deferral/invalid status, or None when no read
    ran). Rows carry path and blob hash, never the card body.
    """

    __slots__ = ('route', 'linked', 'outcome', 'reason', 'generation', 'lexical_lists',
                 'semantic_list', 'fused_list', 'selector_result', 'semantic_status',
                 'vector_covered_members', 'vector_eligible_members', 'fallback_reason',
                 'notes', 'timings', 'search_need')

    _NAMES = {'vector_covered_members': 'vectorCoveredMembers',
              'vector_eligible_members': 'vectorEligibleMembers',
              'lexical_lists': 'lexicalLists', 'semantic_list': 'semanticList',
              'fused_list': 'fusedList', 'selector_result': 'selectorResult',
              'semantic_status': 'semanticStatus', 'fallback_reason': 'fallbackReason',
              'search_need': 'searchNeed'}

    def __init__(self, *, route, outcome, reason, linked=False, generation=None, lexical_lists=(),
                 semantic_list=None, fused_list=(), selector_result=None, semantic_status=None,
                 vector_covered_members=None, vector_eligible_members=None,
                 fallback_reason=None, notes=(), timings=None, search_need=None):
        values = (route, bool(linked), outcome, reason, generation, lexical_lists, semantic_list,
                  fused_list, {} if selector_result is None else selector_result, semantic_status,
                  vector_covered_members, vector_eligible_members, fallback_reason, notes,
                  {} if timings is None else timings, search_need)
        for name, value in zip(self.__slots__, values):
            object.__setattr__(self, name, _frozen(value))

    def __setattr__(self, name, value):
        raise AttributeError(f'cannot assign to field {name!r}')

    def __delattr__(self, name):
        raise AttributeError(f'cannot delete field {name!r}')

    def as_dict(self):
        """The JSON-ready view with camelCase keys (``lexicalLists``, ``semanticStatus`` ...)."""
        return {self._NAMES.get(name, name): _plain(getattr(self, name)) for name in self.__slots__}

    def __eq__(self, other):
        return (self.as_dict() == other.as_dict() if type(other) is DryRunRecallResult
                else NotImplemented)

    def __hash__(self):
        import json
        return hash(json.dumps(self.as_dict(), sort_keys=True, default=repr))

    def __repr__(self):
        return f'DryRunRecallResult(route={self.route!r}, outcome={self.outcome!r}, reason={self.reason!r})'


class HostResponseError(ValueError):
    """Fixed diagnostic code; never includes document body or source path."""


class RecallTrace:
    """Port for the event trace of the hook call that runs a recall.

    Recall reports while it decides: ``fields`` adds trace fields, ``note``
    one diagnostic note, ``final`` the final reason. The caller records them;
    they never change the recall's answer. This base records nothing.
    """

    def fields(self, **fields) -> None:
        pass

    def note(self, reason: str) -> None:
        pass

    def final(self, reason: str) -> None:
        pass


class RecallAnswer:
    """Plain result of one selected recall; the host renders it.

    Empty ``rows``: answer with no context. Otherwise the host renders
    ``rows`` of ``decision`` with ``limit``, ``ranking``,
    ``title_only_paths``, ``source_locations`` and ``allow_mixed_generation``
    and traces them with ``selection_fallback`` and ``vector_fallback``.
    ``capture`` is ``(settings, pool, chosen)`` for learning capture when a
    selection ran, else None. ``capture_sources`` maps candidate paths to
    semantic sources for a separate diagnostic event, never learning rows.
    ``own_view``: the linked worktree's own view
    answered inside a recall scope.
    """

    __slots__ = ('decision', 'rows', 'limit', 'ranking', 'title_only_paths',
                 'source_locations', 'allow_mixed_generation', 'selection_fallback',
                 'vector_fallback', 'capture', 'own_view', 'capture_sources')

    def __init__(self, decision, *, rows=(), limit=MAX_ROWS, ranking='hybrid_rrf',
                 title_only_paths=frozenset(), source_locations=None,
                 allow_mixed_generation=False, selection_fallback=None,
                 vector_fallback=None, capture=None, own_view=False):
        self.decision = decision
        self.rows = rows
        self.limit = limit
        self.ranking = ranking
        self.title_only_paths = title_only_paths
        self.source_locations = {} if source_locations is None else source_locations
        self.allow_mixed_generation = allow_mixed_generation
        self.selection_fallback = selection_fallback
        self.vector_fallback = vector_fallback
        self.capture = capture
        self.own_view = own_view
        self.capture_sources = {}

KO_STOPWORDS = {
    "해줘", "해주세요", "해봐", "알려줘", "보여줘", "찾아줘",
    "있나", "있어", "뭐야", "어때", "인가", "인지",
    "그거", "이거", "저거", "여기", "거기",
    "좀", "것", "수", "등", "및", "또는", "그리고",
    "어떻게", "어디서", "언제", "왜", "뭘", "무엇을",
    "하나요", "할까요", "하지", "할까", "하면", "하려면",
    "나는데", "있는데", "되는데", "하는데", "인데", "건데",
    "그런데", "그래서", "그러면", "그러니", "그러나",
    # 연결어미 계열. `관련해서`는 이미 있던 `관해서`·`대해서`와 같은 부류의 누락이었다
    # (활용형 추가가 아니라 **기존 범주의 완성**이므로 어간 판정 문제와 무관하다).
    # 라이브 근거: `"이 부분 관련해서 sendbird 장애 원인"`에서 이 토큰이 AND 에 남아
    # 질의를 0건으로 만들었고, DF 필터는 이 토큰을 못 뺀다 — 코퍼스 871장 중 1장에
    # 실제로 등장하기 때문이다(DF 0 이 아니다). 빼면 같은 프롬프트가 3건을 낸다.
    "때문에", "대해서", "관해서", "관련해서", "대한", "위해", "통해", "따라",
    # 단독 토큰으로 떨어진 조사. `strip_ko_suffix`가 접미로는 이미 떼는 형태들인데
    # 사용자가 띄어 쓰면("EP12 에서 …") 토큰 하나로 남아 term 예산(5개)을 먹고
    # AND 조건만 좁힌다. 접미로 떼는 것과 단독일 때 버리는 것은 같은 정책이다.
    # 활용형(먹은/보는 …)은 여기 넣지 않는다 — 어간 판정 없이 넣으면 의미어를 잃는다.
    "에서", "으로", "에게", "처럼", "부터", "까지", "에는",
}

EN_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were",
    "how", "what", "where", "when", "why", "which",
    "do", "does", "did", "can", "could", "should",
    "please", "help", "me", "about", "this", "that",
    "it", "in", "on", "to", "for", "with", "from",
    "has", "have", "been", "be", "will", "would", "not", "no",
}
