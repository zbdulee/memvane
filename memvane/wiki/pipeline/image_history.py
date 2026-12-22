"""Durable card lives and machine-published images, keyed by project-relative paths."""
from __future__ import annotations

import json
from pathlib import PurePosixPath
import time


LINEAGE = 'card_lineage'
TRANSITION = 'card_image_transition'
UPGRADE_CURSOR = 'wiki.imageHistory.cursor'
UPGRADE_DONE = 'wiki.imageHistory.complete'


def upgrade_needed(store):
    if store.meta_get(UPGRADE_DONE) is not None:
        return False
    if store.meta_get(UPGRADE_CURSOR) is not None:
        return True
    return store._conn.execute(
        "SELECT 1 FROM compile_jobs WHERE state='claimed' UNION ALL "
        "SELECT 1 FROM verify_jobs WHERE state='claimed' UNION ALL "
        "SELECT 1 FROM suppressions i WHERE i.kind='card_image' "
        'AND NOT EXISTS (SELECT 1 FROM suppressions l WHERE l.kind=? AND l.key=i.key) '
        "AND EXISTS (SELECT 1 FROM card_generations g WHERE g.target_path=i.key AND g.origin_key LIKE 'publish:%') "
        'LIMIT 1', (LINEAGE,),
    ).fetchone() is not None


def _write(cur, kind, key, sha, payload, now):
    cur.execute(
        'INSERT INTO suppressions(kind,key,body_hash,payload_json,updated_ns) VALUES(?,?,?,?,?) '
        'ON CONFLICT(kind,key) DO UPDATE SET body_hash=excluded.body_hash, '
        'payload_json=excluded.payload_json,updated_ns=excluded.updated_ns',
        (kind, key, sha, json.dumps(payload, sort_keys=True, separators=(',', ':')), now),
    )


def lineage_row(db, target):
    return db.execute('SELECT body_hash,payload_json,updated_ns FROM suppressions WHERE kind=? AND key=?',
                      (LINEAGE, target)).fetchone()


def _image_payload(row):
    return json.loads(row['payload_json'])


def image_lineage(db, target, image):
    if image is None:
        return None
    row = lineage_row(db, target)
    if row is None or row['body_hash'] != image['bodyHash']:
        return None
    life = _image_payload(row)
    if life.get('inode') != image['payload'].get('inode'):
        return None
    if life.get('converted') and not db.execute('SELECT 1 FROM pipeline_meta WHERE key=?', (UPGRADE_DONE,)).fetchone():
        return None
    if life.get('reviewState') in ('queued', 'unreviewed_disabled'):
        generation = _generation(db, life['originKey'])
        if generation.get('initialReviewJobId'):
            life['initialReviewJobId'] = generation['initialReviewJobId']
    return life


def _generation(db, origin):
    row = db.execute('SELECT id,row_json,created_ns FROM card_generations WHERE origin_key=?', (origin,)).fetchone()
    if row is None:
        return {}
    data = json.loads(row['row_json'])
    return {**data, 'id': row['id'], 'originKey': origin, 'createdNs': row['created_ns']}


def _new_life(target):
    return {'originKey': 'retained:' + target, 'action': 'created', 'reviewState': 'history_missing',
            'ambiguous': True}


def published_image(cur, target, publish, generation, transition, predecessor, now):
    """Commit an identified publish with the ownership row which authorizes it."""
    txn = publish['tx_id']
    expected = publish['expected_target_sha']
    digest, inode = publish['temp_sha'], publish['temp_ino']
    if generation is not None:
        life = _generation(cur, 'publish:' + txn)
        life['birthSha'] = digest
    elif transition and transition.get('repin'):
        life = _image_payload(lineage_row(cur, target))
    else:
        row = lineage_row(cur, target)
        if row is None or row['body_hash'] != expected or _image_payload(row).get('inode') != predecessor:
            return
        life = _image_payload(row)
    if not life.get('originKey'):
        return
    role = (transition or {}).get('role', 'creation' if generation is not None else 'replacement')
    revision = (transition or {}).get('sourceRevisionsDigest')
    if generation is not None:
        revision = generation.get('sourceRevisionsDigest')
    event = {'targetPath': target, 'originKey': life['originKey'], 'txn': txn, 'role': role,
             'previousSha': expected, 'previousInode': predecessor, 'cardSha256': digest, 'inode': inode,
             'sourceRevisionsDigest': revision}
    if transition and transition.get('review') and role == 'verify_pass':
        event['review'] = transition['review']
    if transition and transition.get('repin'):
        event['workId'] = transition['repin']['workId']
    life['inputSha'] = expected if generation is None else None
    life.pop('converted', None)
    life.pop('review', None)
    life.update(event)
    if generation is None:
        life['reviewState'] = 'history_missing'
    _write(cur, TRANSITION, txn, digest, event, now)
    _write(cur, LINEAGE, target, digest, life, now)


