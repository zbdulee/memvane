"""Inputs, cadence and resume decisions for a shared selector training cycle."""
from __future__ import annotations

import json
import re


def initial_input_view(current, requested_view, edit_view):
    input_view = current.get("model_input_view") if current else requested_view
    if requested_view == edit_view and current is not None and input_view != edit_view:
        return input_view, "multilingual_migration_required"
    if input_view == edit_view and requested_view != edit_view:
        return input_view, "multilingual_policy_revoked"
    return input_view, None


def resumed_input_view(old, input_view):
    if not old:
        return input_view
    status, evidence_json = old
    # Older trained heads without a view marker resume with the legacy view.
    if status in ("trained", "evaluated"):
        evidence = json.loads(evidence_json)
        pointer = evidence.get("pointer") if status == "evaluated" else None
        return (pointer or evidence).get("model_input_view")
    # A previous uncommitted head can retry in the requested view.
    if status in ("training", "failed", "deferred"):
        return json.loads(evidence_json).get("model_input_view", input_view)
    return input_view


def training_request(train, artifact_path, evidence, input_view):
    request = {
        "schema_version": 1,
        "train": [{k: v for k, v in case.items() if k != "project_key"} for case in train],
        "artifact_path": artifact_path,
        "manifest_sha256": evidence,
    }
    if input_view is not None:
        request["model_input_view"] = input_view
    return request


def due_threshold(rows, threshold, policy):
    """Fresh document/revision families advance a review, but still need N cases."""
    prior = [row for row in rows if row[10] is not None]
    incoming = [row for row in rows if row[10] is None]
    if not prior or not incoming:
        return threshold, "count"
    known = set().union(*(set(json.loads(row[9])) for row in prior))
    known_corpora = {row[8] for row in prior}
    for row in incoming:
        keys = json.loads(row[9])
        if row[8] not in known_corpora:
            return min(threshold, policy["batchMin"]), "corpus_change"
        if any(key.startswith(("document:", "revision:", "body:")) and key not in known
               for key in keys):
            return min(threshold, policy["batchMin"]), "document_change"
    # Cheap subject-shift signal for questions about unchanged documents.
    # It cannot establish semantic novelty; low lexical overlap only changes
    # scheduling and never counts as evidence of better model quality.
    stop = {"what", "which", "where", "when", "who", "why", "how", "does",
            "about", "from", "with", "this", "that", "the", "and", "for"}
    def topic(row):
        prompt = json.loads(row[3])["prompt"]["text"].casefold()
        return {word for word in re.findall(r"[^\W_]{2,}", prompt) if word not in stop}
    previous = [topic(row) for row in prior]
    for row in incoming:
        current = topic(row)
        if (len(current) >= 2 and previous
                and max((len(current & old) / len(current | old) if old else 0)
                        for old in previous) < .2):
            return min(threshold, policy["batchMin"]), "new_question_topic"
    return threshold, "count"


def _regression_reason(incumbent, candidate):
    if candidate["exact"] < incumbent["exact"]:
        return "aggregate_regression"
    if any(candidate["projects"].get(key, {}).get("exact", 0) < group["exact"]
           for key, group in incumbent["projects"].items()):
        return "project_regression"
    return None
