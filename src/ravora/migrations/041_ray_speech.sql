-- レイの日本語の話し方。視聴者の発言・人物像・会話本文は格納しない。
CREATE TABLE ray_speech_profile (
    locale TEXT PRIMARY KEY CHECK (locale='ja'),
    register TEXT NOT NULL CHECK (register IN ('feminine','polite')),
    attention TEXT NOT NULL CHECK (attention IN ('detail','choice','empathy')),
    recent INTEGER NOT NULL CHECK (recent BETWEEN 2 AND 32)
);
INSERT INTO ray_speech_profile VALUES ('ja','feminine','detail',12);

-- 発話の確定と同じトランザクションで記録。個人に由来する表現は会話とともに失効する。
CREATE TABLE ray_speech_history (
    id INTEGER PRIMARY KEY,
    turn_id TEXT UNIQUE NOT NULL REFERENCES conversation_turns(turn_id) ON DELETE CASCADE,
    channel TEXT NOT NULL CHECK (channel IN ('news','tier','viewer','developer')),
    topic TEXT NOT NULL,
    features TEXT NOT NULL CHECK (json_valid(features)),
    acknowledged REAL NOT NULL
);
CREATE INDEX ray_speech_topic ON ray_speech_history(channel,topic,id);
CREATE INDEX ray_speech_recent ON ray_speech_history(id) WHERE channel<>'developer';
CREATE TRIGGER ray_speech_forget AFTER UPDATE OF reply,played,status ON conversation_turns
WHEN NEW.played<>1 OR NEW.status<>'completed' OR NEW.reply IS NOT OLD.reply
BEGIN
    DELETE FROM ray_speech_history WHERE turn_id=OLD.turn_id;
END;

-- 番組の事前準備。固定した選択は原稿を再読するため残し、採用分だけ同じ枠の次稿で参照する。
CREATE TABLE ray_news_plans (
    slot INTEGER NOT NULL,
    draft TEXT NOT NULL,
    topic TEXT NOT NULL,
    choice TEXT NOT NULL CHECK (json_valid(choice)),
    features TEXT CHECK (features IS NULL OR json_valid(features)),
    prepared INTEGER,
    PRIMARY KEY (slot,draft),
    UNIQUE (slot,prepared),
    CHECK ((prepared IS NULL) = (features IS NULL))
);
CREATE INDEX ray_news_topic ON ray_news_plans(slot,topic,prepared);
