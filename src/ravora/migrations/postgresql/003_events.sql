-- 登録済みの再生・関係性を二重計上しないよう、移行の最後にトリガーを登録する。

CREATE FUNCTION memory_source_viewer_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT viewer_key FROM source_events WHERE id=new.event_id)
       != (SELECT viewer_key FROM memory_items WHERE memory_id=new.memory_id)
     OR (SELECT is_deleted FROM source_events WHERE id=new.event_id)=1 THEN
        RAISE EXCEPTION 'MEMORY_SOURCE_VIEWER_OR_DELETION_MISMATCH' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER memory_source_viewer BEFORE INSERT ON memory_sources
    FOR EACH ROW EXECUTE FUNCTION memory_source_viewer_fn();

CREATE FUNCTION source_event_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF old.is_deleted=0 AND new.is_deleted=1 THEN
        UPDATE source_events SET text='',viewer_id=NULL,raw_purged_at=new.deleted_at WHERE id=new.id;
        UPDATE conversation_turns SET comment='',reply='',played=0,status='source_removed',
            state='CANCELLED',reaction=NULL,closed_at=COALESCE(closed_at,new.deleted_at)
            WHERE source_event_id=new.id;
        UPDATE utterances SET text='',audio_path=NULL,audio_sha256=NULL,status='source_removed'
            WHERE turn_id IN (SELECT turn_id FROM conversation_turns WHERE source_event_id=new.id);
        UPDATE memory_items SET summary='',tags='[]',review_state='deleted',deleted_at=new.deleted_at,
            deletion_reason='source_removed'
            WHERE memory_id IN (SELECT memory_id FROM memory_sources WHERE event_id=new.id);
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER source_event_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION source_event_removed_fn();

CREATE FUNCTION memory_job_played_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS(SELECT 1 FROM conversation_turns t JOIN source_events s ON s.id=t.source_event_id
    WHERE t.turn_id=new.turn_id AND t.played=1 AND t.status='completed'
      AND s.id=new.source_event_id AND s.viewer_key=new.viewer_key
      AND t.viewer=new.scope||':'||s.viewer_key AND s.is_deleted=0) THEN
        RAISE EXCEPTION 'MEMORY_REQUIRES_MATCHING_PLAYED_SOURCE' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER memory_job_played BEFORE INSERT ON memory_jobs
    FOR EACH ROW EXECUTE FUNCTION memory_job_played_fn();

CREATE FUNCTION memory_job_source_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF old.is_deleted=0 AND new.is_deleted=1 THEN
        UPDATE memory_jobs SET status='cancelled',reason='SOURCE_REMOVED',completed_at=new.deleted_at,
            claim_token=NULL,lease_until=NULL
            WHERE source_event_id=new.id AND status IN ('pending','running');
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER memory_job_source_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION memory_job_source_removed_fn();

CREATE FUNCTION relationship_day_insert_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO viewer_relationships VALUES(new.scope,new.viewer_key,new.posted_comments,
        new.eligible_comments,new.played_exchanges,new.eligible_exchanges,CAST(new.eligible_comments>0 AS INTEGER),
        least(new.eligible_comments,3)+least(new.eligible_exchanges,2))
    ON CONFLICT(scope,viewer_key) DO UPDATE SET
        posted_comments=viewer_relationships.posted_comments+excluded.posted_comments,
        eligible_comments=viewer_relationships.eligible_comments+excluded.eligible_comments,
        played_exchanges=viewer_relationships.played_exchanges+excluded.played_exchanges,
        eligible_exchanges=viewer_relationships.eligible_exchanges+excluded.eligible_exchanges,
        active_days=viewer_relationships.active_days+excluded.active_days,
        familiarity_units=viewer_relationships.familiarity_units+excluded.familiarity_units;
    RETURN NEW;
END
$$;
CREATE TRIGGER relationship_day_insert AFTER INSERT ON relationship_days
    FOR EACH ROW EXECUTE FUNCTION relationship_day_insert_fn();

