-- 個人用メモの参照は開発者会話だけ。公開返信、ニュース、集計の検索対象に含めない。
CREATE TABLE profile_notes (
    owner text NOT NULL, category text NOT NULL CHECK(category IN ('Identity','Values','Preferences','Relationship')),
    subject text NOT NULL, aliases text NOT NULL, statement text NOT NULL,
    as_of double precision NOT NULL, provenance text NOT NULL, event_id text,
    PRIMARY KEY(owner,category,subject)
);
CREATE TABLE background_scripts (
    source text PRIMARY KEY, day text NOT NULL, body text NOT NULL
);
-- 空の原稿庫も戻せるように、移行した区画だけを記録する。ファイル名や本文は保持しない。
CREATE TABLE ray_imported_banks (
    area text NOT NULL, slot bigint NOT NULL CHECK(slot >= 0), PRIMARY KEY(area,slot)
);
