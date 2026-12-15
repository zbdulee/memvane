"""``worker.compile_candidate``'s reading of a writer answer, for tests that run the writer in process."""
import json


def compile_candidate_answer(code, output):
    """The dict ``compile_candidate`` returns for the writer's exit code and stdout, or None."""
    try:
        parsed = json.loads(output or '{}')
    except json.JSONDecodeError:
        return None
    deferred = (code == 1 and isinstance(parsed, dict) and parsed.get('action') == 'deferred'
                and parsed.get('reason') == 'discard_intent_pending')
    return parsed if (not code and isinstance(parsed, dict)) or deferred else None
