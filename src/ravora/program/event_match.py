"""日本語報道で触れる事件の選別と複数の発行元での出来事の照合。"""

import re
import unicodedata
from datetime import date, timedelta
from hashlib import sha256

# Stories about a person's death, a victim, a missing or detained person, a sentence, abuse,
# or someone's illness are not aired at all: a VTuber's opinion is out of place there, and
# a report-only version still invites speculation about real people.
GRAVE = re.compile(
    r'死亡|死去|亡くな|遺族|遺体|葬儀|告別式|自殺|殉職|訃報|殺害|殺傷|殺人|被害者|行方不明|'
    r'拘束|勾留|死刑|処刑|性的|わいせつ|盗撮|痴漢|虐待|いじめ|暴言|ハラスメント|パワハラ|'
    r'療養|闘病|活動休止|体調不良'
)


def grave(article):
    titles = ' '.join(t for t, _, _, _ in article.source_sections)
    headline = article.edition.title + ' ' + titles
    lead = article.source_sections[0][1] if article.source_sections else ''
    # 芸能人が自分たちを冗談で呼ぶ表現は、実際の被害報道から区別する。
    # 見出しや別の文の被害、告発、事故などにはこの扱いを広げない。
    opening = lead[:300]
    if re.search('芸人|お笑い|バラエティ|漫才|コント', headline + opening) and not re.search(
        '暴力|事件|事故|犯罪|告発|通報|警察|容疑|けが|被害届|加害|訴訟|性的|詐欺', headline + lead
    ):
        opening = re.sub(
            r'((?:自分たち|僕ら|私たち|俺たち|二人|２人|2人)[^。！？「」\n]{0,45})被害者'
            r'(?=[^。！？\n]{0,20}(?:冗談|ジョーク|笑いを誘|と笑っ))',
            r'\1',
            opening,
        )
    # 「重体」は訃報より前の速報でも出る。関連リンクの遠い過去の事故とは区別する。
    serious = r'意識不明|意識が(?:ない|戻ら)|心肺停止|重体|瀕死|命に関わる|安否不明|救命措置|死傷|犠牲者'
    return bool(
        GRAVE.search(headline + ' ' + opening)
        or re.search(serious, headline + ' ' + lead)
        or re.search('人身事故|ひき逃げ|殺人未遂|通り魔|刺され|銃撃事件', headline)
        or (
            re.search('転覆|遭難|転落|衝突事故|爆発|火災|地滑り|土砂崩れ', headline)
            and re.search('重傷|重症|大けが|大ケガ|救助|搬送|取り残さ', headline + lead)
        )
    )


def _title_grams(title):
    text = unicodedata.normalize('NFKC', title)
    text = re.sub(r'[（(][^（）()]*[）)]\s*$', '', text)  # the publisher suffix
    text = re.sub(r'[\s「」『』【】…・、。!！?？:：\-—]', '', text)
    return {text[i : i + 2] for i in range(len(text) - 1)}


def same_story(a, b, limit=0.18):
    """Whether two headlines report one event. Unrelated headlines of a day score under .1."""
    x, y = _title_grams(a), _title_grams(b)
    return bool(x and y) and 2 * len(x & y) / (len(x) + len(y)) >= limit


def report_line(check):
    return check.startswith(('record/', 'ja-news/report/')) and check != 'ja-news/report/trend'


def event_evidence(title, reports):
    """Compare facts across the news desk and publisher releases, excluding commentary."""

    def clean(text):
        text = unicodedata.normalize('NFKC', text).lower()
        text = re.sub(r'^.{1,35}?によ(?:ると|れば|りますと)、', '', text)
        text = re.sub(r'(?:20\d\d年)?\d{1,2}月\d{1,2}日|\s+', '', text)
        return re.sub(r'[^a-z0-9ぁ-んァ-ヶー一-龥々]', '', text)

    headline = clean(re.sub(r'[（(][^（）()]*[）)]\s*$', '', title))
    lead = clean(reports[0]) if reports else ''
    body = ''.join(clean(line) for line in reports[:6])
    grams = {body[i : i + 4] for i in range(len(body) - 3)}
    quotes = set(re.findall(r'[「『“]([^」』”]{3,22})[」』”]', title))
    return headline, lead, grams, quotes, body


def repeated_event(first, second):
    left, a, x, quotes, body = first
    right, b, y, others, other = second
    # 同じ固有の引用に加えて、両方の報道に共通する場所と対象など二つの手掛かり。
    if quotes & others:
        from ravora.japanese_news_edit import information

        shared = information(body) & information(other)
        if len(shared) >= 5 and any(g in (left + body) and g in (right + other) for g in x & y):
            return True
    common = x & y
    if not common:
        return False
    # Two reports can describe the same result with different titles. Require
    # overlap beyond a name, or both the same leading subject and outcome.
    # Ignore boilerplate such as a trade show's date and list of platforms.
    if (
        len(common) >= 12
        and len(common) >= 0.35 * min(len(x), len(y))
        and any(g[:3] in left and g[:3] in right for g in common)
    ):
        return True
    for outcome in (r'下落|続落|急落|値下がり|円.{0,5}安', r'落選|不採択|選考から外れ', r'否決|採決|審議'):
        if re.search(outcome, left + a) and re.search(outcome, right + b):
            if any(subject in b for subject in re.findall(r'(?=([一-龥々ァ-ヶー]{5}))', a)):
                return True
    release = r'発売|リメイク|トレーラー|ビジュアル'
    return bool(
        re.search(release, left + a)
        and re.search(release, right + b)
        and left[:10] == right[:10]
        and len(left) >= 10
        and left[:4] in common
    )


