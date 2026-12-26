-- JSONをテキストに変換してから数値にすると誤った予約まで有効になる。
-- 型不一致、範囲外、マイナスの扱いを暗黙に緩めない。金額の正負は利用側でも照合する。
CREATE FUNCTION ray_integer(v jsonb) RETURNS bigint
    LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
BEGIN
    IF v='null'::jsonb THEN RETURN NULL; END IF;
    IF jsonb_typeof(v)<>'number' OR v::text !~ '^-?[0-9]+$' THEN
        RAISE EXCEPTION 'INVALID_INTEGER' USING ERRCODE='22023';
    END IF;
    RETURN v::bigint;
END
$$;

CREATE FUNCTION ray_seconds(v jsonb) RETURNS double precision
    LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
BEGIN
    IF v='null'::jsonb THEN RETURN NULL; END IF;
    IF jsonb_typeof(v)<>'number' THEN
        RAISE EXCEPTION 'INVALID_TIME' USING ERRCODE='22023';
    END IF;
    RETURN v::double precision;
END
$$;

-- 既存の行をすべて入れた後に索引、参照制約、検索用のビューを定義する。

CREATE INDEX comment_queue ON comment_inbox(session,status,received);

CREATE INDEX source_viewer_time ON source_events(viewer_key,received_at DESC);

CREATE INDEX source_expiry ON source_events(expires_at) WHERE raw_purged_at IS NULL;

CREATE UNIQUE INDEX conversation_turn_identity ON conversation_turns(turn_id);

CREATE INDEX conversation_source ON conversation_turns(source_event_id);

CREATE INDEX conversation_viewer_time ON conversation_turns(viewer,started DESC);

CREATE INDEX utterance_turn ON utterances(turn_id,chunk_index);

CREATE INDEX memory_viewer_expiry ON memory_items(viewer_key,scope,expires_at);

CREATE INDEX memory_source_event ON memory_sources(event_id,memory_id);

CREATE INDEX action_turn_time ON action_events(turn_id,requested_at);

CREATE INDEX api_usage_time ON api_usage(provider,created_at);

CREATE INDEX memory_job_queue ON memory_jobs(scope,status,enqueued_at);

CREATE INDEX memory_job_viewer ON memory_jobs(viewer_key,scope,status);

CREATE UNIQUE INDEX memory_extraction_once ON memory_items(extraction_turn_id,topic_key)
    WHERE extraction_turn_id IS NOT NULL;

CREATE INDEX memory_current_topic ON memory_items(viewer_key,scope,topic_key,created_at);

CREATE INDEX memory_job_policy ON memory_jobs(scope,policy,status,enqueued_at);

CREATE INDEX developer_inputs_session ON developer_inputs(session,created_at);

CREATE INDEX developer_stt_month ON developer_inputs(month,request_attempted);

CREATE UNIQUE INDEX context_share_active ON context_shares(memory_id) WHERE revoked_at IS NULL;

CREATE INDEX context_share_owner ON context_shares(scope,owner_key,approved_at DESC);

CREATE INDEX context_retrieval_call ON context_retrievals(call_id);

CREATE INDEX early_reaction_input ON early_reaction_calls(input_id,sequence);

CREATE INDEX relationship_active_days ON relationship_days(scope,viewer_key,day DESC) WHERE eligible_comments>0;

CREATE INDEX relationship_repeat ON relationship_events(scope,viewer_key,fingerprint,observed_at DESC);

CREATE INDEX relationship_played ON relationship_events(scope,viewer_key,played_at DESC) WHERE played_turn_id IS NOT NULL;

CREATE INDEX episode_history ON memory_episodes(episode_id);

CREATE INDEX episode_previous ON memory_episodes(previous_memory_id,link_state);

CREATE INDEX memory_owner_recent ON memory_items(viewer_key,scope,created_at DESC);

CREATE INDEX memory_owner_rank ON memory_items(viewer_key,scope,confidence DESC,created_at DESC)
    WHERE deleted_at IS NULL;

CREATE INDEX developer_memory_sources_owner ON developer_memory_sources(owner_key);

CREATE INDEX character_recall ON character_memories(scope,owner_hash,status,importance,updated_at);

CREATE INDEX character_event ON character_experiences(event_id);

CREATE INDEX dialogue_hooks_source ON dialogue_hooks(source_id);

CREATE UNIQUE INDEX dialogue_hooks_claim ON dialogue_hooks(claimed_turn) WHERE claimed_turn IS NOT NULL;

CREATE INDEX youtube_chat_connections_window ON youtube_chat_connections(target, reserved_at);

CREATE INDEX studio_usage_session ON conversation_turns(usage_session);

