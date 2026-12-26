"""Server-side speaker identity and the private developer memory namespace."""

import hashlib


DEVELOPER_PLATFORMS = ('developer', 'developer-local', 'developer-mock')


def viewer_key(platform, author_id):
    return platform + ':v2:' + hashlib.sha256(author_id.encode()).hexdigest()[:40]


def developer_keys(identifier):
    return tuple(viewer_key(platform, identifier) for platform in DEVELOPER_PLATFORMS)


OWNER_MEMORY = """
    AND EXISTS (SELECT 1 FROM memory_sources x WHERE x.memory_id=m.memory_id)
    AND NOT EXISTS (SELECT 1 FROM memory_sources x WHERE x.memory_id=m.memory_id AND NOT EXISTS (
        SELECT 1 FROM developer_memory_sources d JOIN source_events s ON s.id=d.event_id
        WHERE d.event_id=x.event_id AND d.owner_key=m.viewer_key AND s.viewer_key=d.owner_key
          AND s.platform IN ('developer','developer-local','developer-mock') AND s.is_deleted=0
          AND NOT EXISTS (SELECT 1 FROM conversation_turns prior
              JOIN context_retrievals ctx ON ctx.turn_id=prior.turn_id
              WHERE prior.source_event_id=s.id AND (ctx.tier<>1 OR NOT EXISTS (
                  SELECT 1 FROM developer_memory_sources proof
                  WHERE proof.event_id=ctx.source_event_id AND proof.owner_key=s.viewer_key)))))"""


# t is the candidate turn. Prior versions could attach viewer context to a private
# turn. Reject that whole turn before selecting either side of the exchange.
PRIVATE_TURN = (
    """
    AND EXISTS (SELECT 1 FROM developer_memory_sources proof
                JOIN source_events origin ON origin.id=proof.event_id
                WHERE origin.id=t.source_event_id AND origin.platform='developer'
                  AND proof.owner_key=origin.viewer_key AND t.viewer='cloud:'||proof.owner_key
                  AND origin.is_deleted=0 AND origin.text=t.comment)
    AND NOT EXISTS (SELECT 1 FROM context_retrievals r WHERE r.turn_id=t.turn_id
        AND (r.tier<>1 OR NOT EXISTS (
            SELECT 1 FROM developer_memory_sources link JOIN source_events linked ON linked.id=link.event_id
            WHERE link.event_id=r.source_event_id AND t.viewer='cloud:'||link.owner_key
              AND linked.viewer_key=link.owner_key AND linked.platform='developer' AND linked.is_deleted=0)))
    AND NOT EXISTS (SELECT 1 FROM memory_retrievals r WHERE r.turn_id=t.turn_id AND NOT EXISTS (
        SELECT 1 FROM memory_items m WHERE m.memory_id=r.memory_id AND t.viewer='cloud:'||m.viewer_key
          AND m.scope='cloud' AND m.deleted_at IS NULL AND m.review_state='approved'
          """
    + OWNER_MEMORY
    + '))'
)


def memory_source_filter(viewer):
    if viewer.partition(':')[0] in DEVELOPER_PLATFORMS:
        return OWNER_MEMORY
    return ' AND EXISTS(SELECT 1 FROM memory_sources x WHERE x.memory_id=m.memory_id)'
