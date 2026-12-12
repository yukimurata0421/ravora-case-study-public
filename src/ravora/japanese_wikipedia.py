"""Resolve background against a Japanese Wikipedia revision available at the X observation."""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
import json
import re
import time
import unicodedata
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup

from ravora.article_reading import Article, Edition, safe_text
from ravora import world_sources
from ravora.japanese_primary import SENSITIVE, normalize, public_record, posts, record, fetch_public
from ravora.japanese_event import co_mentions

PUBLISHER = '日本語版Wikipedia'
LICENSE = 'https://creativecommons.org/licenses/by-sa/4.0/'
API = 'https://ja.wikipedia.org/w/api.php?'
AMBIGUOUS = re.compile(r'\{\{\s*(?:曖昧さ回避|aimai|disambig(?:uation)?)\s*[|}]', re.I)
DETAIL = '背景の補足・'
EXPLANATION = re.compile(r'仕組み|メカニズム|観測|成因|原理|測定|ルール|ゲーム内容|システム|製法|構造|制作|開発|演奏|歴史|由来|特徴|構成|技術|世界観|番組内容|来歴|ゲームデザイン')
EXCLUDE_DETAIL = re.compile(r'一覧|履歴|騒動|問題|批判|不祥事|脚注|参考文献|キャラクター|スタッフ|登場人物|放送リスト|歌詞')



@dataclass(frozen=True)
class Lead:
    page: int
    title: str
    revision: int
    timestamp: str
    paragraphs: tuple
    references: tuple = ()
    sections: tuple = ()

    @property
    def url(self):
        return 'https://ja.wikipedia.org/w/index.php?oldid='+str(self.revision)


def query(get, **params):
    data=json.loads(get(API+urlencode(dict(format='json',formatversion=2,**params))))
    if 'error' in data:
        raise ValueError('wikipedia_api')
    return data


def lookup_terms(name, event=None):
    name=unicodedata.normalize('NFKC',name).strip('#＃ ').strip()
    base=re.sub(r'(?:くん|さん|ちゃん|周年記念ライブ\d*|キャラ診断|第\d+話)$','',name)
    parts = [name,base,*re.split(r'[_/]|で(?:禁断|開催)|の(?:最新|新作|お供)',base)[:2]]
    # An event hashtag often starts with a work or act, then names the occasion.
    parts += re.findall(r'^[A-Za-z][A-Za-z0-9 -]{2,}|^[ァ-ヺー]{3,}|^[一-龯]{2,}(?=特別通信|予告番組|周年|生放送|実況|キャラ診断)',base)
    parts += re.findall(r'^[ぁ-ゖ]{4,}(?=[ァ-ヺ])',base)
    if event:
        for value in re.findall(r'[「『【]([^」』】]{3,35})[」』】]',event.edition.title):
            block=SequenceMatcher(None,normalize(value),normalize(name),autojunk=False).find_longest_match()
            if block.size>=3 and block.size>=.45*len(normalize(value)):
                parts.append(value)
    return tuple(dict.fromkeys(s.strip() for s in parts if 2<=len(s.strip())<=80 and safe_text(s)))[:7]