CREATE INDEX studio_usage_turn ON api_usage(turn_id);

CREATE INDEX studio_broadcast ON studio_sessions(platform,stream_id);

CREATE INDEX studio_inputs_session ON studio_inputs(session,received);

CREATE INDEX chat_group ON chat_candidates(group_of) WHERE group_of IS NOT NULL;

CREATE INDEX chat_question_used ON chat_candidates(parent_question) WHERE parent_question IS NOT NULL;

CREATE INDEX chat_inbox_viewer ON comment_inbox(session, viewer, status);

CREATE INDEX studio_reply_viewer ON studio_inputs(session, viewer, played_at) WHERE played_at IS NOT NULL;

CREATE INDEX relationship_prior ON relationship_events(scope,viewer_key,observed_at) WHERE eligible=1;

CREATE INDEX relationship_display ON relationship_events(scope,lower(display_name)) WHERE display_name IS NOT NULL;

CREATE INDEX relationship_preferred ON relationship_events(scope,lower(preferred_name)) WHERE preferred_name IS NOT NULL;

CREATE INDEX twitch_fresh_slot ON twitch_slot_fresh_runs(scheduled_start, attempt);

CREATE UNIQUE INDEX twitch_fresh_open ON twitch_slot_fresh_runs(scheduled_start) WHERE finished_at IS NULL;

CREATE INDEX ray_taste_recent ON ray_spoken_tastes(scope,spoken_at DESC);

CREATE INDEX ray_taste_subject ON ray_spoken_tastes(scope,subject,spoken_at DESC);

CREATE INDEX ray_taste_alternative ON ray_spoken_tastes(scope,alternative,spoken_at DESC);

CREATE INDEX ray_taste_source ON ray_spoken_tastes(source_id);

CREATE INDEX ray_taste_expiry ON ray_spoken_tastes(expires_at);

CREATE INDEX comment_twitch_viewer_received
    ON comment_inbox(stream_id, viewer, received) WHERE source='twitch';

CREATE INDEX twitch_moderation_viewer_time
    ON twitch_moderation_incidents(channel, viewer, opened DESC);

CREATE INDEX twitch_moderation_claimed
    ON twitch_moderation_incidents(claimed_at) WHERE claimed_at IS NOT NULL;

CREATE INDEX twitch_moderation_ready
    ON twitch_moderation_incidents(session, opened) WHERE state='ready';

CREATE INDEX twitch_moderation_budget_month
    ON twitch_moderation_incidents(budget_month) WHERE budget_month IS NOT NULL;

CREATE INDEX studio_take_members ON studio_take_inputs(session, number);

CREATE INDEX studio_program_session ON studio_program_units(session, opened);

CREATE INDEX reading_failures_unit ON reading_failures(scope, unit_key);

CREATE INDEX reading_failures_session ON reading_failures(session, recorded_at);

CREATE UNIQUE INDEX reading_failure_turn ON reading_failures(turn_id) WHERE turn_id IS NOT NULL;

CREATE INDEX ray_speech_topic ON ray_speech_history(channel,topic,id);

CREATE INDEX ray_speech_recent ON ray_speech_history(id) WHERE channel<>'developer';

CREATE INDEX ray_news_topic ON ray_news_plans(slot,topic,prepared);

-- 送信直前に全予約のJSONを何度も展開しない。別台帳や非同期の集計値を参照しない。
ALTER TABLE provider_calls
    ADD COLUMN luna_sent DOUBLE PRECISION GENERATED ALWAYS AS
        (CASE WHEN provider='openai' AND attempted=1
              THEN coalesce(ray_seconds(summary::jsonb->'luna_sent_at'),prepared) END) STORED,
    ADD COLUMN luna_held BIGINT GENERATED ALWAYS AS
        (CASE WHEN provider='openai' AND attempted=1
              THEN ray_integer(summary::jsonb->'openai_reserved_microusd') END) STORED,
    ADD COLUMN luna_charged BIGINT GENERATED ALWAYS AS
        (CASE WHEN provider='openai' AND attempted=1 AND state='accepted'
              THEN ray_integer(summary::jsonb->'luna_settled_microusd') END) STORED,
    ADD COLUMN aux_month TEXT GENERATED ALWAYS AS (summary::jsonb->>'aux_budget_month') STORED,
    ADD COLUMN aux_held BIGINT GENERATED ALWAYS AS
        (ray_integer(summary::jsonb->'aux_reserved_usd_micros')) STORED;
CREATE INDEX luna_bookings ON provider_calls(luna_sent) INCLUDE (luna_held,luna_charged)
    WHERE provider='openai' AND attempted=1;