CREATE FUNCTION relationship_day_update_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE viewer_relationships SET
        posted_comments=posted_comments+new.posted_comments-old.posted_comments,
        eligible_comments=eligible_comments+new.eligible_comments-old.eligible_comments,
        played_exchanges=played_exchanges+new.played_exchanges-old.played_exchanges,
        eligible_exchanges=eligible_exchanges+new.eligible_exchanges-old.eligible_exchanges,
        active_days=active_days+(new.eligible_comments>0)::integer-(old.eligible_comments>0)::integer,
        familiarity_units=familiarity_units+least(new.eligible_comments,3)-least(old.eligible_comments,3)
            +least(new.eligible_exchanges,2)-least(old.eligible_exchanges,2)
    WHERE scope=new.scope AND viewer_key=new.viewer_key;
    RETURN NEW;
END
$$;
CREATE TRIGGER relationship_day_update AFTER UPDATE ON relationship_days
    FOR EACH ROW EXECUTE FUNCTION relationship_day_update_fn();

CREATE FUNCTION relationship_event_insert_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO relationship_days VALUES(new.scope,new.viewer_key,new.day,1,new.eligible,
        CAST(new.played_turn_id IS NOT NULL AS INTEGER),new.eligible*(new.played_turn_id IS NOT NULL)::integer)
    ON CONFLICT(scope,viewer_key,day) DO UPDATE SET
        posted_comments=relationship_days.posted_comments+1,eligible_comments=relationship_days.eligible_comments+excluded.eligible_comments,
        played_exchanges=relationship_days.played_exchanges+excluded.played_exchanges,
        eligible_exchanges=relationship_days.eligible_exchanges+excluded.eligible_exchanges;
    RETURN NEW;
END
$$;
CREATE TRIGGER relationship_event_insert AFTER INSERT ON relationship_events
    FOR EACH ROW EXECUTE FUNCTION relationship_event_insert_fn();

CREATE FUNCTION relationship_event_update_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.eligible!=old.eligible OR new.played_turn_id IS DISTINCT FROM old.played_turn_id THEN
        UPDATE relationship_days SET eligible_comments=eligible_comments+new.eligible-old.eligible,
            played_exchanges=played_exchanges+(new.played_turn_id IS NOT NULL)::integer-(old.played_turn_id IS NOT NULL)::integer,
            eligible_exchanges=eligible_exchanges+new.eligible*(new.played_turn_id IS NOT NULL)::integer-old.eligible*(old.played_turn_id IS NOT NULL)::integer
        WHERE scope=new.scope AND viewer_key=new.viewer_key AND day=new.day;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER relationship_event_update AFTER UPDATE OF eligible,played_turn_id ON relationship_events
    FOR EACH ROW EXECUTE FUNCTION relationship_event_update_fn();

CREATE FUNCTION relationship_event_delete_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE relationship_days SET posted_comments=posted_comments-1,eligible_comments=eligible_comments-old.eligible,
        played_exchanges=played_exchanges-(old.played_turn_id IS NOT NULL)::integer,
        eligible_exchanges=eligible_exchanges-old.eligible*(old.played_turn_id IS NOT NULL)::integer
    WHERE scope=old.scope AND viewer_key=old.viewer_key AND day=old.day;
    RETURN OLD;
END
$$;
CREATE TRIGGER relationship_event_delete AFTER DELETE ON relationship_events
    FOR EACH ROW EXECUTE FUNCTION relationship_event_delete_fn();

CREATE FUNCTION relationship_source_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.is_deleted=1 AND old.is_deleted=0 THEN
        UPDATE relationship_events SET eligible=0,reason='source_removed',fingerprint=NULL,
            context_turn_id=NULL,played_turn_id=NULL,played_at=NULL WHERE source_event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER relationship_source_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION relationship_source_removed_fn();

CREATE FUNCTION relationship_raw_purged_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.raw_purged_at IS NOT NULL THEN
        UPDATE relationship_events SET fingerprint=NULL,context_turn_id=NULL WHERE source_event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER relationship_raw_purged AFTER UPDATE OF raw_purged_at ON source_events
    FOR EACH ROW EXECUTE FUNCTION relationship_raw_purged_fn();

CREATE FUNCTION reaction_limit_immutable_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.reaction_limit!=old.reaction_limit THEN
        RAISE EXCEPTION 'INPUT_REACTION_POLICY_IMMUTABLE' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER reaction_limit_immutable BEFORE UPDATE OF reaction_limit ON developer_inputs
    FOR EACH ROW EXECUTE FUNCTION reaction_limit_immutable_fn();