def repin_expected(store, target, spec):
    from memvane.wiki.pipeline.types import CARD_IMAGE_KIND, UNOWNED_CARD_KIND

    current = store.get_suppression(CARD_IMAGE_KIND, target)
    if current != spec['ledgerImage'] or store.get_suppression(UNOWNED_CARD_KIND, target) is not None:
        return False
    life = image_lineage(store._conn, target, current)
    return bool(life and not life.get('ambiguous') and life['originKey'] == spec['origin'])


def finish_repin_publish(store, cur, target, row, transition, inode, now):
    from memvane.wiki.pipeline.types import CARD_IMAGE_KIND, PipelineError

    spec = transition['repin']
    if not repin_expected(store, target, spec):
        raise PipelineError('repin_ledger_changed')
    _write(cur, CARD_IMAGE_KIND, target, row['temp_sha'], {'inode': inode}, now)
    publish = dict(row)
    publish['temp_ino'] = inode
    published_image(cur, target, publish, None, transition, spec['liveInode'], now)


def repin_image(store, target, expected_image, origin, live_inode, txn, recheck):
    """CAS the ownership pointer while the caller holds the card/workspace locks."""
    from memvane.wiki.pipeline.types import CARD_IMAGE_KIND, UNOWNED_CARD_KIND

    with store._write_tx() as cur:
        img = store.get_suppression(CARD_IMAGE_KIND, target)
        if img != expected_image or store.get_suppression(UNOWNED_CARD_KIND, target) is not None:
            return False
        life = image_lineage(cur, target, img)
        if life is None or life.get('ambiguous') or life['originKey'] != origin or not recheck():
            return False
        old_inode = img['payload']['inode']
        if old_inode == live_inode:
            return True
        if store.get_suppression(TRANSITION, txn) is not None:
            return False
        sha, now = img['bodyHash'], time.time_ns()
        event = {'targetPath': target, 'originKey': origin, 'txn': txn, 'role': 'inode_repin',
                 'previousSha': sha, 'previousInode': old_inode, 'cardSha256': sha, 'inode': live_inode}
        _write(cur, CARD_IMAGE_KIND, target, sha, {'inode': live_inode}, now)
        _write(cur, TRANSITION, txn, sha, event, now)
        _write(cur, LINEAGE, target, sha, {**life, **event}, now)
        return True


def _tag_publish_rows(cur, target, wiki_prefix, sha, inode, updated_ns):
    relative = PurePosixPath(target)
    if relative.is_absolute() or relative.as_posix() != target or '..' in relative.parts:
        return ()
    if wiki_prefix:
        if not relative.is_relative_to(wiki_prefix):
            return ()
        relative = relative.relative_to(wiki_prefix)
    rows = cur.execute(
        'SELECT tx_id,temp_sha,temp_ino,expected_target_sha,generation_json,updated_ns FROM publish_txns '
        "WHERE target_path=? AND state='published' ORDER BY updated_ns DESC, tx_id DESC", (relative.as_posix(),),
    ).fetchall()
    # The live ownership tuple anchors the newest txn. A byte-identical
    # replay publishes the temp SHA as well, but never installs its inode.
    heads = [row for row in rows if (row['temp_sha'], row['temp_ino'], row['updated_ns']) == (sha, inode, updated_ns)]
    if len(heads) != 1:
        return ()
    head = heads[0]
    chain = [head]
    while chain[-1]['generation_json'] is None:
        next_sha, before = chain[-1]['expected_target_sha'], chain[-1]['updated_ns']
        options = [row for row in rows if row['updated_ns'] < before and row['temp_sha'] == next_sha
                   and row['expected_target_sha'] != next_sha]
        if len(options) != 1:
            return ()
        chain.append(options[0])
    return chain


