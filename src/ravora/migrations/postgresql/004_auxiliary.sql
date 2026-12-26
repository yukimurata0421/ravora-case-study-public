-- このビューの単価式はscheduled_budget.AUX_COSTと共通。移行時にスキーマの検証値に含める。
CREATE VIEW ray_aux_source AS
SELECT p.id,coalesce(p.aux_month,to_char(to_timestamp(a.created_at) AT TIME ZONE 'Asia/Tokyo','YYYY-MM')) AS month,
       /*AUX_COST*/ AS amount
FROM provider_calls p JOIN api_usage a USING(id)
WHERE a.mode='cloud' AND p.attempted=1 AND
      (p.provider='jev' OR (p.provider='gemini' AND p.operation='extract_memory'));

-- 非同期更新を避け、予約・確定・取消と同じトランザクションで該当明細だけを更新する。
CREATE TABLE ray_aux_items (
    id TEXT PRIMARY KEY,
    month TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount>=0)
);
CREATE INDEX ray_aux_by_month ON ray_aux_items(month) INCLUDE (amount);
INSERT INTO ray_aux_items SELECT * FROM ray_aux_source;

CREATE FUNCTION ray_guard_accounts() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended(current_schema(),0));
    RETURN NULL;
END
$$;
CREATE TRIGGER charge_guard BEFORE INSERT OR UPDATE OR DELETE ON provider_calls
    FOR EACH STATEMENT EXECUTE FUNCTION ray_guard_accounts();
CREATE TRIGGER usage_guard BEFORE INSERT OR UPDATE OR DELETE ON api_usage
    FOR EACH STATEMENT EXECUTE FUNCTION ray_guard_accounts();

CREATE FUNCTION ray_refresh_aux() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        DELETE FROM ray_aux_items WHERE id=OLD.id;
        RETURN OLD;
    END IF;
    IF TG_OP='UPDATE' AND OLD.id<>NEW.id THEN
        DELETE FROM ray_aux_items WHERE id=OLD.id;
    END IF;
    INSERT INTO ray_aux_items SELECT * FROM ray_aux_source WHERE id=NEW.id
        ON CONFLICT (id) DO UPDATE SET month=excluded.month, amount=excluded.amount;
    IF NOT FOUND THEN
        DELETE FROM ray_aux_items WHERE id=NEW.id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER charge_changed AFTER INSERT OR UPDATE OR DELETE ON provider_calls
    FOR EACH ROW EXECUTE FUNCTION ray_refresh_aux();
CREATE TRIGGER usage_changed AFTER INSERT OR UPDATE OR DELETE ON api_usage
    FOR EACH ROW EXECUTE FUNCTION ray_refresh_aux();