CREATE INDEX aux_bookings ON provider_calls(id) INCLUDE (provider,operation,aux_month,aux_held)
    WHERE attempted=1 AND (provider='jev' OR (provider='gemini' AND operation='extract_memory'));

CREATE INDEX luna_turn_sent ON provider_calls(turn_id,(summary::jsonb->>'purpose'))
    WHERE provider='openai' AND attempted=1;
CREATE INDEX luna_news_sent ON provider_calls((summary::jsonb->>'luna_slot'),(summary::jsonb->>'luna_request_sha256'))
    WHERE provider='openai' AND attempted=1 AND summary::jsonb->>'luna_slot' IS NOT NULL;
CREATE INDEX ja_news_bookings ON provider_calls((summary::jsonb->>'ja_news_prep_slot'),(summary::jsonb->>'purpose'))
    WHERE attempted=1 AND summary::jsonb->>'ja_news_prep_slot' IS NOT NULL;

ALTER TABLE conversation_turns ADD FOREIGN KEY (source_event_id) REFERENCES source_events (id);

ALTER TABLE utterances ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE memory_items ADD FOREIGN KEY (extraction_turn_id) REFERENCES memory_jobs (turn_id);

ALTER TABLE memory_sources ADD FOREIGN KEY (event_id) REFERENCES source_events (id);

ALTER TABLE memory_sources ADD FOREIGN KEY (memory_id) REFERENCES memory_items (memory_id);

ALTER TABLE action_events ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE api_usage ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE api_usage ADD FOREIGN KEY (id) REFERENCES provider_calls (id);

ALTER TABLE memory_jobs ADD FOREIGN KEY (api_call_id) REFERENCES provider_calls (id);

ALTER TABLE memory_jobs ADD FOREIGN KEY (source_event_id) REFERENCES source_events (id);

ALTER TABLE memory_jobs ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE memory_retrievals ADD FOREIGN KEY (call_id) REFERENCES provider_calls (id);

ALTER TABLE memory_retrievals ADD FOREIGN KEY (memory_id) REFERENCES memory_items (memory_id);

ALTER TABLE memory_retrievals ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE developer_inputs ADD FOREIGN KEY (source_event_id) REFERENCES source_events (id);

ALTER TABLE context_shares ADD FOREIGN KEY (memory_id) REFERENCES memory_items (memory_id);

ALTER TABLE context_retrievals ADD FOREIGN KEY (call_id) REFERENCES provider_calls (id);

ALTER TABLE context_retrievals ADD FOREIGN KEY (share_id) REFERENCES context_shares (id);

ALTER TABLE context_retrievals ADD FOREIGN KEY (memory_id) REFERENCES memory_items (memory_id);

ALTER TABLE context_retrievals ADD FOREIGN KEY (source_event_id) REFERENCES source_events (id);

