-- 投稿本文を保存しない。古い再配信で拒否を解除せず、削除「依頼」と「実施」を分ける。
CREATE TABLE privacy_preferences (
    viewer text PRIMARY KEY,
    disabled bigint NOT NULL CHECK(disabled IN (0,1)),
    published double precision NOT NULL
);
CREATE TABLE privacy_requests (
    viewer text NOT NULL,
    channel text NOT NULL,
    requested double precision NOT NULL,
    received double precision NOT NULL,
    completed double precision,
    PRIMARY KEY(viewer,channel,requested)
);
CREATE UNIQUE INDEX pending_privacy_request ON privacy_requests(viewer,channel) WHERE completed IS NULL;
