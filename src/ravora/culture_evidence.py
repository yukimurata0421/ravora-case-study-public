"""Locate independently published article identities, then verify their Wikidata statements."""
from datetime import datetime, timedelta, timezone
from html import unescape
import json
import re
from urllib.parse import urlencode

from . import world_sources as sources
from .news_evidence import Record, form

TTL = 3600


def candidates(get, region, now):
    lang = {'JP':'ja','US':'en'}[region]
    day = datetime.fromtimestamp(now,timezone.utc).date() - timedelta(days=1)
    project = lang+'.wikipedia'
    url = f'https://wikimedia.org/api/rest_v1/metrics/pageviews/top/{project}/all-access/{day:%Y/%m/%d}'
    rows = json.loads(get(url))['items']
    if len(rows) != 1 or (rows[0]['project'],rows[0]['access']) != (project,'all-access'):
        raise ValueError('pageview_identity')
    if (rows[0]['year'],rows[0]['month'],rows[0]['day']) != tuple(day.strftime('%Y-%m-%d').split('-')):
        raise ValueError('pageview_date')
    return {r['article'].replace('_',' ') for r in rows[0]['articles'][:1000]
            if isinstance(r,dict) and isinstance(r.get('article'),str) and isinstance(r.get('rank'),int)}


def calendar_titles(get, region, year):
    # These indexes supply public page identities. Their prose is never fetched.
    lang = 'ja' if region=='JP' else 'en'
    pages = ((f'{year}年の音楽',f'{year}年の日本公開映画',f'{year}年のテレビ (日本)') if lang=='ja' else
             (f'{year} in video games',f'List of American films of {year}',f'{year} in music'))
    for page in pages:
        query = urlencode(dict(action='parse',page=page,prop='links',format='json',formatversion=2))
        try:
            data = json.loads(get(f'https://{lang}.wikipedia.org/w/api.php?'+query))['parse']
            if data.get('title') != page:
                continue
            yield from (row['title'] for row in data['links'][:5000] if isinstance(row,dict) and row.get('ns')==0
                        and isinstance(row.get('title'),str) and row.get('exists') is True)
        except (OSError,ValueError,KeyError,TypeError):
            continue


def base_subject(subject):
    # Restrict affixes to discussion markers. A generic substring may name another work.
    text = sources.key(subject)
    base = re.sub(r'(?:第[0-9０-９]{1,3}話|同時視聴|(?:の)?実況|\s+watch\s+party)$','',text)
    return form(base)


def wikipedia(get,language,**query):
    url = f'https://{language}.wikipedia.org/w/api.php?'+urlencode(dict(format='json',formatversion=2,**query))
    return json.loads(get(url))


def films(get,year):
    result = set()
    for release_year in (year,year+1):
        try:
            data = wikipedia(get,'ja',action='query',list='categorymembers',cmnamespace=0,cmlimit=500,
                             cmtitle=f'Category:{release_year}年のアニメ映画')
            result.update(r['title'] for r in data['query']['categorymembers']
                          if r.get('ns')==0 and sources.safe_title(r['title']) and not sources.SENSITIVE_EVENT.search(r['title']))
        except (ValueError,KeyError,TypeError,OSError):
            continue
    return result


def film_subject(title):
    return title.removeprefix('映画').split(' ',1)[0]


def theme_record(get,title,until):
    data = wikipedia(get,'ja',action='parse',page=title,prop='wikitext|revid')['parse']
    rev = data.get('revid')
    if data.get('title')!=title or type(rev) is not int or rev<1:
        return None
    markup = data['wikitext']
    fields = re.findall(r'^\|\s*主題歌\s*=\s*\[\[([^|\[\]]+)\]\]「([^「」]+)」[ \t]*$',markup,re.M)
    if len(fields)!=1:
        return None
    artist,song = fields[0]
    if not all(sources.safe_title(n) and not sources.SENSITIVE_EVENT.search(n) for n in (artist,song)):
        return None
    # Require a citation on this particular credit. Neither the article nor the reference is sent to the model.
    refs = re.findall(r'^;「'+re.escape(song)+r'」\s*<ref[^>]*>([^<>]{1,1800})</ref>',markup,re.M)
    citations = [sources.reference(m[1]) for r in refs if artist in r and song in r
                 if (m:=re.search(r'\|url=(https://[^|\s{}]+)',r))]
    if not any(citations):
        return None
    credits = re.findall(r'^\|[ \t]*音楽[ \t]*=[ \t]*\[\[([^|\[\]\n]+)\]\][ \t]*$', markup, re.M)
    composer = credits[0] if len(credits)==1 and sources.safe_title(credits[0]) and not sources.SENSITIVE_EVENT.search(credits[0]) else ''
    dates = re.findall(r'^\|[ \t]*公開[ \t]*=[ \t]*\{\{flagicon\|JPN\}\} +\[\[(\d{4})年\]\]\[\[(\d{1,2})月(\d{1,2})日\]\][ \t]*$', markup, re.M)
    release = ''
    if len(dates)==1:
        try:
            release = datetime(*map(int, dates[0])).date().isoformat()
        except ValueError:
            pass
    # A referenced credit can identify a commission. Do not infer one from the artist alone.
    commissioned = re.compile(re.escape(artist)+r'(?:の|、[ 　]*)書き下ろし(?:楽曲|新曲)?[ 　]*「'+re.escape(song)+'」')
    origin_reference = next((sources.reference(link[1]) for ref in refs
                             if (m:=re.search(r'\|title=([^|{}]+)',ref)) and title in m[1] and
                             '主題歌' in m[1] and commissioned.search(m[1]) and
                             (link:=re.search(r'\|url=(https://[^|\s{}]+)',ref)) and sources.reference(link[1])), '')
    fact=sources.Fact('jawiki/film/'+title,title,'music','',f'https://ja.wikipedia.org/w/index.php?oldid={rev}',
                      'film_theme',(artist,song),'Wikipedia',upstream=origin_reference or next(c for c in citations if c),
                      composer=composer, release_plan=release, written_for_film=bool(origin_reference))
    anchors=(form(title),form(song))
    brand=form(film_subject(title))
    # A short franchise tag alone does not identify this film. Require a separately observed song fragment.
    chorus=form(song)
    pairs=tuple((a,b) for n in range(5,len(chorus)+1) for a,b in
                ((brand,chorus[:n]),(chorus[:n],brand))) if len(brand)>=4 else ()
    return Record(fact,anchors,pairs,until)