CREATE FUNCTION reaction_result_source_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.is_deleted=1 THEN
        UPDATE developer_inputs SET reaction_result=NULL WHERE source_event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER reaction_result_source_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION reaction_result_source_removed_fn();

CREATE FUNCTION reaction_result_source_purged_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.raw_purged_at IS NOT NULL THEN
        UPDATE developer_inputs SET reaction_result=NULL WHERE source_event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER reaction_result_source_purged AFTER UPDATE OF raw_purged_at ON source_events
    FOR EACH ROW EXECUTE FUNCTION reaction_result_source_purged_fn();

CREATE FUNCTION episode_memory_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.deleted_at IS NOT NULL THEN
        UPDATE memory_episodes SET subject_quote='',state_quote='',time_quote='',event_state='unknown'
            WHERE memory_id=new.memory_id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER episode_memory_removed AFTER UPDATE OF deleted_at ON memory_items
    FOR EACH ROW EXECUTE FUNCTION episode_memory_removed_fn();

CREATE FUNCTION developer_source_added_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.platform IN ('developer','developer-local','developer-mock')
  AND starts_with(new.viewer_key,new.platform||':v2:') AND new.is_deleted=0 THEN
        INSERT INTO developer_memory_sources(event_id,owner_key) VALUES(new.id,new.viewer_key);
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER developer_source_added AFTER INSERT ON source_events
    FOR EACH ROW EXECUTE FUNCTION developer_source_added_fn();

CREATE FUNCTION developer_source_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.is_deleted=1 THEN
        DELETE FROM developer_memory_sources WHERE event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER developer_source_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION developer_source_removed_fn();

CREATE FUNCTION character_source_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.is_deleted=1 AND old.is_deleted=0 THEN
        INSERT INTO character_preference_history(memory_id,event_id,previous_strength,strength,reason,created_at)
            SELECT m.memory_id,new.id,m.strength,greatest(0,m.strength-e.contribution),'source_removed',floor(extract(epoch from statement_timestamp()))
            FROM character_memories m JOIN character_experiences e ON e.memory_id=m.memory_id WHERE e.event_id=new.id;
        UPDATE character_memories SET strength=greatest(0,strength-COALESCE(
            (SELECT contribution FROM character_experiences e WHERE e.event_id=new.id AND e.memory_id=character_memories.memory_id),0)),
            status=CASE WHEN kind IN ('goal','summary') OR (
                NOT EXISTS(SELECT 1 FROM character_experiences e WHERE e.memory_id=character_memories.memory_id AND e.event_id<>new.id)
                AND NOT EXISTS(SELECT 1 FROM character_preference_history h WHERE h.memory_id=character_memories.memory_id AND h.reason='operator_update')
            ) THEN 'deleted' ELSE status END
            WHERE memory_id IN (SELECT memory_id FROM character_experiences WHERE event_id=new.id);
        DELETE FROM character_experiences WHERE event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER character_source_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION character_source_removed_fn();

CREATE FUNCTION expire_dialogue_hooks_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.is_deleted=1 OR NEW.raw_purged_at IS NOT NULL THEN
        DELETE FROM dialogue_hooks WHERE source_id=NEW.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER expire_dialogue_hooks AFTER UPDATE OF is_deleted,raw_purged_at ON source_events
    FOR EACH ROW EXECUTE FUNCTION expire_dialogue_hooks_fn();

CREATE FUNCTION studio_input_received_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM studio_sessions WHERE session=NEW.session) THEN
        INSERT INTO studio_inputs(receipt,session,source,viewer,published,received,status,reason,intake_reason,test)
        VALUES(NEW.receipt,NEW.session,NEW.source,NEW.viewer,NEW.published,NEW.received,NEW.status,NEW.reason,NEW.reason,
               (NEW.source IN ('fixture','youtube-fixture','memory-fixture'))::integer);
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER studio_input_received AFTER INSERT ON comment_inbox
    FOR EACH ROW EXECUTE FUNCTION studio_input_received_fn();

