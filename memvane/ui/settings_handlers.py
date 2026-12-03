"""Global settings HTTP handlers for wiki extractor, teacher model, and search-need gate."""
from __future__ import annotations

import re

SEARCH_NEED_MODES = frozenset({'on', 'shadow', 'off'})


def wiki_extractor_settings(handler, query):
    from memvane.wiki.engines import api as engines
    if query:
        return handler._error(400, 'query_invalid')
    return handler._json(200, engines.extractor_settings(home=handler.app.home))


def teacher_model_settings(handler, query):
    from memvane.learning.teacher_settings import api as teacher
    if query:
        return handler._error(400, 'query_invalid')
    return handler._json(200, teacher.settings(home=handler.app.home))


def put_teacher_model(handler, query):
    from memvane.learning.teacher_settings import api as teacher
    body = handler._body()
    if body is None:
        return None
    if query or set(body) != {'host', 'model'}:
        return handler._error(400, 'teacher_model_invalid')
    try:
        selected = teacher.set_model(**body, home=handler.app.home)
    except ValueError as exc:
        if str(exc) in ('teacher_model_invalid', 'teacher_model_unavailable'):
            return handler._error(400, str(exc))
        return handler._error(409, 'teacher_model_settings_unavailable')
    except (OSError, RecursionError):
        return handler._error(409, 'teacher_model_settings_unavailable')
    return handler._json(200, {'host': body['host'], 'model': selected})


def put_teacher_effort(handler, query):
    from memvane.learning.teacher_settings import api as teacher
    body = handler._body()
    if body is None:
        return None
    if query or set(body) != {'host', 'effort'}:
        return handler._error(400, 'teacher_effort_invalid')
    try:
        selected = teacher.set_effort(**body, home=handler.app.home)
    except ValueError as exc:
        if str(exc) == 'teacher_effort_invalid':
            return handler._error(400, str(exc))
        return handler._error(409, 'teacher_model_settings_unavailable')
    except (OSError, RecursionError):
        return handler._error(409, 'teacher_model_settings_unavailable')
    updated = teacher.settings(home=handler.app.home)[body['host']]
    return handler._json(200, {'host': body['host'], 'effort': selected, 'options': updated['options']})


def put_wiki_extractor_cli(handler, query):
    from memvane.wiki.engines import api as engines, types as engine_types
    body = handler._body()
    if body is None:
        return None
    if query or set(body) - {'phase'} != {'cli'} or body['cli'] not in engine_types.CLI_CHOICES:
        return handler._error(400, 'extractor_cli_invalid')
    if 'phase' in body and body['phase'] not in engine_types.EFFORT_PHASES:
        return handler._error(400, 'extractor_cli_phase_invalid')
    try:
        engines.set_extractor_cli(**body, home=handler.app.home)
    except (OSError, ValueError, RecursionError):
        return handler._error(409, 'extractor_settings_unavailable')
    return handler._json(200, body)


def wiki_extractor_models(handler, query):
    from memvane.wiki.engines import api as engines, types as engine_types
    values = query.get('cli', [])
    if set(query) != {'cli'} or len(values) != 1 or values[0] not in engine_types.DEFAULT_MODELS:
        return handler._error(400, 'extractor_cli_invalid')
    return handler._json(200, engines.extractor_models(values[0]))


def put_wiki_extractor_model(handler, query):
    from memvane.wiki.engines import api as engines, types as engine_types
    body = handler._body()
    if body is None:
        return None
    if query or set(body) - {'phase'} != {'cli', 'model'} or body['cli'] not in tuple(engine_types.DEFAULT_MODELS):
        return handler._error(400, 'extractor_cli_invalid')
    cli, model = body['cli'], body['model']
    if 'phase' in body and body['phase'] not in engine_types.EFFORT_PHASES:
        return handler._error(400, 'extractor_model_phase_invalid')
    if model is not None and not engine_types.valid_model(cli, model):
        return handler._error(400, 'extractor_model_invalid')
    try:
        engines.set_extractor_model(cli, model, phase=body.get('phase'), home=handler.app.home)
    except (OSError, ValueError, RecursionError):
        return handler._error(409, 'extractor_settings_unavailable')
    return handler._json(200, body)


def put_wiki_extractor_effort(handler, query):
    from memvane.wiki.engines import api as engines, types as engine_types
    body = handler._body()
    if body is None:
        return None
    if query or set(body) != {'cli', 'phase', 'effort'} or not engine_types.valid_effort_choice(**body):
        return handler._error(400, 'extractor_effort_invalid')
    try:
        engines.set_extractor_effort(**body, home=handler.app.home)
    except (OSError, ValueError, RecursionError):
        return handler._error(409, 'extractor_settings_unavailable')
    return handler._json(200, body)


def search_need_settings(handler, query):
    from memvane.recall import api as recall
    if query:
        return handler._error(400, 'query_invalid')
    return handler._json(200, recall.search_need_settings(home=handler.app.home))


def put_search_need_mode(handler, query):
    from memvane.recall import api as recall
    body = handler._body()
    if body is None:
        return None
    if query or set(body) != {'mode'} or not isinstance(body['mode'], str) or body['mode'] not in SEARCH_NEED_MODES:
        return handler._error(400, 'search_need_mode_invalid')
    try:
        updated = recall.set_search_need_mode(body['mode'], home=handler.app.home)
    except (OSError, ValueError, RecursionError):
        return handler._error(409, 'search_need_settings_unavailable')
    return handler._json(200, updated)


ROUTES = (
    ('GET', re.compile(r'/api/wiki-extractor-settings'), wiki_extractor_settings),
    ('GET', re.compile(r'/api/search-need-settings'), search_need_settings),
    ('POST', re.compile(r'/api/search-need-settings/mode'), put_search_need_mode),
    ('GET', re.compile(r'/api/teacher-model-settings'), teacher_model_settings),
    ('POST', re.compile(r'/api/teacher-model-settings/model'), put_teacher_model),
    ('POST', re.compile(r'/api/teacher-model-settings/effort'), put_teacher_effort),
    ('POST', re.compile(r'/api/wiki-extractor-settings/cli'), put_wiki_extractor_cli),
    ('GET', re.compile(r'/api/wiki-extractor-settings/models'), wiki_extractor_models),
    ('POST', re.compile(r'/api/wiki-extractor-settings/model'), put_wiki_extractor_model),
    ('POST', re.compile(r'/api/wiki-extractor-settings/effort'), put_wiki_extractor_effort),
)
