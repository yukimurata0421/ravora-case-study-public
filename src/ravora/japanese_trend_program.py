"""Pass approved Japanese trend manuscripts to the scheduled reading programme."""

from datetime import datetime
from hashlib import sha256
import json
import logging
import re
import unicodedata
from urllib.parse import urlsplit

from ravora.article_reading import Article, Edition, Line, safe_text
from ravora.japanese_announcements import JST
from ravora.japanese_primary import clean_url
from ravora.news_followup import passages
from ravora.twitch_schedule import DURATION

SCHEMA = "ravora.ja.trend-program.v1"
LOG = logging.getLogger(__name__)
TREND_LOOKBACK = 12 * 3600  # A trend seen the previous morning is not news at 19:00.
HOSTNAME = re.compile(r"(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)
X_SOURCES = ("x_api", "trends24")
HEADINGS = {"report": "概要", "view": "Rayの所感", "question": "視聴者への問い"}
LINE_ORDER = tuple(HEADINGS)


def normalized(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def observation_text(source, term, observed, *, style=0):
    local = observed.astimezone(JST)
    time = f"{local.month}月{local.day}日{local.hour}時"
    if local.minute:
        time += f"{local.minute}分"
    phrase = (
        f"ハッシュタグ「{term[1:]}」" if term.startswith(("#", "＃")) else f"「{term}」"
    )
    if source == "google":
        if style == 1:
            return f"{phrase}が日本のGoogleトレンドで急上昇したのは、{time}ごろです。"
        if style == 2:
            return f"日本のGoogleトレンドでは、{time}ごろに{phrase}が急上昇していたよ。"
        return f"{time}ごろ、日本のGoogleトレンドで{phrase}が急上昇しました。"
    if source in X_SOURCES:
        if style == 1:
            return f"{phrase}は、{time}ごろに日本のXのトレンドに入っていたよ。"
        if style == 2:
            return f"日本のXで{time}ごろにトレンド入りしていた言葉は、{phrase}です。"
        return f"{time}ごろ、日本のXのトレンドに{phrase}が入っていました。"
    raise ValueError("unknown trend source")


def dated(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("trend programme requires an explicit time zone")
    return stamp


def observation_matches(source, rank, discovery):
    if source == "google":
        return discovery == "google_trends" and rank is None
    return (
        source in X_SOURCES
        and discovery == "x_jp"
        and type(rank) is int
        and 1 <= rank <= 50
    )


def readings(plan, slot):
    """Validate the dated packet at its receiving end and return existing Article/Line objects."""
    from ravora.japanese_program import LOOKBACK

    start = datetime.fromtimestamp(slot, JST)
    prepared = plan["generated_at"]
    if (
        plan.get("schema") != SCHEMA
        or plan.get("slot") != slot
        or (start.hour, start.minute, start.second) != (19, 0, 0)
        or type(prepared) not in (float, int)
        or not slot - LOOKBACK <= prepared < slot
    ):
        raise ValueError("trend programme slot mismatch")
    result = {}
    for story in plan["topics"]:
        try:
            story_readings(story, slot, prepared, result)
        except (ValueError, KeyError, TypeError) as exc:
            # One malformed story must not take the other approved stories off air.
            LOG.warning("Japanese trend story held: %s", exc)
    if not result:
        raise ValueError("no approved trend manuscripts for this slot")
    return result


def story_readings(story, slot, prepared, result):
    trend = story["trend"]
    source, term, rank = trend["source"], trend["term"], trend.get("rank")
    observed = dated(trend["at"])
    discovery = "google_trends" if source == "google" else "x_jp"
    if (
        not safe_text(term)
        or not safe_text(story["title"])
        or not slot - TREND_LOOKBACK <= observed.timestamp() <= prepared
        or not readable_title(story["title"])
        or not observation_matches(source, rank, discovery)
    ):
        raise ValueError("invalid trend provenance")
    reports = story["lines"]
    if (
        not reports
        or reports[0]["kind"] != "report"
        or not reports[0]["text"].startswith(
            observation_text(source, term, observed)
        )
    ):
        raise ValueError("trend opening missing from approved manuscript")
    kinds = [line["kind"] for line in reports]
    if kinds != sorted(kinds, key=LINE_ORDER.index):
        raise ValueError("trend manuscript is out of order")
    documents = {doc["url"]: doc for doc in story["documents"]}
    if len(documents) != len(story["documents"]):
        raise ValueError("duplicate programme source")
    cited = reports[0]["source"]
    doc = documents[cited]
    urls = tuple(dict.fromkeys(line["source"] for line in reports))
    article = Article(
        Edition(
            "ja",
            story["title"],
            term,
            story["title"],
            doc["at"],
            publisher_name(doc),
            cited,
            "",
            "",
            (),
        ),
        (),
        term,
        urls,
        slot + DURATION,
        origin="publisher_event",
        discovery=discovery,
        discovery_region="JP",
        source_sections=tuple(
            (d["title"], d["body"], d["url"], d["name"]) for d in documents.values()
        ),
        source_dates=tuple((d["url"], d["at"]) for d in documents.values()),
        event_terms=tuple(story["terms"]),
        trend_observation=(source, observed.isoformat(), rank),
    )
    if (
        not article.topic_key
        or article.topic_key in result
        or term not in article.event_terms
        or not all(safe_text(label) for label in article.event_terms)
    ):
        raise ValueError("invalid or duplicate programme subject")
    chapters, credited = [], set()
    for number, line in enumerate(reports):
        kind, url, text = line["kind"], line["source"], line["text"]
        doc = documents[url]
        quote = normalized(line["quote"])
        if (
            kind not in HEADINGS
            or not safe_text(text)
            or not clean_url(url)
            or not 8 <= len(quote) <= 320
            or quote not in normalized(doc["body"])
            or dated(doc["at"]).timestamp() > prepared
        ):
            raise ValueError("invalid programme line or evidence")
        if kind == "report":
            name = line["publisher"]
            if not safe_text(name) or name != publisher_name(doc):
                raise ValueError("programme publisher mismatch")
            if (
                name not in credited
                and normalized(name).casefold() not in normalized(text).casefold()
            ):
                raise ValueError("programme publisher missing from speech")
            credited.add(name)
        proof = sha256(
            json.dumps(
                [trend, line, doc], ensure_ascii=False, sort_keys=True
            ).encode()
        ).hexdigest()
        chapters.append(
            tuple(
                Line(
                    "discussion",
                    0,
                    part,
                    url,
                    HEADINGS[kind],
                    f"ja-trend/{kind}/{number}",
                    proof,
                    article.expires,
                    source_urls=(url,),
                )
                for part in passages(text, "ja")
            )
        )
    result[article.topic_key] = article, tuple(chapters)


def publisher_name(doc):
    name = re.split(r"\s+[|｜–—]\s+", doc["name"] or "", maxsplit=1)[0].strip()
    if not name or HOSTNAME.fullmatch(name):
        # A bare domain is not a name a listener can follow ("www.fashion-press.netの発表").
        raise ValueError("programme publisher has no name")
    return name


def readable_title(title):
    """Japanese text a listener and the overlay can use; rejects mixed-script garbage."""
    try:
        unicodedata.normalize("NFKC", title).encode("cp932")
    except UnicodeEncodeError:
        return False
    return True
