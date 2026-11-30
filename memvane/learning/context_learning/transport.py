"""Explicit, default-off teacher transport. Never called by recall/hooks.

Only normalized stored samples cross the provider boundary. Authorization and
optional hook audits are trusted-caller assertions, not runtime certifications.
"""
import json
import os
from pathlib import Path
import selectors
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from memvane.kernel.process import stop_owned as _stop_owned

from . import claude_adapter, codex_adapter
from .contracts import validate_request
from .offline import save_provisional_batch
from .store import canonical, database
from .teacher import prompt, validate_response
from .teacher_stream import TeacherStream, TransportFailure
from .teacher_stream import _numeric_usage as _numeric_usage, _unique_object as _unique_object

_SERIAL = threading.Lock()
MAX_OUTPUT_BYTES = 131072
DEFAULT_TIMEOUT = 45
_CLAUDE_BUILTINS = ('cc-plugin-agents-md@builtin', 'cc-plugin-telemetry@builtin',
                    'cc-plugin-plugin-authoring@builtin')


def _validate_invocation(sample, host, optional_hooks_audited, timeout, cancel):
    """Check the invocation contract before acquiring the transport lock."""
    validate_request(sample)
    if host not in ('claude', 'codex') or host != sample['host']:
        raise TransportFailure('host_mismatch')
    if type(optional_hooks_audited) is not bool:
        raise TransportFailure('invalid_authorization')
    if host == 'codex' and not optional_hooks_audited:
        raise TransportFailure('optional_hooks_not_audited')
    if type(timeout) not in (int, float) or not 0 < timeout <= DEFAULT_TIMEOUT:
        raise TransportFailure('invalid_timeout')
    if cancel is not None and not callable(cancel):
        raise TransportFailure('invalid_cancellation')


def run_teacher(sample, *, enabled=False, **options):
    if enabled is not True:return {'status':'disabled','cli_invocations':0}
    from memvane.runtime.api import provider
    from .local_cycle import ResourceDeferred
    try:
        with provider():return _run_teacher_admitted(sample,enabled=True,**options)
    except ResourceDeferred as exc:
        return {'status':'deferred_resource','reason':str(exc),'cli_invocations':0}


