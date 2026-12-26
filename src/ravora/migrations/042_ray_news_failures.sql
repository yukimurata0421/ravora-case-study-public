-- 同じ準備枠で見送った見解だけ。会話や記事本文を保持しない。
CREATE TABLE ray_news_failures (
    slot INTEGER NOT NULL,
    draft TEXT NOT NULL,
    fragment TEXT NOT NULL CHECK (length(fragment)=64 AND fragment NOT GLOB '*[^a-f0-9]*'),
    lens TEXT NOT NULL CHECK (lens GLOB '[br][0-9][0-9]'),
    reason TEXT NOT NULL CHECK (reason IN ('extract','writing','review','verification')),
    PRIMARY KEY (slot,draft,fragment,lens),
    FOREIGN KEY (slot,draft) REFERENCES ray_news_plans(slot,draft) ON DELETE CASCADE
);