def revision(get, title, observed):
    cutoff=datetime.fromtimestamp(observed,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for _ in range(3):
        items=query(get,action='query',prop='revisions',titles=title,rvstart=cutoff,rvlimit=1,
                    rvprop='ids|timestamp|content',rvslots='main',rvsection=0)['query']['pages']
        if len(items)!=1 or items[0].get('ns')!=0 or not items[0].get('revisions'):
            return None
        page=items[0];r=page['revisions'][0]
        raw=r.get('slots',{}).get('main',{}).get('content','')
        if not raw or r['timestamp']>cutoff or AMBIGUOUS.search(raw):
            return None
        redirect=re.match(r'\s*#(?:redirect|転送|リダイレクト)\s*:?\s*\[\[([^\]|#]+)(.*?)\]\]',raw,re.I)
        if redirect:
            if '#' in redirect[2]:
                return None
            title=redirect[1].strip()
            continue
        outline=query(get,action='parse',oldid=r['revid'],prop='sections|properties|categories')['parse']
        if (outline.get('revid')!=r['revid'] or outline.get('pageid')!=page['pageid']
                or 'disambiguation' in outline.get('properties',{}) or any(
                    '曖昧さ回避' in c.get('category','') for c in outline.get('categories',()))):
            return None
        indices=[0]+[s['index'] for s in outline.get('sections',()) if s.get('line')=='概要' and s.get('level')=='2'][:1]
        paragraphs=[]
        references=[]
        for index in indices:
            parsed=query(get,action='parse',oldid=r['revid'],section=index,prop='text|properties')['parse']
            if parsed.get('revid')!=r['revid'] or parsed.get('pageid')!=page['pageid']:
                return None
            doc=BeautifulSoup(parsed['text'],'html.parser')
            for anchor in doc.select('li[id^=cite_note] a.external[href]'):
                url=anchor.get('href','')
                if public_record(url) and urlsplit(url).hostname!='web.archive.org' and url not in references:
                    references.append(url)
            for node in doc.select('table,sup,figure,style,script,.hatnote,.navbox,.noprint,.metadata,.infobox,rt,rp,[role=navigation]'):
                node.decompose()
            for node in doc.select('p'):
                line=' '.join(node.stripped_strings)
                if 20<=len(line)<=1700 and safe_text(line) and not SENSITIVE.search(line) and line not in paragraphs:
                    paragraphs.append(line)
        if paragraphs:
            return Lead(page['pageid'],page['title'],r['revid'],r['timestamp'],tuple(paragraphs[:10]),tuple(references),
                        tuple((s['index'],s['line']) for s in outline.get('sections',()) if s.get('level')=='2'))
        return None


def detail_sections(get, lead):
    """Use explanatory prose from the same revision. Skip rosters, lyrics and episode tables."""
    headings = [(i, h) for i, h in lead.sections if EXPLANATION.search(h) and not EXCLUDE_DETAIL.search(h)]
    sections = []
    seen = set(lead.paragraphs)
    for index, heading in headings[:3]:
        try:
            page = query(get, action='parse', oldid=lead.revision, section=index, prop='text|properties')['parse']
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if (page.get('revid'), page.get('pageid')) != (lead.revision, lead.page):
            continue
        doc = BeautifulSoup(page['text'], 'html.parser')
        for node in doc.select('table,ul,ol,sup,figure,blockquote,style,script,.poem,.lyrics,.hatnote,.navbox,.metadata,rt,rp'):
            node.decompose()
        paragraphs = []
        for node in doc.select('p,dd'):
            if node.name == 'dd' and node.select_one('p,dd'):
                continue
            body = ' '.join(node.stripped_strings)
            if (45 <= len(body) <= 950 and '。' in body and safe_text(body)
                    and not SENSITIVE.search(body) and body not in seen):
                paragraphs.append(body)
                seen.add(body)
        # Keep source order and expose several different aspects in a finite input.
        for body in paragraphs[:12]:
            sections.append((DETAIL + heading, body, lead.url, PUBLISHER))
    return tuple(sections)


def corroborated(lead, term, context, event, name):
    # Require the primary record to identify this subject, or two posts to repeat a
    # distinctive piece of its description outside the trend name. A name by itself is ambiguous.
    ident=normalize(lead.title.partition(' (')[0])
    label=normalize(term)
    if (ident != label and re.search(r'劇中歌集|楽曲集|曲を収録した|挿入歌を収録', lead.title+' '+''.join(lead.paragraphs[:2]))
            and not (context and co_mentions(context,ident))):
        return False
    if event and len(label)>=3:
        evidence=normalize(event.edition.title+' '+ ' '.join(s[1] for s in event.source_sections[:4]))
        issuer=normalize(event.edition.publisher)
        description=normalize(lead.paragraphs[0])
        if label in evidence or label in issuer:
            if (ident in issuer or len(issuer)>=3 and issuer in description):
                return True
            clues=re.findall(r'[ァ-ヺー]{3,}|[一-龯]{3,}|[A-Za-z]{4,}',lead.paragraphs[0])
            verified = {c for c in map(normalize,clues) if len(c)>=3 and c not in label and label not in c and c in evidence}
            if len(verified) >= (1 if ident in label else 2):
                return True
        # Similar pronunciations and words appearing only in social reactions do not identify a brand.
        if ident not in label:
            return False
    if not context:
        return False
    # For a programme/work named by a compound hashtag, its title explains the
    # subject even if the encyclopaedia does not document that particular event.
    original=normalize(name)
    compound=bool(re.search(r'周年|記念|公演|特別通信|生放送|診断|公式|新作|番組|オフィシャル',name))
    if ((name.startswith(('#','＃')) or compound) and len(label)>=3 and label in original and co_mentions(context,original)
            and (label==ident or len(ident)>len(label) and label in ident)):
        return True
    if not co_mentions(context,label):
        return False
    minimum=max(2,(len({uid for uid,_ in context.posts})+4)//5)
    if ident!=label and len(ident)>=3 and len({u for u,line in context.posts if ident in line})>=minimum:
        return True
    # Historical redirects also resolve abbreviations. Check that the activity
    # discussed by independent authors fits the subject defined in the lead.
    description=normalize(lead.paragraphs[0])
    for definition,vocabulary in (
        (r'ゲーム|アプリゲーム',r'ゲーム|メンテ|プレイ|ガチャ|クエスト'),
        (r'番組',r'番組|放送|出演|視聴|収録'),
        (r'楽曲|シングル|作曲家|歌手|楽団|アイドル',r'作曲|楽曲|アルバム|ライブ|公演|コンサート'),
    ):
        if (ident!=label and re.search(definition,description) and
                len({uid for uid,line in context.posts if re.search(vocabulary,line)})>=minimum):
            return True
    parts=[lead.title,*lead.paragraphs[:3]]
    excluded={label,ident,normalize(lead.title)}
    matches=set()
    for index,text in enumerate(parts):
        text=re.sub(r'（[^（）]*）|\([^()]*\)',' ',text)
        # Only count a name/term, not a shared grammatical ending or four accidental characters.
        words=re.findall(r'[ァ-ヺー]{3,}|[一-龯]{3,}|[A-Za-z][A-Za-z0-9-]{3,}',text)
        words+=re.findall(r'[「『]([^」』]{3,40})[」』]',text)
        for word in words:
            clue=normalize(word)
            if len(clue)<3 or any(clue in v or v in clue for v in excluded if v):continue
            if clue in ('シングル','リリース','シリーズ','グループ','タイトル','メンバー','プレイヤー'):continue
            witnesses=len({uid for uid,line in context.posts if clue in line})
            if witnesses>=2 and index==1 and (witnesses>=minimum or len(clue)>=4):
                return True
            if witnesses>=minimum and not any(clue in other or other in clue for other in matches):
                matches.add(clue)
    if len(matches)>=2:
        return True
    return False


class WikiIndex:
    def __init__(self):
        self.get_revision = lru_cache(maxsize=384)(revision)
        self.results = {}
        self.retry_at = {}
        self.citations = {}
        self.details = lru_cache(maxsize=64)(detail_sections)

    def choose(self,name,observed,ctx,event,get):
        unavailable = None
        for token in dict.fromkeys((*lookup_terms(name,event), *ctx.titles)):
            try:
                item = self.get_revision(get, token, observed)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                unavailable = exc
                continue
            if item and corroborated(item,token,ctx,event,name):
                return item
        if unavailable is not None:
            raise unavailable

    def attach(self,rows,hits,events,groups,get,active):
        by_name={name:a for a in events for name in a.event_terms}
        clock={r[0]:r[2] for r in rows}
        self.results={k:v for k,v in self.results.items() if k[1] in clock.values()}
        self.retry_at={k:v for k,v in self.retry_at.items() if k[1] in clock.values()}
        self.citations={k:v for k,v in self.citations.items() if k[1] in clock.values()}
        selected={}
        for name in clock:
            hit=hits.get(name)
            if not hit or not hit.context or hit.reason in ('ambiguous_records','sensitive_event'):
                continue
            event=by_name.get(name)
            key=(name,clock[name],event.edition.url if event else '')
            if key not in self.results and self.retry_at.get(key,0)<=time.monotonic() and active():
                try:self.results[key]=self.choose(name,clock[name],hit.context,event,get)
                except (OSError,ValueError,KeyError,TypeError):
                    self.retry_at[key]=time.monotonic()+180
                    continue
            lead=self.results.get(key)
            if lead:selected[name]=lead
        result=[]
        for event in events:
            leads={selected[n].page:selected[n] for n in event.event_terms if n in selected}
            result.append(with_lead(event,next(iter(leads.values()))) if len(leads)==1 else event)
        linked={n for a in events for n in a.event_terms}
        attached={v.page for n,v in selected.items() if n in linked}
        assigned={}
        for cluster in groups:
            cluster=[n for n in cluster if n in hits and hits[n].reason not in ('sensitive_event','ambiguous_records')]
            if linked.intersection(cluster):continue
            choices={selected[n].page:selected[n] for n in cluster if n in selected}
            if len(choices)>1:
                # A concert or quiz can mention several members or characters. Its
                # common subject must be independently named under most aliases.
                coverage={p:sum(co_mentions(hits[n].context,normalize(v.title)) for n in cluster if hits[n].context)
                          for p,v in choices.items()}
                best=max(coverage.values())
                choices={p:v for p,v in choices.items() if coverage[p]==best and best>len(cluster)/2}
            if len(choices)!=1:continue
            page,lead=next(iter(choices.items()))
            if page not in attached:
                aliases = [n for n in cluster if selected.get(n) == lead or
                           hits[n].context and co_mentions(hits[n].context, normalize(lead.title))]
                if aliases:
                    assigned.setdefault(page,(lead,[]))[1].extend(aliases)
        for lead,names in assigned.values():
            row=next(r for r in rows if r[0] in names)
            date=lead.timestamp[:10]
            ed=Edition('ja',lead.title,'',lead.title,date,PUBLISHER,lead.url,'CC BY-SA 4.0',LICENSE,())
            article=Article(ed,(lead.title,),row[0],(),row[2]+7200,origin='wiki_background',discovery_region='JP',
                            x_poll=row[4],source_revision='jawiki:'+str(lead.revision),event_terms=tuple(names))
            # An encyclopaedia citation is only a discovery hint. Verify its issuer,
            # dated record and contemporary X context by the same rules as web search.
            matches={}
            for name in names:
                if selected.get(name)!=lead or not lead.references or not active():continue
                key=(name,clock[name],lead.revision)
                if key not in self.citations:
                    found={}
                    try:
                        entries=posts(get,name,clock[name])
                    except (OSError,ValueError,KeyError,TypeError):
                        entries=[]
                    reader=getattr(get,'cited_record',fetch_public if get is world_sources.fetch else get)
                    for url in lead.references[:3]:
                        if not entries or not active():break
                        try:
                            candidate=record(url,reader,name,entries,clock[name])
                        except (OSError,ValueError):
                            continue
                        if candidate:found[candidate.edition.url]=candidate
                    self.citations[key]=found
                matches.update(self.citations[key])
            if len(matches)==1:
                primary=next(iter(matches.values()))
                article=replace(primary,event_terms=tuple(names),x_poll=row[4],
                                source_dates=((primary.edition.url,primary.edition.date),))
            article = with_lead(article,lead)
            if article.origin == 'wiki_background' and active():
                article = replace(article, source_sections=article.source_sections+self.details(get,lead))
            result.append(article)
        return tuple(result)


def with_lead(article,lead):
    sections=tuple(('背景・'+lead.title,p,lead.url,PUBLISHER) for p in lead.paragraphs)
    return replace(article,source_sections=article.source_sections+sections,
                   source_dates=tuple(dict((*article.source_dates,(lead.url,lead.timestamp[:10]))).items()),
                   wiki_url=lead.url)