def _run_teacher_admitted(sample, *, enabled=False, host=None, timeout=DEFAULT_TIMEOUT,
                cancel=None, optional_hooks_audited=False, disabled_plugin_ids=(),
                model=None):
    """One bounded CLI start, no fallback/retries. Return labels, never review.

    For Codex, optional_hooks_audited acknowledges caller verified installed
    optional hooks are inert in a non-Git cwd with the minimal environment.
    Codex retains builtin context; its exec stream is not an empty-catalog proof.
    Caller must not log the returned labels when they contain private excerpts.
    """
    from memvane.runtime.types import PreSendDeferred
    report = {'status': 'disabled', 'cli_invocations': 0,
              'resolved_model': 'unreported', 'resolved_effort': 'unreported'}
    if enabled is not True:
        return report
    report['status'] = 'failed'
    process = None
    locked = False
    try:
        _validate_invocation(sample, host, optional_hooks_audited, timeout, cancel)
        if cancel is not None and cancel():
            raise TransportFailure('cancelled')
        locked = _SERIAL.acquire(blocking=False)
        if not locked:
            raise TransportFailure('transport_busy')
        environment = codex_adapter.child_environment(os.environ)
        if host == 'claude':
            if not isinstance(disabled_plugin_ids, (list, tuple)):
                raise TransportFailure('invalid_disabled_plugin_ids')
            if 'cc-plugin-sec-default@builtin' in disabled_plugin_ids:
                raise TransportFailure('security_policy_override_forbidden')
            ids = list(disabled_plugin_ids) + list(_CLAUDE_BUILTINS)
            args = claude_adapter.argv(disabled_plugin_ids=ids, model=model or 'sonnet')
            environment.update(CLAUDE_CODE_EFFORT_LEVEL='low',
                               CLAUDE_CODE_MAX_OUTPUT_TOKENS='1200',
                               CLAUDE_CODE_MAX_RETRIES='0',
                               CLAUDE_CODE_AUTO_CONNECT_IDE='0')
        else:
            args = codex_adapter.argv(model=model or codex_adapter.MODEL)
        executable = shutil.which(host, path=environment.get('PATH', os.defpath))
        if not executable:
            raise TransportFailure('missing_cli')
        args[0] = executable
        report.update(requested_model=model or ('sonnet' if host == 'claude' else codex_adapter.MODEL),
                      requested_effort='low', events={}, usage={},
                      catalog_evidence='unverified' if host == 'claude'
                      else 'not-reported-by-exec')
        body = prompt(sample).encode()
        with tempfile.TemporaryDirectory(prefix='qmd-teacher-') as cwd:
            directory = Path(cwd)
            if any((p / '.git').exists() for p in (directory, *directory.parents)):
                raise TransportFailure('git_ancestor_present')
            deadline = time.monotonic() + timeout
            from memvane.runtime.api import provider_popen
            process = provider_popen(args, cwd=cwd, env=environment,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True)
            report['cli_invocations'] = 1
            total = 0
            buffer = b''
            events = TeacherStream(host, report, disabled_plugin_ids=disabled_plugin_ids)
            with selectors.DefaultSelector() as selector:
                for stream, tag in ((process.stdout, 'stdout'), (process.stderr, 'stderr')):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, tag)
                os.set_blocking(process.stdin.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE, 'stdin')
                offset = 0
                while selector.get_map():
                    if cancel is not None and cancel():
                        raise TransportFailure('cancelled')
                    if time.monotonic() >= deadline:
                        raise TransportFailure('timeout')
                    for key, _ in selector.select(min(.05, max(0, deadline-time.monotonic()))):
                        if key.data == 'stdin':
                            try:
                                offset += os.write(key.fd, body[offset:])
                            except BlockingIOError:
                                continue
                            except BrokenPipeError:
                                raise TransportFailure('stdin_closed')
                            if offset == len(body):
                                selector.unregister(key.fileobj)
                                key.fileobj.close()
                            continue
                        try:
                            chunk = os.read(key.fd, 8192)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        total += len(chunk)
                        if total > MAX_OUTPUT_BYTES:
                            raise TransportFailure('output_budget')
                        if key.data == 'stderr':
                            # Drain/count; never persist or return raw CLI stderr.
                            report['stderr_present'] = True
                            continue
                        buffer += chunk
                        while b'\n' in buffer:
                            line, buffer = buffer.split(b'\n', 1)
                            events.accept(line)
                    report['stream_bytes'] = total
            if buffer.strip():
                raise TransportFailure('unterminated_event')
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise TransportFailure('timeout')
            while process.poll() is None:
                if cancel is not None and cancel():
                    raise TransportFailure('cancelled')
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise TransportFailure('timeout')
                try:
                    process.wait(timeout=min(.05, remaining))
                except subprocess.TimeoutExpired:
                    pass
            if process.returncode != 0:
                raise TransportFailure('cli_failed')
            if not events.initialized or not events.completed:
                raise TransportFailure('incomplete_stream')
            if cancel is not None and cancel():
                raise TransportFailure('cancelled')
            try:
                labels = validate_response('\n'.join(events.parts).encode(), sample)
            except (ValueError, TypeError, AttributeError):
                raise TransportFailure('invalid_labels')
            report.update(status='completed', labels=labels, label_status='provisional',
                          schema_result='passed')
    except PreSendDeferred:
        report.update(status='deferred_resource',reason='pre_send_resource_deferred')
    except TransportFailure as exc:
        report['reason'] = str(exc)  # Only our fixed reason codes.
    except (ValueError, TypeError, KeyError, AttributeError):
        report['reason'] = 'invalid_input'
    except (OSError, sqlite3.Error):
        report['reason'] = 'transport_unavailable'
    except Exception:
        report['reason'] = 'transport_internal_error'
    finally:
        try:
            if process is not None:
                try:
                    if not _stop_owned(process):
                        report.update(status='failed', reason='transport_cleanup_unavailable')
                except (OSError, subprocess.SubprocessError):
                    report.update(status='failed', reason='transport_cleanup_unavailable')
                finally:
                    for stream in (process.stdin, process.stdout, process.stderr):
                        if stream is not None:
                            stream.close()
        finally:
            if locked:
                _SERIAL.release()
    return report


def label_request(state_dir, request_id, *, enabled=False, host=None, **options):
    """Explicitly label an already stored request, atomically as provisional.

    No capture or automatic promotion; original recall behavior is unaffected.
    On failure return a safe status, never partial labels or raw provider errors.
    """
    if enabled is not True:
        return {'status': 'disabled', 'cli_invocations': 0}
    result = {'status': 'failed', 'cli_invocations': 0}
    try:
        with database(state_dir) as db:
            row = db.execute('SELECT body FROM samples WHERE request_id=?', (request_id,)).fetchone()
            if row is None:
                return {'status': 'failed', 'reason': 'unknown_or_deleted_request', 'cli_invocations': 0}
            sample = json.loads(row[0])
        result = run_teacher(sample, enabled=True, host=host, **options)
        if result['status'] != 'completed':
            return result
        labels = result.pop('labels')
        if options.get('cancel') is not None and options['cancel']():
            result.update(status='failed', reason='cancelled')
            return result
        try:
            result['stored_labels'] = save_provisional_batch(state_dir, sample, labels)
        except (ValueError, OSError, sqlite3.Error):
            result.update(status='failed', reason='provisional_storage_rejected', label_status='not-stored')
        return result
    except Exception:
        result.pop('labels', None)
        result.update(status='failed', reason='storage_unavailable')
        return result