EVENT_DAY = re.compile(
    r'(?<![0-9月年])(?:(?:(20\d{2})年)?(\d{1,2})月)?([0-9]{1,2})日(?=\s*(?:[、,に。]|付け|から|まで|$))'
)
EVENT_SUBJECT = re.compile(r'^([^、,]{2,45}?)(?:は|が|[、,])(.+)$')


def trend_event(section, published):
    """Return an explicit date and the actor and action in the article's opening claim."""
    from ravora.japanese_primary import normalize

    lead = unicodedata.normalize('NFKC', re.split(r'[。\n]', section[1], maxsplit=1)[0].strip())
    lead = re.sub(
        r'^(?:[【\[(（][^】\])）]{0,40}[】\])）]\s*)+', '', lead
    )  # 【12月10日 KOREA WAVE】 is a credit, not the event
    dates = list(EVENT_DAY.finditer(lead))
    if len(dates) != 1:
        return None
    event = dates[0]
    year, month, day = event.groups()
    try:
        publication = date.fromisoformat(published)
        if month is None and publication.day <= 3 and int(day) >= 27:
            publication = publication.replace(day=1) - timedelta(days=1)
        day = date(int(year or publication.year), int(month or publication.month), int(day))
    except (TypeError, ValueError):
        return None
    claim = (lead[: event.start()] + re.sub(r'^\s*[,、に]\s*', '', lead[event.end() :])).strip()
    subject = EVENT_SUBJECT.fullmatch(claim)
    if subject:
        actor, action = map(normalize, subject.groups())
        if len(actor) >= 2 and action:
            return day, actor, action
    return None


EVENT_ACTION = re.compile(
    r'(?P<recall>自主回収|リコール|回収)|'
    r'(?P<withdrawal>発売(?:の|を)?(?:中止|延期|見送)|販売(?:を)?(?:中止|停止|終了))|'
    r'(?P<launch>発売|販売(?:を)?(?:開始|始め))|'
    r'(?P<signing>獲得|契約(?:に|で)?合意|契約(?:を)?締結|入団)|'
    r'(?P<earnings>決算(?:を)?(?:発表|公表)|業績(?:見通し|予想))'
)
# A numbered model can be the direct object or qualify a regional sale. A series name is broader.
NUMBERED_PRODUCT_MODEL = re.compile(r'(?<![a-z0-9])([a-z]+)([0-9][a-z0-9]*)(?:の(?:国内|海外|全国))?$')


def event_action(action):
    """Find the predicate and its object, allowing specific equivalent verbs."""
    matches = list(EVENT_ACTION.finditer(action))
    if not matches:
        return None, ''
    verb = matches[-1]  # In e.g. a recall of a product already released, the recall is the action.
    target = re.split(r'していた|している|してきた|した', action[: verb.start()])[-1]
    target = re.sub(r'を(?:全国|国内|一部地域|オンライン)で$', '', target)
    return verb.lastgroup, re.sub(r'[をとのにが]$', '', target)


def same_trend_event(reference, other):
    """Require one event date, actor, action and object before bundling without editorial review."""
    if not reference or not other or reference[:2] != other[:2]:
        return False
    if len(reference[2]) >= 12 and reference[2] == other[2]:
        return True
    kind, target = event_action(reference[2])
    return kind is not None and len(target) >= 6 and (kind, target) == event_action(other[2])


def event_conflict(reference, other):
    """Exclude explicit disagreements and leave name variations for editorial review."""
    if reference is None or other is None:
        return False
    if reference[0] != other[0]:
        return True
    first_kind, first_target = event_action(reference[2])
    other_kind, other_target = event_action(other[2])
    if first_kind is None or other_kind is None:
        return False
    if first_kind != other_kind:
        return True
    if first_kind in ('launch', 'recall', 'withdrawal'):
        first_numbered = NUMBERED_PRODUCT_MODEL.search(first_target)
        other_numbered = NUMBERED_PRODUCT_MODEL.search(other_target)
        if first_numbered and other_numbered and first_numbered[1] == other_numbered[1]:
            return first_numbered[2] != other_numbered[2]
    # An explicit suffix on the same product family distinguishes, for example, model A from B.
    labels = [re.fullmatch(r'(.{3,}?)([a-z][a-z0-9]*)', target) for target in (first_target, other_target)]
    if all(labels):
        (first_family, first_model), (other_family, other_model) = (label.groups() for label in labels)
        return (
            first_family == other_family
            and not first_model.startswith(other_model)
            and not other_model.startswith(first_model)
        )
    return False


def event_pair_digest(reference, candidate):
    return sha256(repr((reference, candidate)).encode()).hexdigest()


def confirmed_trend_source(reference, candidate, checks):
    first, second = trend_event(*reference), trend_event(*candidate)
    return not event_conflict(first, second) and (
        same_trend_event(first, second) or event_pair_digest(reference, candidate) in checks
    )