CREATE FUNCTION studio_input_changed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE studio_inputs SET status=NEW.status,reason=NEW.reason,turn_id=NEW.turn_id,
        selected=greatest(selected,(NEW.status='claimed')::integer)
    WHERE receipt=NEW.receipt;
    RETURN NEW;
END
$$;
CREATE TRIGGER studio_input_changed AFTER UPDATE OF status,turn_id ON comment_inbox
    FOR EACH ROW EXECUTE FUNCTION studio_input_changed_fn();

CREATE FUNCTION studio_playout_ack_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.played=0 AND NEW.played=1 THEN
        UPDATE studio_inputs SET played_at=COALESCE(played_at,NEW.closed_at) WHERE turn_id=NEW.turn_id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER studio_playout_ack AFTER UPDATE OF played ON conversation_turns
    FOR EACH ROW EXECUTE FUNCTION studio_playout_ack_fn();

CREATE FUNCTION chat_selection_recorded_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.claimed_at IS NOT NULL THEN
        UPDATE studio_inputs SET selection_lane=NEW.lane,reply_kind=NEW.reply_kind WHERE receipt=NEW.receipt;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER chat_selection_recorded AFTER UPDATE OF claimed_at ON chat_candidates
    FOR EACH ROW EXECUTE FUNCTION chat_selection_recorded_fn();

CREATE FUNCTION chat_group_deleted_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.played=0 AND NEW.played=1 AND EXISTS (
    SELECT 1 FROM chat_candidates c JOIN comment_inbox i USING(receipt)
    WHERE c.group_of=NEW.source_event_id AND i.status='removed') THEN
        RETURN NULL;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER chat_group_deleted BEFORE UPDATE OF played ON conversation_turns
    FOR EACH ROW EXECUTE FUNCTION chat_group_deleted_fn();

CREATE FUNCTION chat_selection_played_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.played=0 AND NEW.played=1 THEN
        UPDATE chat_candidates SET played_at=NEW.closed_at
            WHERE receipt=NEW.source_event_id;
        UPDATE comment_inbox SET status='covered',reason='group_answer'
            WHERE status='queued' AND receipt IN
                (SELECT receipt FROM chat_candidates WHERE group_of=NEW.source_event_id);
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER chat_selection_played AFTER UPDATE OF played ON conversation_turns
    FOR EACH ROW EXECUTE FUNCTION chat_selection_played_fn();

CREATE FUNCTION chat_group_released_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IN ('removed','cancelled','expired','failed','held') AND OLD.status!=NEW.status THEN
        UPDATE comment_inbox SET status='dropped',reason='viewer_updated'
            WHERE receipt IN (SELECT receipt FROM chat_candidates WHERE group_of=NEW.receipt)
              AND status='queued' AND EXISTS (SELECT 1 FROM comment_inbox newer
                  JOIN chat_candidates c ON c.receipt=newer.receipt
                  WHERE newer.session=NEW.session AND newer.viewer=comment_inbox.viewer AND newer.status='queued'
                    AND c.group_of IS NULL AND newer.receipt!=comment_inbox.receipt);
        UPDATE chat_candidates SET group_of=NULL WHERE group_of=NEW.receipt;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER chat_group_released AFTER UPDATE OF status ON comment_inbox
    FOR EACH ROW EXECUTE FUNCTION chat_group_released_fn();

CREATE FUNCTION viewer_name_source_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.is_deleted=1 THEN
        UPDATE relationship_events SET display_name=NULL,preferred_name=NULL,name_missing=0 WHERE source_event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER viewer_name_source_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION viewer_name_source_removed_fn();

CREATE FUNCTION viewer_name_raw_expired_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF new.raw_purged_at IS NOT NULL THEN
        UPDATE relationship_events SET display_name=NULL,name_missing=0 WHERE source_event_id=new.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER viewer_name_raw_expired AFTER UPDATE OF raw_purged_at ON source_events
    FOR EACH ROW EXECUTE FUNCTION viewer_name_raw_expired_fn();

