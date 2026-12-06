"""Read individually dated fixtures from versioned, reusable datasets. Worker thread only."""
import csv
from datetime import date, datetime
import io
import json
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ravora.world_sources import Fact, key, safe_title

JP_REPO = 'k-addtimes/jleague_open_data'
EN_REPO = 'openfootball/football.json'
JP_SOURCE = 'アディショナルタイムズ'
EN_SOURCE = 'OpenFootball'
FIXTURE_TTL = 1200


def fixture_request(term, links):
    # Links may route a lookup but cannot supply a fact, host, path or search query to HTTP.
    term = key(term)
    if not safe_title(re.sub(r' (vs|v)\. ', r' \1 ', term)) and not re.fullmatch(
            r"[a-z][a-z .'-]{1,36} (?:vs\.?|v\.?) [a-z][a-z .'-]{1,36}", term):
        return None
    if re.search(r'[ぁ-んァ-ヺ一-龯]', term) or any(
        urlsplit(url).hostname in {'www.jleague.jp', 'www.jfa.jp', 'www.cerezo.jp'}
        for url, _ in links
    ):
        return 'jp'
    if re.fullmatch(r"[a-z][a-z .'-]{1,36} (?:vs\.?|v\.?) [a-z][a-z .'-]{1,36}", term):
        return 'eng'
    return None


def pair_aliases(home, away):
    def short(team):
        return re.sub(r' (?:fc|afc)$', '', key(team))
    a, b = short(home), short(away)
    return {a+' vs '+b, b+' vs '+a, a+' v '+b, b+' v '+a}


class FixtureIndex:
    def __init__(self, get):
        self.get = get
        self.cache = {}

    def read(self, league, now):
        zone = ZoneInfo('Asia/Tokyo' if league == 'jp' else 'Europe/London')
        day = datetime.fromtimestamp(now, zone).date()
        cached = self.cache.get(league)
        if cached and cached[0] == day and 0 <= now-cached[1] < (FIXTURE_TTL if cached[2] is not None else 180):
            if cached[2] is None:
                raise ValueError('fixture_source_unavailable')
            return cached[2]
        self.cache[league] = (day, now, None)
        repo = JP_REPO if league == 'jp' else EN_REPO
        sha = json.loads(self.get(f'https://api.github.com/repos/{repo}/commits/HEAD'))['sha']
        if not re.fullmatch('[a-f0-9]{40}', sha):
            raise ValueError('fixture_revision')
        raw = f'https://raw.githubusercontent.com/{repo}/{sha}/'
        if league == 'jp':
            clubs = {}
            for row in csv.DictReader(io.StringIO(self.get(raw+'team_ids.csv').decode('utf-8-sig')), skipinitialspace=True):
                clubs[row['id']] = (row['teamName'].strip(), key(row['shortName']))
            path = 'processed/current_schedule_with_ids.csv'
            rows = []
            for row in csv.DictReader(io.StringIO(self.get(raw+path).decode('utf-8-sig'))):
                home = clubs.get(row['homeTeamId'])
                away = clubs.get(row['awayTeamId'])
                if (row['competitionName'] in ('J1','J2','J3') and home and away
                        and home[1] == key(row['homeTeam']) and away[1] == key(row['awayTeam'])):
                    rows.append((row['date'].replace('/', '-'), home[0], away[0]))
        else:
            year = day.year if day.month >= 7 else day.year-1
            path = f'{year}-{(year+1)%100:02d}/en.1.json'
            data = json.loads(self.get(raw+path))
            if data['name'] != f'English Premier League {year}/{(year+1)%100:02d}':
                raise ValueError('fixture_league')
            rows = [(r.get('date'), r.get('team1'), r.get('team2')) for r in data['matches'] if isinstance(r,dict)]
        citation = f'https://github.com/{repo}/blob/{sha}/{path}'
        fixtures = []
        for stamp, home, away in rows:
            if not isinstance(stamp,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',stamp):
                continue
            try:
                scheduled = date.fromisoformat(stamp)
            except ValueError:
                continue
            if (abs((scheduled-day).days) <= 1 and all(isinstance(t,str) and safe_title(t) for t in (home,away))
                    and home != away):
                title = home + (' 対 ' if league == 'jp' else ' vs ') + away
                publisher = JP_SOURCE if league == 'jp' else EN_SOURCE
                fixtures.append(Fact(league+'/'+key(home)+'/'+key(away), title, 'learning', stamp,
                                     citation, 'fixture_schedule', participants=(home,away), publisher=publisher))
        self.cache[league] = (day, now, fixtures)
        return fixtures

    def recent(self, now):
        for _, fetched, facts in self.cache.values():
            if facts is not None and 0 <= now-fetched < FIXTURE_TTL:
                for fact in facts:
                    yield fact, fetched+FIXTURE_TTL


def matches_subject(fact, subject):
    subject = re.sub(r'\b(vs|v)\. ', r'\1 ', key(subject))
    if key(fact.title) == subject:
        return True
    if fact.kind == 'fixture_schedule':
        return subject in ({key(t) for t in fact.participants} | {re.sub(r' (?:fc|afc)$', '', key(t)) for t in fact.participants} | pair_aliases(*fact.participants))
    return False


def trend_fixture(facts, term):
    """Only a full club identity or a named pairing establishes a football context."""
    norm = key(term)
    matches = []
    for fact in facts:
        if not matches_subject(fact, norm):
            continue
        if norm in (key(team) for team in fact.participants):
            if not (re.search(r'\b(?:fc|afc)\b',norm)
                    or len(norm)>=6 and re.search(r'[ァ-ヺー]{3}',norm)):
                continue
        elif not re.search(r'\b(?:v|vs)\b|対',norm):
            continue
        matches.append(fact)
    return matches[0] if len(matches)==1 else None