def cup_results(get,region,now):
    day=datetime.fromtimestamp(now,timezone.utc).date()
    year=day.year
    obj=wikipedia(get,'en',action='parse',page=f'{year} NBA Cup',prop='wikitext|revid')['parse']
    rev=obj.get('revid')
    if obj.get('title')!=f'{year} NBA Cup' or type(rev) is not int or rev<1:
        raise ValueError('cup_identity')
    answer=[]
    for row in re.findall(r'\{\{Basketballbox\b(.*?)\n\}\}',obj['wikitext'],re.I|re.S):
        def field(name):
            match=re.search(r'\|'+name+r'=([^\n]*?)(?= +\|[A-Za-z0-9]+=|\n|$)',row)
            return match[1].strip() if match else ''
        try:
            played=datetime.strptime(field('date')+' '+str(year),'%B %d %Y').date()
        except ValueError:
            continue
        if not 0<=(day-played).days<=2:
            continue
        box=re.fullmatch(r'\[(https://www\.nba\.com/game/[a-z0-9-]+-(\d{10})) Recap\]',field('report'))
        teams=[re.fullmatch(r'\[\[([A-Za-z .-]+)\]\]',field('team'+side)) for side in '12']
        scores=[field('score'+side).strip("'") for side in '12']
        if (not box or not all(t and sources.safe_title(t[1]) for t in teams) or
                not all(re.fullmatch('[1-9][0-9]{1,2}',n) for n in scores) or scores[0]==scores[1]):
            continue
        until=datetime.combine(played+timedelta(days=3),datetime.min.time(),timezone.utc).timestamp()
        quarters = [re.fullmatch(r'([0-9]{1,2})[–-]([0-9]{1,2})', field('Q'+str(n)).replace("'",'')) for n in range(1,5)]
        periods = [tuple(map(int,q.groups())) for q in quarters] if all(quarters) else []
        if periods and tuple(map(sum, zip(*periods))) != tuple(map(int,scores)):
            periods = []
        for i in (0,1):
            team,opp=teams[i][1],teams[1-i][1]
            athletes=[]
            for stat in ('points','rebounds'):
                line=field(stat+str(i+1))
                values=re.fullmatch(r'((?:\[\[[^]\n]+\]\](?:, )?)+) \(([1-9][0-9]?)\)',line)
                if not values:
                    continue
                for full in re.findall(r'\[\[([^]|]+)(?:\|[^]]+)?\]\]',values[1]):
                    if len(full.split())>=2 and sources.safe_title(full) and not sources.SENSITIVE_EVENT.search(full):
                        athletes.append((full,stat,int(values[2])))
            for name,stat,value in athletes:
                fact=sources.Fact('nba/cup/'+box[2]+'/'+form(name)+'/'+stat,name,'learning',played.isoformat(),
                                  f'https://en.wikipedia.org/w/index.php?oldid={rev}','basketball_box',
                                  (team,opp), 'Wikipedia',stat=stat,stat_value=value,upstream=box[1],
                                  final_scores=(int(scores[i]),int(scores[1-i])),
                                  period_scores=tuple((q[i],q[1-i]) for q in periods))
                surname=form(name.split()[-1])
                pairs=tuple((surname,form(other)) for other,_,_ in athletes if other!=name and len(surname)>=5)
                answer.append(Record(fact,(form(name),),pairs,until))
    return answer