CREATE FUNCTION session_source_changed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.text IS DISTINCT FROM NEW.text OR OLD.is_deleted IS DISTINCT FROM NEW.is_deleted OR OLD.raw_purged_at IS DISTINCT FROM NEW.raw_purged_at
  OR OLD.expires_at IS DISTINCT FROM NEW.expires_at OR OLD.viewer_key IS DISTINCT FROM NEW.viewer_key OR OLD.stream_id IS DISTINCT FROM NEW.stream_id THEN
        UPDATE session_evidence_revision SET version=version+1 WHERE id=1;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER session_source_changed AFTER UPDATE OF text,is_deleted,raw_purged_at,expires_at,viewer_key,stream_id ON source_events
    FOR EACH ROW EXECUTE FUNCTION session_source_changed_fn();

CREATE FUNCTION session_source_gone_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE session_evidence_revision SET version=version+1 WHERE id=1;
    RETURN OLD;
END
$$;
CREATE TRIGGER session_source_gone AFTER DELETE ON source_events
    FOR EACH ROW EXECUTE FUNCTION session_source_gone_fn();

CREATE FUNCTION session_approved_note_changed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.review_state='approved' AND (OLD.review_state IS DISTINCT FROM NEW.review_state OR OLD.deleted_at IS DISTINCT FROM NEW.deleted_at
 OR OLD.summary IS DISTINCT FROM NEW.summary OR OLD.expires_at IS DISTINCT FROM NEW.expires_at OR OLD.viewer_key IS DISTINCT FROM NEW.viewer_key
 OR OLD.scope IS DISTINCT FROM NEW.scope OR OLD.sensitivity IS DISTINCT FROM NEW.sensitivity) THEN
        UPDATE session_evidence_revision SET version=version+1 WHERE id=1;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER session_approved_note_changed AFTER UPDATE ON memory_items
    FOR EACH ROW EXECUTE FUNCTION session_approved_note_changed_fn();

CREATE FUNCTION session_note_gone_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.review_state='approved' THEN
        UPDATE session_evidence_revision SET version=version+1 WHERE id=1;
    END IF;
    RETURN OLD;
END
$$;
CREATE TRIGGER session_note_gone AFTER DELETE ON memory_items
    FOR EACH ROW EXECUTE FUNCTION session_note_gone_fn();

CREATE FUNCTION session_spoken_edit_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.played=1 AND (OLD.played IS DISTINCT FROM NEW.played OR OLD.comment IS DISTINCT FROM NEW.comment OR OLD.reply IS DISTINCT FROM NEW.reply OR OLD.status IS DISTINCT FROM NEW.status) THEN
        UPDATE session_evidence_revision SET version=version+1 WHERE id=1;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER session_spoken_edit AFTER UPDATE OF played,comment,reply,status ON conversation_turns
    FOR EACH ROW EXECUTE FUNCTION session_spoken_edit_fn();

CREATE FUNCTION session_spoken_gone_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.played=1 THEN
        UPDATE session_evidence_revision SET version=version+1 WHERE id=1;
    END IF;
    RETURN OLD;
END
$$;
CREATE TRIGGER session_spoken_gone AFTER DELETE ON conversation_turns
    FOR EACH ROW EXECUTE FUNCTION session_spoken_gone_fn();

CREATE FUNCTION ray_taste_source_removed_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.is_deleted=1 THEN
        DELETE FROM ray_spoken_tastes WHERE source_id=NEW.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER ray_taste_source_removed AFTER UPDATE OF is_deleted ON source_events
    FOR EACH ROW EXECUTE FUNCTION ray_taste_source_removed_fn();

CREATE FUNCTION bind_host_input_to_take_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.source='live-host' AND NEW.status='queued' THEN
        INSERT INTO studio_take_inputs(receipt, session, number)
        SELECT NEW.receipt, session, number FROM studio_takes
        WHERE session=NEW.session ORDER BY number DESC LIMIT 1;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER bind_host_input_to_take AFTER INSERT ON comment_inbox
    FOR EACH ROW EXECUTE FUNCTION bind_host_input_to_take_fn();

CREATE FUNCTION ray_speech_forget_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.played<>1 OR NEW.status<>'completed' OR NEW.reply IS DISTINCT FROM OLD.reply THEN
        DELETE FROM ray_speech_history WHERE turn_id=OLD.turn_id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER ray_speech_forget AFTER UPDATE OF reply,played,status ON conversation_turns
    FOR EACH ROW EXECUTE FUNCTION ray_speech_forget_fn();
