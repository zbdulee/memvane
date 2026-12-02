"""Opt-in Codex exec descriptor and event guard; never launches a provider.

Reduces optional context; does not attest an empty builtin tool catalog.
Mandatory instructions, policy hooks and normal authentication remain intact.
"""

MODEL = 'gpt-6-luna'
MAX_RESPONSE_BYTES = 32768

import re


def _provider_failure(event, fallback):
    """Classify provider failures without persisting their untrusted text."""
    item = event.get('item') if isinstance(event.get('item'), dict) else {}
    parts = [event.get('message'), item.get('message'), item.get('text')]
    nested = item.get('error')
    if isinstance(nested, dict):
        parts.extend((nested.get('message'), nested.get('code')))
    elif isinstance(nested, str):
        parts.append(nested)
    detail = ' '.join(part for part in parts if isinstance(part, str)).lower()
    if re.search(r'rate.?limit|usage.?limit|quota|retry.?after|too many requests|resource_exhausted', detail):
        return 'provider_quota_waiting'
    if re.search(r'(unknown|unsupported|unavailable|not found).{0,40}model|model.{0,40}(unknown|unsupported|unavailable|not found)', detail):
        return 'provider_model_unavailable'
    if re.search(r'unauthori[sz]ed|\b401\b|not logged in|log ?in again|authenticat|invalid api key|(?:access|refresh) token', detail):
        return 'provider_auth_waiting'
    if re.search(r'content.?policy|usage.?polic|safety system|flagged|invalid_prompt', detail):
        return 'provider_content_rejected'
    if re.search(r'network|connection|websocket|transport|timed? out|http 50[234]', detail):
        return 'provider_transport_waiting'
    return fallback


EFFORTS = ('low', 'medium', 'high', 'xhigh')
BASE_OVERRIDES = (
    'approval_policy="never"',
    'project_doc_max_bytes=0', 'web_search="disabled"',
    'features.plugins=false', 'features.apps=false',
    'features.browser_use=false', 'features.in_app_browser=false',
    'features.computer_use=false', 'features.shell_tool=false',
    'features.multi_agent=false', 'features.multi_agent_v2=false',
    'features.view_image=false', 'features.skip_host_skill_discovery=true',
    'features.memories=false', 'features.goals=false',
    'model_provider="openai"', 'suppress_unstable_features_warning=true',
    # Suppress the available-skills prompt block, not mandatory policy.
    # Skills may still exist and an explicit invocation may load one.
    'skills.include_instructions=false',
)


def overrides(effort='low'):
    if not isinstance(effort, str) or effort not in EFFORTS:
        raise ValueError('invalid_effort')
    return (f'model_reasoning_effort="{effort}"', *BASE_OVERRIDES)


OVERRIDES = overrides('low')
FLAGS = ('exec', '--ignore-user-config', '--ignore-rules', '--ephemeral',
         '--skip-git-repo-check', '--sandbox', 'read-only', '--json', '--color', 'never')


def argv(*, model=MODEL, effort='low'):
    if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}', model):
        raise ValueError('invalid_model')
    result = ['codex', *FLAGS, '--model', model]
    for override in overrides(effort):
        result.extend(('-c', override))
    return result + ['-']


def child_environment(parent):
    # Do not inherit Orca transport, IDE state, credentials or debug logging vars.
    # HOME/CODEX_HOME point to existing authentication; never move/copy it.
    result = {key: parent[key] for key in
              ('HOME', 'PATH', 'TMPDIR', 'LANG', 'USER', 'LOGNAME', 'CODEX_HOME')
              if key in parent}
    result['QMD_SANDBOX'] = '1'
    return result


def _tool_name(item, item_type):
    name = item_type if isinstance(item_type, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', item_type) else 'unnamed'
    tool = item.get('tool') if isinstance(item.get('tool'), str) else item.get('name')
    if isinstance(tool, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,39}', tool):
        name += ':' + tool
    return name


def inspect_event(event, *, max_response_bytes=MAX_RESPONSE_BYTES, count_tools=False):
    """``count_tools`` (default-teacher only) reports an action item instead of raising.

    The reported item carries only its id and an identifier-shaped name, never
    arguments or output.
    """
    if type(count_tools) is not bool:
        raise ValueError('invalid_count_tools')
    if not isinstance(event, dict):
        raise ValueError('invalid_event')
    kind = event.get('type')
    if kind not in {'thread.started', 'turn.started', 'turn.completed',
                    'item.started', 'item.updated', 'item.completed',
                    'turn.failed', 'error'}:
        raise ValueError('unexpected_event')
    if kind in {'turn.failed', 'error'}:
        raise ValueError(_provider_failure(event, 'provider_error'))
    result = {'event_type': kind}
    if kind.startswith('item.'):
        item = event.get('item')
        if not isinstance(item, dict):
            raise ValueError('invalid_item')
        item_type = item.get('type')
        if item_type == 'error':
            # Do not expose raw provider errors, paths or arbitrary user content.
            raise ValueError(_provider_failure(event, 'provider_error_item'))
        if item_type not in {'agent_message', 'reasoning'}:
            if not count_tools:
                raise ValueError('unexpected_action_item')
            item_id = item.get('id')
            result['tool_item'] = {'id': item_id if isinstance(item_id, str) and len(item_id) <= 160 else None,
                                   'name': _tool_name(item, item_type)}
            return result
        result['item_type'] = item_type
        if kind == 'item.completed' and item_type == 'agent_message':
            text = item.get('text')
            if not isinstance(text, str) or len(text.encode()) > max_response_bytes:
                raise ValueError('response_budget')
            result['response'] = text
    if kind == 'turn.completed':
        usage = event.get('usage')
        if not isinstance(usage, dict):
            raise ValueError('missing_usage')
        allowed = {'input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
                   'output_tokens', 'reasoning_output_tokens'}
        result['usage'] = {k: v for k, v in usage.items()
                           if k in allowed and type(v) is int and v >= 0}
    # exec JSON currently does not report resolved model/effort or full catalogs.
    return result