def draft_records(get,region,now):
    year=datetime.fromtimestamp(now,timezone.utc).year
    records=[]
    for y in (year,year-1):
        try:
            data=wikipedia(get,'en',action='parse',page=f'{y} NBA draft',section=1,prop='text|revid')['parse']
            rev=data['revid']
            if data['title']!=f'{y} NBA draft' or type(rev) is not int or rev<1 or 'Draft selections' not in data['text']:
                continue
            for table in re.findall(r'<table\b[^>]*>(.*?)</table>',data['text'],re.S):
                rows=re.findall(r'<tr\b[^>]*>(.*?)</tr>',table,re.S)
                if not rows:
                    continue
                cols=[unescape(re.sub('<[^>]+>','',c)).strip() for c in re.findall(r'<th\b[^>]*>(.*?)</th>',rows[0],re.S)]
                if len(cols)<6 or cols[1:3]!=['Pick','Player'] or cols[5]!='Team':
                    continue
                for row in rows[1:]:
                    cells=re.findall(r'<td\b[^>]*>(.*?)</td>',row,re.S)
                    if len(cells)<6:
                        continue
                    pick=re.sub('<[^>]+>','',cells[1]).strip()
                    def linked(cell):
                        links=re.findall(r'<a href="/wiki/[^"#]+"[^>]*>([^<>]+)</a>',cell)
                        return unescape(links[0]) if len(links)==1 else ''
                    name,team=linked(cells[2]),linked(cells[5])
                    if (not re.fullmatch('[1-9][0-9]?',pick) or len(name.split())<2 or
                            not all(sources.safe_title(n) and not sources.SENSITIVE_EVENT.search(n) for n in (name,team))):
                        continue
                    fact=sources.Fact(f'nba/draft/{y}/{pick}',name,'learning',str(y),f'https://en.wikipedia.org/w/index.php?oldid={rev}',
                                      'draft_pick',(team,pick),'Wikipedia')
                    records.append(Record(fact,(form(name),),(),now+6*3600))
        except (OSError,ValueError,TypeError,KeyError):
            continue
    if not records:
        raise ValueError('no_draft_records')
    return records


class CultureIndex:
    def __init__(self, get, reader=None):
        self.get = get
        self.wikidata = reader or sources.WikidataReader()
        self.catalog = {}
        self.results = {}
        self.film_titles = set()
        self.theme_cache = {}

    def records(self, region, language, subjects, now, research):
        if region not in ('US','JP'):
            return ()
        until, titles, status = self.catalog.get(region,(0,{},'starting'))
        if now >= until and research:
            try:
                titles = {}
                try:
                    popular = candidates(self.get,region,now)
                except (OSError,ValueError,KeyError,TypeError):
                    popular = set()
                year = datetime.fromtimestamp(now,timezone.utc).year
                names = popular.union(calendar_titles(self.get,region,year))
                if region=='JP':
                    self.film_titles = films(self.get,year)
                    self.theme_cache = {}
                    names.update(self.film_titles)
                if not names:
                    raise ValueError('culture_catalog_unavailable')
                for title in names:
                    # A disambiguation suffix is part of the page identity.
                    if sources.safe_title(title) and not sources.SENSITIVE_EVENT.search(title):
                        alias = form(title)
                        if len(alias)>=3 and not alias.isdigit():
                            titles.setdefault(alias,set()).add(title)
                until,status = now+TTL,'ok'
            except Exception as exc:
                until,titles,status = now+180,{},type(exc).__name__
            self.catalog[region] = until,titles,status
        if now >= until:
            return ()
        wiki = 'ja' if region=='JP' else 'en'
        for k in list(self.results):
            if self.results[k][0] <= now:
                del self.results[k]
        # Only the catalog title is allowed to form an outgoing request.
        signals = {}
        for term in subjects:
            signals.setdefault(base_subject(term),set()).add(form(term))
        keys = set(signals)
        checked = 0
        records = []
        if region=='JP':
            for title in sorted(self.film_titles):
                if not ({form(title),form(film_subject(title))} & keys):
                    continue
                if title not in self.theme_cache and research and checked<3:
                    checked+=1
                    try:
                        self.theme_cache[title]=theme_record(self.get,title,until)
                    except (ValueError,KeyError,TypeError,OSError):
                        continue
                if record := self.theme_cache.get(title):
                    records.append(record)
        for key in sorted(keys & titles.keys()):
            if len(titles[key]) != 1:
                continue
            title, = titles[key]
            identity = (wiki,title,language)
            if identity not in self.results and research and checked < 3:
                checked += 1
                try:
                    data = self.wikidata.read(self.get,action='wbgetentities',sites=wiki+'wiki',titles=title,
                                            languages=language,props='labels|claims|info')['entities']
                    fact = None
                    if len(data) == 1:
                        qid, entity = next(iter(data.items()))
                        fact = sources.entity_fact(qid,entity,language,now) if entity.get('id')==qid else None
                    record = Record(fact,tuple({key,form(fact.title)}),(),until) if fact else None
                    self.results[identity] = until,record
                except Exception:
                    self.results[identity] = min(until,now+180),None
            if identity in self.results and (record := self.results[identity][1]):
                records.append(Record(record.fact,tuple(sorted(set(record.anchors)|signals[key])),(),record.valid_until))
        return tuple(records)
