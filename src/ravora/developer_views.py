"""開発者との非公開会話に限る読み取り用投影。原本への権限は付与しない。

配信者側が用意した素材と処理実績だけを使う。視聴者由来の本文・発言への応答・
人物像、任意のログ、認証情報を取り出す列を用意しない。会話中はDDLを実行しない。
"""

# The caller fixes the schema for installation. No text supplied in a conversation is SQL.
VIEWS = {
    'ray_console_broadcasts': """
        SELECT r.scheduled_start AS slot, r.arm, r.result,
               (SELECT count(*) FROM twitch_slot_restarts x WHERE x.scheduled_start=r.scheduled_start) AS restarts,
               (SELECT count(*) FROM twitch_slot_fresh_runs x WHERE x.scheduled_start=r.scheduled_start) AS recoveries,
               min(s.started) AS started, max(s.stopped) AS stopped,
               sum(s.frames)::bigint AS frames, sum(s.timing_write_losses)::bigint AS write_losses
        FROM twitch_schedule_runs r
        LEFT JOIN twitch_scheduled_sessions a USING(scheduled_start)
        LEFT JOIN studio_sessions s ON s.session=a.session AND s.platform='twitch' AND s.mode='cloud'
        GROUP BY r.scheduled_start, r.arm, r.result
    """,
    # Verified program units only. An article title identifies an editorial segment.
    # A reply, topic suggestion or recap assembled from chat does not qualify.
    'ray_console_articles': """
        SELECT i.first_written AS spoken,
               t.metrics::jsonb #>> '{conversation_series,article,title}' AS title,
               coalesce((
                 SELECT left(string_agg(p.text,'' ORDER BY p.chunk_index),1200)
                   FROM utterances p WHERE p.turn_id=u.turn_id AND p.status='playback_acknowledged'
                     AND p.playback_ack_at>0 AND p.duration_seconds>0
                     AND e.raw_purged_at IS NULL AND e.expires_at>extract(epoch FROM statement_timestamp())
               ),'') AS passage
        FROM studio_program_units u
        JOIN twitch_scheduled_sessions a ON a.session=u.session
        JOIN studio_inputs i ON i.session=u.session AND i.turn_id=u.turn_id
        JOIN conversation_turns t ON t.turn_id=u.turn_id AND t.usage_session=u.session
        JOIN source_events e ON e.id=t.source_event_id AND e.id=i.receipt
        WHERE i.source='ray-initiative' AND e.platform='ray-initiative' AND e.is_deleted=0
          AND i.reply_kind IS NULL AND i.test=0 AND i.status='played'
          AND t.status='completed' AND t.played=1 AND i.played_at IS NOT NULL
          AND i.last_written>=i.first_written AND i.end_sample>i.first_sample AND u.clip_samples>0
          AND u.phase IN ('discussion','article','news','brief')
          AND t.metrics::jsonb #>> '{conversation_series,article,title}' <> ''
          AND NOT EXISTS (SELECT 1 FROM context_retrievals x WHERE x.turn_id=t.turn_id)
          AND NOT EXISTS (SELECT 1 FROM memory_retrievals m WHERE m.turn_id=t.turn_id)
    """,
    'ray_console_scripts': """
        SELECT slot, deep>0 AS feature,
               article::jsonb #>> '{edition,title}' AS title,
               article::jsonb #>> '{edition,publisher}' AS publisher,
               article::jsonb -> 'sentences' AS sentences
        FROM news_stories
        WHERE status='ready' AND article IS NOT NULL AND slot=bank
          AND jsonb_typeof(article::jsonb -> 'sentences')='array'
    """,
    'ray_console_backgrounds': """
        SELECT day, body FROM background_scripts WHERE body IS NOT NULL
    """,
    'ray_console_topics': """
        SELECT calculated AS slot, title, kind, genre, family
        FROM desk_topics
    """,
    'ray_console_lineup': """
        SELECT p.slot,d.title,d.kind,d.genre FROM desk_plays p JOIN desk_topics d ON p.title=d.title
    """,
    'ray_console_trends': """
        SELECT p.started AS observed, p.source, s.name, s.rank,
               d.fact::jsonb->>'title' AS title, d.fact::jsonb->>'detail' AS detail
        FROM world_signals s JOIN world_polls p ON p.id=s.poll
        LEFT JOIN world_details d ON d.term=s.term AND d.language='ja' AND d.fact IS NOT NULL
        WHERE s.safety_hold=0
    """,
    'ray_console_voice': """
        SELECT register,attention,recent FROM ray_speech_profile WHERE locale LIKE 'ja%'
    """,
    'ray_console_plans': """
        SELECT slot,choice::jsonb->>'register' AS register,
               choice::jsonb->>'attention' AS attention,
               choice::jsonb->>'angle' AS angle, count(*) AS plans, count(prepared) AS prepared
        FROM ray_news_plans GROUP BY 1,2,3,4
    """,
    'ray_console_results': """
        SELECT slot,'news' AS area,status AS outcome,count(*) AS n FROM news_stories WHERE slot=bank GROUP BY 1,3
        UNION ALL SELECT slot,'review',status,count(*) FROM news_feature_decisions WHERE slot=bank GROUP BY 1,3
        UNION ALL SELECT slot,'perspective',reason,count(*) FROM ray_news_failures GROUP BY 1,3
        UNION ALL SELECT a.scheduled_start,'reading',f.outcome,count(*)
            FROM reading_failures f JOIN twitch_scheduled_sessions a ON a.session=f.session GROUP BY 1,3
        UNION ALL SELECT a.scheduled_start,'playback',u.phase,count(*)
            FROM studio_program_units u JOIN twitch_scheduled_sessions a ON a.session=u.session
            JOIN studio_inputs i ON i.session=u.session AND i.turn_id=u.turn_id
            JOIN conversation_turns t ON t.turn_id=u.turn_id AND t.usage_session=u.session
            WHERE i.source='ray-initiative' AND i.test=0 AND i.status='played' AND i.reply_kind IS NULL
              AND u.phase IN ('discussion','article','news','brief','desk_tier','desk_closing','talk')
              AND t.status='completed' AND t.played=1 AND i.last_written>=i.first_written AND u.clip_samples>0
            GROUP BY 1,3
    """,
    'ray_console_usage': """
        SELECT floor((created_at+32400)/86400)*86400-32400 AS day,provider,
               count(*) AS calls,count(cost_estimate) AS priced,sum(cost_estimate) AS usd,
               sum(total_tokens) AS tokens,count(latency_ms) AS timed,
               percentile_disc(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50,
               percentile_disc(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95
        FROM api_usage WHERE attempted=1 AND mode='cloud' GROUP BY 1,2
    """,
    'ray_console_requests': """
        SELECT floor((prepared+32400)/86400)*86400-32400 AS day,provider,state,count(*) AS n,
               sum(coalesce(luna_charged,luna_held)) FILTER (WHERE attempted=1) AS booked
        FROM provider_calls GROUP BY 1,2,3
    """,
    'ray_console_synthesis': """
        SELECT month,status,sum(characters) AS characters FROM speech_usage GROUP BY 1,2
    """,
    'ray_console_spend': """
        WITH calls AS (
            SELECT luna_sent,luna_charged,luna_held,
                   CASE WHEN operation='stream_generate' AND summary::jsonb->>'luna_account'='owner_voice_v1'
                         AND summary::jsonb->>'purpose' IN ('voice_reply','voice_draft')
                        THEN 'owner' ELSE 'broadcast' END AS account
            FROM provider_calls WHERE provider='openai' AND attempted=1
        )
        SELECT account,coalesce(sum(coalesce(luna_charged,luna_held))
                         FILTER (WHERE luna_sent>extract(epoch FROM statement_timestamp())-3600),0) AS hour_amount,
               coalesce(sum(coalesce(luna_charged,luna_held))
                         FILTER (WHERE luna_sent>extract(epoch FROM statement_timestamp())-86400),0) AS day_amount,
               coalesce(sum(coalesce(luna_charged,luna_held)),0) AS total
        FROM (VALUES ('broadcast'),('owner')) AS accounts(account)
        LEFT JOIN calls USING(account) GROUP BY account
    """,
}


def create_views(db):
    """既に選択・検査したスキーマ内でのみ実行。既存オブジェクトの置換はしない。"""
    from psycopg import sql

    (schema,) = db.execute('SELECT current_schema()').fetchone()
    if not schema:
        raise ValueError('WRONG_CONSOLE_SCHEMA')
    if not db.execute("SELECT current_setting('transaction_read_only')='off'").fetchone()[0]:
        raise ValueError('CONSOLE_INSTALL_READ_ONLY')
    for name, query in VIEWS.items():
        view = sql.Identifier(schema, name)
        db.execute(sql.SQL('CREATE VIEW {} WITH (security_barrier=true) AS ').format(view) + sql.SQL(query))
        db.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC').format(view))