ALTER TABLE context_retrievals ADD FOREIGN KEY (source_turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE context_retrievals ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE early_reaction_calls ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE early_reaction_calls ADD FOREIGN KEY (input_id) REFERENCES developer_inputs (id);

ALTER TABLE input_reaction_claims ADD FOREIGN KEY (input_id) REFERENCES developer_inputs (id);

ALTER TABLE relationship_events ADD FOREIGN KEY (played_turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE relationship_events ADD FOREIGN KEY (context_turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE relationship_events ADD FOREIGN KEY (source_event_id) REFERENCES source_events (id) ON DELETE CASCADE;

ALTER TABLE reaction_stage_claims ADD FOREIGN KEY (input_id) REFERENCES developer_inputs (id);

ALTER TABLE memory_episodes ADD FOREIGN KEY (previous_memory_id) REFERENCES memory_items (memory_id);

ALTER TABLE memory_episodes ADD FOREIGN KEY (memory_id) REFERENCES memory_items (memory_id);

ALTER TABLE semantic_retrievals ADD FOREIGN KEY (call_id) REFERENCES provider_calls (id);

ALTER TABLE semantic_retrievals ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE developer_memory_sources ADD FOREIGN KEY (event_id) REFERENCES source_events (id) ON DELETE CASCADE;

ALTER TABLE character_experiences ADD FOREIGN KEY (memory_id) REFERENCES character_memories (memory_id);

ALTER TABLE character_experiences ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id);

ALTER TABLE character_experiences ADD FOREIGN KEY (event_id) REFERENCES source_events (id);

ALTER TABLE character_preference_history ADD FOREIGN KEY (event_id) REFERENCES source_events (id);

ALTER TABLE character_preference_history ADD FOREIGN KEY (memory_id) REFERENCES character_memories (memory_id);

ALTER TABLE dialogue_hooks ADD FOREIGN KEY (source_id) REFERENCES source_events (id) ON DELETE CASCADE;

ALTER TABLE studio_inputs ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE studio_audience ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE studio_chat_intervals ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE studio_provider_events ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE twitch_schedule_runs ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE twitch_welcome_pins ADD FOREIGN KEY (scheduled_start) REFERENCES twitch_schedule_runs (scheduled_start);

ALTER TABLE chat_candidates ADD FOREIGN KEY (receipt) REFERENCES comment_inbox (receipt) ON DELETE CASCADE;

ALTER TABLE studio_speech_policies ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE twitch_slot_restarts ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE twitch_slot_restarts ADD FOREIGN KEY (scheduled_start) REFERENCES twitch_schedule_runs (scheduled_start);

ALTER TABLE twitch_slot_fresh_runs ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE twitch_slot_fresh_runs ADD FOREIGN KEY (scheduled_start) REFERENCES twitch_schedule_runs (scheduled_start);

ALTER TABLE twitch_fresh_triggers ADD FOREIGN KEY (scheduled_start) REFERENCES twitch_schedule_runs (scheduled_start);

ALTER TABLE twitch_boot_attempts ADD FOREIGN KEY (attempt) REFERENCES twitch_slot_fresh_runs (attempt);

ALTER TABLE twitch_stream_rollovers ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE ray_spoken_tastes ADD FOREIGN KEY (source_id) REFERENCES source_events (id) ON DELETE CASCADE;

ALTER TABLE ray_spoken_tastes ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id) ON DELETE CASCADE;

ALTER TABLE twitch_moderation_blocks ADD FOREIGN KEY (incident) REFERENCES twitch_moderation_incidents (id);

ALTER TABLE studio_take_inputs ADD FOREIGN KEY (session, number) REFERENCES studio_takes (session, number);

ALTER TABLE studio_take_inputs ADD FOREIGN KEY (receipt) REFERENCES comment_inbox (receipt) ON DELETE CASCADE;

ALTER TABLE twitch_topic_endings ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (id);

ALTER TABLE twitch_topic_endings ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE twitch_topic_endings ADD FOREIGN KEY (scheduled_start) REFERENCES twitch_schedule_runs (scheduled_start);

ALTER TABLE studio_program_units ADD FOREIGN KEY (session) REFERENCES studio_sessions (session);

ALTER TABLE ray_speech_history ADD FOREIGN KEY (turn_id) REFERENCES conversation_turns (turn_id) ON DELETE CASCADE;

ALTER TABLE ray_news_failures ADD FOREIGN KEY (slot, draft) REFERENCES ray_news_plans (slot, draft) ON DELETE CASCADE;

CREATE VIEW conversation_context AS
    SELECT t.rowid AS source_rowid,t.turn_id,t.source_event_id,s.viewer_key,s.platform,
           split_part(t.viewer,':',1) AS scope,
           CASE WHEN s.platform IN ('developer','developer-local','developer-mock') THEN 1 ELSE 2 END AS tier,
           t.comment AS question,t.reply AS answer,t.closed_at,s.received_at
    FROM conversation_turns t JOIN source_events s ON s.id=t.source_event_id
    WHERE t.status='completed' AND t.played=1 AND t.reply!='' AND s.is_deleted=0
      AND s.raw_purged_at IS NULL AND s.expires_at>floor(extract(epoch from statement_timestamp()))
      AND t.viewer IN ('offline:'||s.viewer_key,'cloud:'||s.viewer_key)
    UNION ALL
    SELECT t.rowid,t.turn_id,t.source_event_id,s.viewer_key,s.platform,
           split_part(t.viewer,':',1),3,'',t.reply,t.closed_at,s.received_at
    FROM conversation_turns t JOIN source_events s ON s.id=t.source_event_id
    WHERE t.status='completed' AND t.played=1 AND t.reply!='' AND s.is_deleted=0
      AND s.raw_purged_at IS NULL AND s.expires_at>floor(extract(epoch from statement_timestamp()))
      AND t.viewer IN ('offline:'||s.viewer_key,'cloud:'||s.viewer_key);

CREATE VIEW twitch_scheduled_sessions AS
    SELECT scheduled_start,session FROM twitch_schedule_runs WHERE session IS NOT NULL
    UNION ALL SELECT scheduled_start,session FROM twitch_slot_restarts WHERE session IS NOT NULL
    UNION ALL SELECT scheduled_start,session FROM twitch_slot_fresh_runs WHERE session IS NOT NULL;

-- FTSの補助表はコピーしない。削除と変更を元の列のトランザクションで反映する。
CREATE INDEX memory_fts ON memory_items USING gin(to_tsvector('simple',summary||' '||tags));
CREATE INDEX conversation_fts ON conversation_turns USING gin(to_tsvector('simple',comment||' '||reply));
