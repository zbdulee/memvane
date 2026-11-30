"""Validation and phase tracking for a single teacher response stream."""

import json

from . import claude_adapter, codex_adapter

_CLAUDE_EVENTS = ('system', 'assistant', 'stream_event', 'rate_limit_event', 'result')
_CODEX_EVENTS = ('thread.started', 'turn.started', 'turn.completed', 'item.started',
                 'item.updated', 'item.completed', 'turn.failed', 'error')


class TransportFailure(Exception):
    """A fixed transport failure code safe to include in a report."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TransportFailure('duplicate_event_key')
        result[key] = value
    return result


def _numeric_usage(value):
    if not isinstance(value, dict):
        return {}
    allowed = {'input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens',
               'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens',
               'reasoning_output_tokens', 'thinking_tokens'}
    return {k: v for k, v in value.items()
            if k in allowed and type(v) is int and v >= 0}


class TeacherStream:
    """Accept complete event lines and record only checked metadata and label text."""

    def __init__(self, host, report, *, disabled_plugin_ids):
        self.host = host
        self.report = report
        self.disabled_plugin_ids = disabled_plugin_ids
        self.initialized = False
        self.turn_started = False
        self.completed = False
        self.parts = []

    def accept(self, line):
        if not line.strip():
            return
        try:
            event = json.loads(line, object_pairs_hook=_unique_object)
        except (UnicodeError, json.JSONDecodeError):
            raise TransportFailure('invalid_event_json')
        if not isinstance(event, dict):
            raise TransportFailure('invalid_event')
        kind = event.get('type')
        known = _CLAUDE_EVENTS if self.host == 'claude' else _CODEX_EVENTS
        if kind not in known:
            raise TransportFailure('unexpected_event')
        if self.completed:
            raise TransportFailure('event_after_completion')
        events = self.report['events']
        events[kind] = events.get(kind, 0) + 1
        if self.host == 'claude':
            self._claude_event(event, kind)
        else:
            self._codex_event(event, kind)

    def _claude_event(self, event, kind):
        try:
            metadata = claude_adapter.inspect_event(event, inventory_ids=self.disabled_plugin_ids)
        except claude_adapter.StartupRejected as exc:
            self.report['startup'] = exc.metadata
            raise TransportFailure('startup_rejected')
        except (ValueError, TypeError, AttributeError):
            raise TransportFailure('unsafe_or_invalid_event')
        # Streaming tool blocks are outside message.content.
        stream = event.get('event', {})
        block = stream.get('content_block') if isinstance(stream, dict) else None
        if isinstance(block, dict) and block.get('type') in ('tool_use', 'server_tool_use', 'tool_result'):
            raise TransportFailure('unexpected_tool_block')
        if metadata:
            self._claude_startup(metadata)
        elif kind == 'system':
            raise TransportFailure('unexpected_system_event')
        elif not self.initialized:
            raise TransportFailure('response_before_init')
        if kind == 'result':
            self._claude_result(event)

    def _claude_startup(self, metadata):
        if self.initialized:
            raise TransportFailure('duplicate_init')
        self.initialized = True
        self.report['startup'] = metadata
        self.report['catalog_evidence'] = (
            'runtime-empty-except-plugins' if metadata['plugin_warnings'] else 'runtime-empty')
        self.report['plugin_warnings'] = metadata['plugin_warnings']
        self.report['resolved_model'] = metadata['resolved_model']
        self.report['resolved_effort'] = metadata['reported_effort']

    def _claude_result(self, event):
        if event.get('is_error') is not False or event.get('subtype') != 'success':
            raise TransportFailure('provider_error')
        turns = event.get('num_turns')
        if turns is not None and (type(turns) is not int or turns != 1):
            raise TransportFailure('turn_budget')
        response = event.get('result')
        if not isinstance(response, str):
            raise TransportFailure('invalid_result')
        self.parts = [response]
        self.report['usage'] = _numeric_usage(event.get('usage'))
        self.completed = True

    def _codex_event(self, event, kind):
        try:
            checked = codex_adapter.inspect_event(event)
        except (ValueError, TypeError, AttributeError):
            raise TransportFailure('unsafe_or_invalid_event')
        if kind in ('thread.started', 'turn.started'):
            self._codex_start(kind)
        elif not self.initialized:
            raise TransportFailure('response_before_init')
        if kind.startswith('item.') and not self.turn_started:
            raise TransportFailure('item_before_turn')
        if 'response' in checked:
            self.parts.append(checked['response'])
        if kind == 'turn.completed':
            if not self.turn_started:
                raise TransportFailure('completion_before_turn')
            self.report['usage'] = checked['usage']
            self.completed = True

    def _codex_start(self, kind):
        if kind == 'thread.started':
            if self.initialized:
                raise TransportFailure('duplicate_init')
            self.initialized = True
        elif not self.initialized:
            raise TransportFailure('response_before_init')
        elif self.turn_started:
            raise TransportFailure('turn_budget')
        else:
            self.turn_started = True
