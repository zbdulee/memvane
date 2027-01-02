"""Which local path of the accepted selector is gone, and whether its model only moved.

The live policy names three paths outside the namespace: the interpreter, the
adapter and the model directory (``trainerArgv``). Without the interpreter or the
model nothing here can repair the selector, so maintenance records the fixed
reason (``selector_renewal_observation``) and waits. A missing adapter is no such
reason: an upgrade removes the old version's, and the renewal names the new one.
Every check is a read: a hook asks whether the path is back without starting a
process or hashing a file.
"""
from __future__ import annotations

import os
from pathlib import Path

PYTHON = 'selector_python_missing'
MODEL = 'selector_model_missing'
REASONS = frozenset((PYTHON, MODEL))
# The refusals a missing path causes (``adapter.model_identity``, ``selector_heal``, ``default_renewal_plan``).
_CAUSED = ('missing_local_model', 'learning_runtime_not_installed', 'learning_runtime_changed',
           'renewal_runtime_changed', 'learning_profile_rebind_required')
# What an unreadable or foreign record raises; such a record names no missing path.
_UNREADABLE = (OSError, ValueError, TypeError, KeyError, RuntimeError)


class PathWait(Exception):
    """A maintenance run ends here: ``str(self)`` is the reason, recorded before it is raised.

    ``pending``: a staged runtime activation can still change the answer, so the
    request backs off instead of settling.
    """
    def __init__(self, reason, *, pending=False):
        super().__init__(reason)
        self.pending = pending


def _absent(path):
    """Only a path that does not exist: an unreadable one is another failure."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _model_absent(model):
    from memvane.learning.context_learning.adapter import MODEL_FILES
    return _absent(model) or any(_absent(Path(model) / name) for name in MODEL_FILES)


def _default_root(decision):
    from memvane.learning.default_enrollment import selected_namespace
    return selected_namespace(decision['projectRoot'], Path(decision['journalPath']).parent, decision['installId'])


def _serving_root(decision):
    """The namespace this install selects with: another one the settings name, else its default one.

    A default namespace left behind by an explicit profile serves nothing, so its
    lost model is no reason to wait. A renewal stopped between its files hides
    the profile from the settings reader; the default namespace answers then.
    """
    from memvane.learning import selector_maintenance
    from memvane.learning.context_learning import selector_heal, shared_root
    from memvane.settings import api as settings
    project = Path(decision['projectRoot'])
    root = _default_root(decision)
    named = shared_root._safe_root(settings.find_project_config(str(project))['config'], project)
    if named is not None and Path(named) != root:
        return Path(named)
    if os.path.lexists(root / selector_heal.POLICY):
        return root
    return selector_maintenance._selector_state(project)


def _accepted(decision):
    """``trainerArgv`` of the live policy this install selects with, or None."""
    from memvane.learning.context_learning import selector_heal
    try:
        root = _serving_root(decision)
        return None if root is None else selector_heal._policy(root)['trainerArgv']
    except _UNREADABLE:
        return None


def _runtime():
    """The activated official runtime's ``(interpreter, model directory)``, or Nones."""
    from memvane.learning.context_learning import selector_heal
    try:
        return selector_heal.official_runtime()
    except _UNREADABLE:
        return None, None


def _default_identity(decision):
    """The model identity the default enrollment's grant binds; None when another profile serves."""
    from memvane.learning import default_enrollment, project_learning_setup as setup
    from memvane.learning.context_learning import project_scope
    from memvane.learning.context_learning.dataset import read_private_json
    try:
        root = _default_root(decision)
        if _serving_root(decision) != root:
            return None
        if default_enrollment.profile_kind_readonly(root, decision['projectRoot']) not in setup.DEFAULT_MODES:
            return None
        return read_private_json(root / project_scope.NAME)['proposal']['binding']['modelIdentitySha256']
    except _UNREADABLE:
        return None


