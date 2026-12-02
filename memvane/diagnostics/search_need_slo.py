"""Search-need SLO line calculation for ``diagnostics.slo``."""
from __future__ import annotations

from bisect import bisect_left
import math

_SAVED_MS_KEYS = ('queryEmbeddingMs', 'semanticMs', 'selectorMs', 'locationsMs')
_NEED_DECISIONS = frozenset(('search', 'skip', 'shadow_skip', 'unavailable'))


def _max_cosine(row):
    raw = row.get('injectedCosine')
    if isinstance(raw, (list, tuple)):
        vals = [v for v in raw if type(v) in (int, float) and math.isfinite(v)]
        return max(vals) if vals else None
    return raw if type(raw) in (int, float) and math.isfinite(raw) else None


def _saved_ms(shadows, number_fn, percentile_fn):
    totals = []
    for row in shadows:
        parts = [number_fn(row.get(key)) for key in _SAVED_MS_KEYS]
        if any(part is not None for part in parts):
            totals.append(sum(part or 0 for part in parts))
    return round(percentile_fn(totals, .5), 3) if totals else None


def _shadow_metrics(shadows, number_fn, percentile_fn):
    values = {}
    saved = _saved_ms(shadows, number_fn, percentile_fn)
    if saved is not None:
        values['savedMsP50'] = saved
    if not shadows:
        return values
    cosines = [c for c in (_max_cosine(row) for row in shadows) if c is not None]
    if cosines:
        values['shadowHighCosine'] = round(sum(1 for c in cosines if c >= 0.75) / len(cosines), 4)
    values['shadowSelectorAnswered'] = round(
        sum(1 for row in shadows if row.get('selection') == 'selected') / len(shadows), 4)
    return values


def _manual_after_skip(window, skipped, text_fn, ts_fn):
    if not skipped:
        return None
    manual_ts = sorted(t for row in window
                       if row.get('event') == 'recall' and not text_fn(row.get('session'))
                       for t in [ts_fn(row)] if t is not None)
    hits = 0
    for row in skipped:
        t = ts_fn(row)
        if t is None:
            continue
        idx = bisect_left(manual_ts, t)
        if idx < len(manual_ts) and (manual_ts[idx] - t).total_seconds() <= 600:
            hits += 1
    return round(hits / len(skipped), 4)


def _is_reask_hit(next_row, prev_ts, next_ts, number_fn):
    if (next_ts - prev_ts).total_seconds() > 120:
        return False
    if next_row.get('needDecision') != 'search' or next_row.get('outcome') != 'served':
        return False
    rare = number_fn(next_row.get('needAtomsRare')) or 0
    cosine = _max_cosine(next_row)
    return rare >= 1 or (cosine is not None and cosine >= 0.75)


def _reask_after_skip(window, skipped, text_fn, ts_fn, number_fn):
    with_session = [row for row in skipped if text_fn(row.get('session'))]
    if not with_session:
        return None
    by_session = {}
    for idx, row in enumerate(window):
        session = text_fn(row.get('session'))
        t = ts_fn(row) if row.get('event') == 'recall' else None
        if session and t is not None:
            by_session.setdefault(session, []).append((t, idx, row))
    hits = 0
    for seq in by_session.values():
        seq.sort(key=lambda item: (item[0], item[1]))
        for pos, (t, _idx, row) in enumerate(seq[:-1]):
            if row.get('needDecision') in ('skip', 'shadow_skip'):
                next_t, _next_idx, next_row = seq[pos + 1]
                if _is_reask_hit(next_row, t, next_t, number_fn):
                    hits += 1
    return round(hits / len(with_session), 4)


def search_need_line(window, *, floor, line_fn, text_fn, number_fn, values_fn, percentile_fn, ts_fn):
    decided = [row for row in window if row.get('event') == 'recall'
               and text_fn(row.get('needDecision')) in _NEED_DECISIONS]
    n = len(decided)
    if n == 0:
        return line_fn('searchNeed', 'no-data', 0)
    skips = [row for row in decided if row.get('needDecision') == 'skip']
    shadows = [row for row in decided if row.get('needDecision') == 'shadow_skip']
    values = {'skipRate': round(len(skips) / n, 4),
              'shadowSkipRate': round(len(shadows) / n, 4)}
    skip_ms = values_fn(skips, 'ms')
    if skip_ms:
        values['skipMsP50'] = round(percentile_fn(skip_ms, .5), 3)
        values['skipMsP95'] = round(percentile_fn(skip_ms, .95), 3)
    values.update(_shadow_metrics(shadows, number_fn, percentile_fn))
    skipped = skips + shadows
    manual = _manual_after_skip(window, skipped, text_fn, ts_fn)
    if manual is not None:
        values['manualAfterSkip'] = manual
    reask = _reask_after_skip(window, skipped, text_fn, ts_fn, number_fn)
    if reask is not None:
        values['reaskAfterSkip'] = reask
    return line_fn('searchNeed', 'no-data' if n < floor else 'shown', n, **values)