def _convert_card(cur, row, prefix, now):
    target, sha, inode = row['key'], row['body_hash'], _image_payload(row).get('inode')
    if type(inode) is not int or lineage_row(cur, target) is not None:
        return
    if not cur.execute("SELECT 1 FROM card_generations WHERE target_path=? AND origin_key LIKE 'publish:%' LIMIT 1",
                       (target,)).fetchone():
        return
    chain = _tag_publish_rows(cur, target, prefix, sha, inode, row['updated_ns'])
    life = _generation(cur, 'publish:' + chain[-1]['tx_id']) if chain else {}
    if not life:
        life = _new_life(target)
    if chain and len(chain) > 1:
        life.update(sourceRevisionsDigest=None, reviewState='history_missing')
    life.update(targetPath=target, cardSha256=sha, inode=inode, converted=True)
    for tx in reversed(chain):
        event = {'targetPath': target, 'originKey': life['originKey'], 'txn': tx['tx_id'],
                 'role': 'creation' if tx is chain[-1] else 'released_publish',
                 'previousSha': tx['expected_target_sha'], 'cardSha256': tx['temp_sha'], 'inode': tx['temp_ino'],
                 'converted': True}
        _write(cur, TRANSITION, tx['tx_id'], tx['temp_sha'], event, now)
        life['txn'] = tx['tx_id']
    _write(cur, LINEAGE, target, sha, life, now)


def convert_image_history(store, wiki_prefix, *, limit=128):
    """Commit one conversion page and its resume marker under the compile owner fence."""
    with store._write_tx() as cur:
        meta = dict(cur.execute('SELECT key,value FROM pipeline_meta WHERE key IN (?,?)',
                                (UPGRADE_CURSOR, UPGRADE_DONE)))
        if UPGRADE_DONE in meta:
            return True
        rows = cur.execute("SELECT key,body_hash,payload_json,updated_ns FROM suppressions WHERE kind='card_image' AND key>? "
                           'ORDER BY key LIMIT ?', (meta.get(UPGRADE_CURSOR, ''), limit + 1)).fetchall()
        now = time.time_ns()
        for row in rows[:limit]:
            _convert_card(cur, row, wiki_prefix, now)
        done = len(rows) <= limit
        key = UPGRADE_DONE if done else UPGRADE_CURSOR
        value = str(now) if done else rows[limit - 1]['key']
        cur.execute('INSERT INTO pipeline_meta(key,value) VALUES(?,?) '
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))
        if done:
            cur.execute('DELETE FROM pipeline_meta WHERE key=?', (UPGRADE_CURSOR,))
        return done


def normalize_transition(transition):
    from memvane.wiki.pipeline.review_reload import revisions_digest_of
    if transition is None:
        return None
    result = dict(transition)
    result['sourceRevisionsDigest'] = revisions_digest_of(result.pop('sourceRevisions', None))
    return result


class ImageHistoryMixin:
    def image_history_complete(self):
        return self.meta_get(UPGRADE_DONE) is not None

    def image_history_upgrade_needed(self):
        return upgrade_needed(self)

    def convert_image_history(self, wiki_prefix, *, limit=128):
        return convert_image_history(self, wiki_prefix, limit=limit)

    def current_image_lineage(self, target):
        return image_lineage(self._conn, target, self.get_suppression('card_image', target))

    def read_image_lineages(self, images):
        return {key: image_lineage(self._conn, key, img) for key, img in images.items()}

    def repin_card_inode(self, project_root, wiki_root, target_path, *, expected_image, origin, operation_id,
                         lock_context, authorize):
        from memvane.wiki.pipeline.publish import repin_card_inode
        return repin_card_inode(self, project_root, wiki_root, target_path, expected_image=expected_image,
                               origin=origin, operation_id=operation_id, lock_context=lock_context, authorize=authorize)


def finish_publish_image(store, cur, tx_id, state, card_image, no_op, now):
    from memvane.wiki.pipeline.decisions import insert_generation, remember_card_image
    from memvane.wiki.pipeline.types import PipelineError

    row = cur.execute('SELECT * FROM publish_txns WHERE tx_id=?', (tx_id,)).fetchone()
    generation = json.loads(row['generation_json'] or 'null')
    transition = None
    if isinstance(generation, dict) and 'transition' in generation:
        transition, generation = generation['transition'], generation['generation']
    if state == 'published' and transition and transition.get('repin'):
        if card_image is None:
            raise PipelineError('repin_output_unproved')
        target, inode = card_image
        finish_repin_publish(store, cur, target, row, transition, inode if no_op else row['temp_ino'], now)
        return
    if no_op:
        if isinstance(generation, dict) and generation.get('initialReviewJobId'):
            cur.execute("DELETE FROM verify_jobs WHERE job_id=? AND state='queued' "
                        "AND json_extract(payload_json,'$._publishOrigin')=?",
                        (generation['initialReviewJobId'], 'publish:' + tx_id))
        return
    if isinstance(generation, dict):
        insert_generation(cur, generation, 'publish:' + tx_id, now)
    # Rule 1: rejected ownership never creates authoritative image history.
    if state == 'published' and card_image is not None and remember_card_image(cur, card_image, row, now):
        target, predecessor = card_image
        published_image(cur, target, row, generation, transition, predecessor, now)
