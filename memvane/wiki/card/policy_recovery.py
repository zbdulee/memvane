"""Inspect the current policy and card bytes for pending extraction ordinals."""


def recovery_target(root, rel):
    from memvane.wiki.card.api import snapshot_bytes
    from memvane.settings.api import SkipPaths
    if not isinstance(rel, str) or not rel.endswith('.md'):
        return None
    try:
        if SkipPaths.physical_path(root, rel) != rel:
            return None
        path = root / rel
        if path.lstat().st_size > 5_000_000:
            return None
        result = snapshot_bytes(path, strict=True)
        if result is not None and SkipPaths.physical_path(root, rel) == rel:
            return result[0]['sha256'], result[1].decode('utf-8')
    except (OSError, ValueError):
        pass
    return None


def eligible_recovery_targets(root, policy, payload):
    from memvane.wiki.card.api import auto_writable_text, card_sources_allowed
    from memvane.settings.api import excluded_source

    binding = payload.get('recovery')
    images = dict(binding.get('images', ())) if binding else {}
    pending = payload.get('pending', ())
    eligible = []
    captures = {}
    for item in pending:
        if binding and item['ordinal'] not in binding.get('ordinals', ()):
            continue
        if any(excluded_source(path, policy) for path in item['paths']):
            continue
        target = item['target']
        if target is not None and target not in captures:
            captures[target] = recovery_target(root, target)
        captured = captures.get(target)
        if target is not None and (captured is None or not auto_writable_text(captured[1])[0]
                                   or not card_sources_allowed(captured[1], policy, include_declared=True)):
            continue
        image = captured[0] if captured else None
        eligible.append((item, images.get(target, image) if binding and binding.get('answered') else image))
    if binding and not binding.get('answered'):
        reserved = set(binding.get('ordinals', ()))
        if len(eligible) != sum(item['ordinal'] in reserved for item in pending):
            return []
    return eligible