def _attested_identity():
    """The model identity the active runtime was proved with (``active.json``), or None."""
    from memvane.learning.context_learning.dataset import read_private_json
    from memvane.learning.context_learning.runtime_setup import default_managed_root
    try:
        return read_private_json(default_managed_root() / 'active.json')['attestation']['base_model_sha256']
    except _UNREADABLE:
        return None


def _same_accepted_model(root, row):
    """The grant in ``root`` binds the model identity the setup record ``row`` accepted.

    A renewal that rebound a moved model directory never rewrites the setup
    record. Every use of the grant and of the profile hashes the current
    directory against that identity.
    """
    from memvane.learning.context_learning import project_scope
    from memvane.learning.context_learning.dataset import read_private_json
    accepted = row.get('profileProposal')
    if not isinstance(accepted, dict):
        return False
    binding = read_private_json(Path(root) / project_scope.NAME)['proposal']['binding']
    return binding['modelIdentitySha256'] == accepted.get('modelIdentitySha256')


def planned_argv(root, row, argv, planned):
    """``argv`` with the setup plan's adapter, and with its model directory when only that path moved."""
    moved = argv[2] != planned[2] and _same_accepted_model(root, row)
    return [argv[0], planned[1], planned[2] if moved else argv[2]]


def relocated(decision, argv=None):
    """The active runtime's model directory when it holds the accepted model at another path, else None.

    The recorded identities only say a renewal is worth a run; the renewal
    hashes the directory itself before it rebinds (``default_renewal_plan``).
    """
    argv = _accepted(decision) if argv is None else argv
    interpreter, model = _runtime()
    if argv is None or model is None or model == argv[2] or interpreter != argv[0]:
        return None
    identity = _default_identity(decision)
    return model if identity is not None and identity == _attested_identity() else None


def missing(decision):
    """The reason of the interpreter or model that is gone, or None."""
    argv = _accepted(decision)
    if argv is None:
        interpreter, model = _runtime()
    else:
        interpreter, model = argv[0], relocated(decision, argv) or argv[2]
    if interpreter is not None and _absent(interpreter):
        return PYTHON
    return MODEL if model is not None and _model_absent(model) else None


def classify(decision, exc):
    """The missing path a failed run stopped at, or None for any other failure.

    Only a file that was not found or a refusal a missing path causes counts: a
    changed namespace or policy keeps its own reason even when its paths are gone.
    """
    if not isinstance(exc, (FileNotFoundError, NotADirectoryError)) and not str(exc).startswith(_CAUSED):
        return None
    return missing(decision)


def activation_pending():
    """A runtime activation is staged and not yet proved: it may name another model directory."""
    from memvane.learning import runtime_activation
    try:
        return os.path.lexists(runtime_activation._root() / runtime_activation.PENDING)
    except _UNREADABLE:
        return False


def still_missing(decision, reason):
    """The recorded ``reason`` holds and no staged activation can change it."""
    return not activation_pending() and missing(decision) == reason


def _learning_off(decision):
    from memvane.learning import default_enrollment
    from memvane.learning.context_learning import learning_profile
    project = Path(decision['projectRoot'])
    return default_enrollment._opted_out(project, learning_profile.effective_settings(project)) == 'disabled'


def restorable(decision):
    """Learning is off and a stopped renewal still holds its old pair: putting that back needs none of the paths."""
    from memvane.learning import selector_maintenance
    return selector_maintenance._stopped_renewal(decision) and _learning_off(decision)


def due(decision):
    """A settled default enrollment needs a run.

    A path is gone, its model moved with the runtime, or a rebind stopped between
    its writes (the live policy may already name the new directory).
    """
    from memvane.learning import selector_maintenance
    if _default_identity(decision) is None or _learning_off(decision):
        return False
    return (missing(decision) is not None or relocated(decision) is not None
            or selector_maintenance._stopped_renewal(decision))


def waiting(decision):
    """The reason the running version's maintenance waits for a path, or None (learning off: None)."""
    from memvane.learning import selector_renewal_observation as observation
    row = observation.read(decision)
    if row is None or row['reason'] not in REASONS or not still_missing(decision, row['reason']):
        return None
    return None if _learning_off(decision) else row['reason']
