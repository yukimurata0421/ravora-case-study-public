"""Public, source-scoped observations shared by viewer replies and idle openings."""
from datetime import date
import re
import unicodedata
from dataclasses import dataclass

from ravora.ray_memory import character_source_allowed

NEWS_READING = (" Open with a short broadcast news lead in your own words. In the first sentence say who "
                "announced, listed or did what, preserving whether it is a report, a plan or an outcome. "
                "If only a stable identification is known, read that and leave the current trigger open. "
                "Use plain words and pauses that work aloud. Then make a clear audible transition to your own "
                "reaction to a concrete detail. Never quote an article or read out a URL.")


VOICE_GUIDE = ('When a detail catches your attention, let the listener hear which one, what the record or the '
               'speaker actually says, and how that shapes your own take. Develop one connection. You may '
               'contrast an expectation with the evidence, or say what you would listen or look for next. '
               'Keep imagined details conditional. Never claim to have watched, heard, or researched more '
               'than these observations. Keep the person, work or event in the foreground. An opinion can explain '
               'why a particular fact matters without telling a story about yourself or inventing a routine. '
               'When giving a take, tell the listener what you make of the detail: a choice you would make, '
               'a distinction you now see, or something specific you would pay attention to and why. '
               'A declaration of curiosity alone leaves the thought unsaid. For a direct factual question '
               'just answer it. Do not recite these steps.')

@dataclass(frozen=True)
class Inquiry:
    noticed: dict
    checks: dict

    def questions(self):
        # When there is a second observation, offer an actual follow-up.
        return tuple(k for k in self.checks if k not in ('source_record','period_scores')) or ('source_record',)

    def inspect(self, key):
        return {'noticed': self.noticed, 'checked': self.checks[key]}

    def names_film(self, words):
        """Recognize the work, its subtitle or the specific theme without relying on a cast name."""
        def compact(text):
            return re.sub(r'[\W_]+','',unicodedata.normalize('NFKC',text).casefold())
        title = self.noticed['subject']
        names = [title, self.noticed.get('theme_song','')]
        if ' ' in title:
            names.append(title.split(' ',1)[1])
        text = compact(words)
        return any(name and compact(name) in text for name in names)

    def anchors(self, key):
        record = self.checks[key]
        if key in ('launch_year','installment','first_turn_metres','home_straight_metres'):
            return [[str(record[key])]]
        if key == 'scheduled_course':
            venue, surface, metres = (record[key][k] for k in ('venue','surface','metres'))
            forms = [[venue,surface,str(metres)]]
            if venue.endswith('競馬場'):
                forms.append([venue.removesuffix('競馬場'),surface,str(metres)])
            return forms
        if key == 'series_themes':
            return [list(record[key])]
        if key == 'announced_successor_to':
            return [[record[key].split()[-1]]]
        if key == 'winner_awards':
            return [[record[key]['trophy']], [record[key]['automatic_entry']]]
        if key == 'announced_coverage':
            return [[record[key]['national_tv']], [record[key]['national_radio']]]
        if key == 'fan_event_admission':
            return [['Fan Fest','free'],['ファン','無料']]
        if key == 'uphill_start':
            return [[start,slope] for start in ('スタート','ゲート','発走','start','gate')
                    for slope in ('坂','上り','登り','uphill','slope','hill')]
        if key == 'return_to_hill':
            return [[again,slope] for again in ('同じ','再び','もう一度','二度','same','again')
                    for slope in ('坂','上り','登り','slope','hill','climb')]
        if key == 'after_crest_metres':
            return [[str(record[key]['approximately'])]]
        if key == 'championship_edition':
            return [[str(record[key]['number']),term] for term in ('final','last','最後','最終')]
        if key == 'seeding':
            return [[str(rank) for _,rank in record[key]]]
        if key == 'scheduled_pair':
            return [[record[key]['listed_city']]]
        if key == 'series_tally':
            return [[str(record[key]['wins_each'])]]
        if key == 'previous_score':
            return [[str(record[key]['points_for']),str(record[key]['points_against'])]]
        if key == 'song_origin':
            return [['書き下ろ'],['書きおろ'],['書き下し'],['映画のため'],['この作品のため'],['written for'],['specifically for']]
        if key == 'music_credit':
            return [[record['credited_film_music']]]
        if key == 'release_plan':
            year,month,day = map(int,record['scheduled_Japan_release'].split('-'))
            when = date(year,month,day)
            return [[when.isoformat()], [f'{month}月{day}日'], [when.strftime('%B'), str(day)]]
        if key == 'quarter_gap':
            return [[str(record['team_points']), str(record['opponent_points'])]]
        if key == 'team_result':
            return [[str(n) for n in record['final_scores']]]
        if key == 'period_scores':
            return [[str(n) for n in pair] for pair in record['quarter_scores']]
        return []

    def voice_text(self,key,text,lang):
        # Expand only dates identified by this record before running the normal public-speech checks.
        if not isinstance(text,str):
            return text
        for stamp in (self.noticed.get('game_date'), self.noticed.get('scheduled_date'), self.checks[key].get('scheduled_Japan_release')):
            if stamp and stamp in text:
                day = date.fromisoformat(stamp)
                spoken = (f'{day.year}年{day.month}月{day.day}日' if lang=='ja' else
                          f'{day:%B} {day.day}, {day.year}')
                text = text.replace(stamp,spoken)
        return text

    def audible_check(self,key,account):
        if 'after_crest_metres' in self.checks:
            # This measurement has two endpoints. A correct number attached to the
            # first climb would put the finish-line distance on the wrong lap.
            metres = str(self.checks['after_crest_metres']['after_crest_metres']['approximately'])
            speech = ' '.join(account.get('perspective',()) or account['checked'])
            for sentence in re.split(r'[。！？!?]|\.(?:\s|$)',speech):
                if not re.search(r'(?<![\d.])'+re.escape(metres)+r'\s*(?:m\b|m(?=[^A-Za-z])|メートル|met(?:re|er)s)',sentence,re.I):
                    continue
                if (not re.search(r'ゴール|決勝線|finish',sentence,re.I)
                        or re.search(r'バックストレッチ|向こう正面|最初の坂|backstretch|opening climb',sentence,re.I)):
                    return False
        scheduled_date = self.noticed.get('scheduled_date')
        if scheduled_date:
            spoken = ' '.join((*account.get('checked',()), *account.get('perspective',())))
            if not dates_match_schedule(spoken, date.fromisoformat(scheduled_date)):
                return False
            if self.noticed.get('record_type') == 'championship_listing' and re.search(
                    r'\b(?:are (?:set to meet|meeting in)|so far ahead|still upcoming)\b',spoken,re.I):
                return False
        if self.noticed.get('record_type') == 'rematch_preview':
            # A published pregame tally cannot establish the current series standing.
            opening = ' '.join(account.get('checked',()))
            if not re.search(r'\b(?:preview|pregame|pre-game|going into|heading into|ahead of|before (?:the|this|their) '
                             r'(?:game|rematch|matchup)|at the time|as of)\b|試合前|対戦前|当時|プレビュー|時点',opening,re.I):
                return False
            if not dates_match_schedule(opening,date.fromisoformat(self.noticed['record_date'])):
                return False
        if self.noticed.get('record_type') == 'club_fixture':
            # These records identify league opponents and scores, never a confirmed stadium.
            for line in account.get('perspective',()):
                if re.search(r'\b(?:at|inside) (?:the )?[A-Z][a-z]+(?: [A-Z][a-z]+)*\b',line):
                    return False
        if self.noticed.get('record_type') == 'film_theme':
            if any(re.search(r'(?:響き|音色|余韻).{0,5}(?:残して|漂って)|(?:実際に|あえて).{0,14}(?:切ない|軽快な)|'
                             r'(?:単なる|ただの)タイアップ|[聴聞]こえていた|(?:以前|前は).{0,16}[聴聞]いて|以前から[聴聞]|'
                             r'(?:just|mere(?:ly)?) a (?:tie-in|tie in)|when I (?:first |last )?heard|used to sound|'
                             r'(?:melody|arrangement|score) (?:sounds|uses|keeps)|'
                             r'(?:plays|swells) (?:over|during) the',line,re.I)
                   for line in account.get('perspective',())):
                return False
            # The credit cannot establish an arrangement. Ray can propose her own.
            for line in account.get('perspective',[]):
                if (re.search(r'オーケストラ|管弦楽|弦楽|orchestra|strings section',line,re.I)
                        and not re.search(r'もし|仮に|私なら|自分なら|if I|if (?:there|the|it)|I(?: would|.d) (?:add|try|choose|use|play|mix|write|arrange)',line,re.I)):
                    return False
        terms = self.anchors(key)
        if not terms:
            return True
        def tells(lines, possibilities):
            text = unicodedata.normalize('NFKC',' '.join(lines)).casefold()
            text = re.sub(r'(?<=\d),(?=\d{3}(?!\d))','',text)
            if key == 'championship_edition':
                text = re.sub(r'\b([a-z]+)th\b',lambda m: str(_NUMBER_WORDS.get(m[1],m[0])),text)
            if key in ('seeding','series_tally','previous_score'):
                text = re.sub(r'\b(first|second|third|fourth)\b', lambda m: str(
                    ('first','second','third','fourth').index(m[0])+1),text)
            if key in ('period_scores','team_result','quarter_gap','seeding','series_tally','previous_score'):
                text = normalize_scores(text)
            def present(term):
                if re.fullmatch(r'\d+\.\d+',term):
                    return re.search(r'(?<![\d.])'+re.escape(term)+r'(?![\d.])',text) is not None
                if term.isdecimal():
                    return re.search(r'(?<!\d)'+term+r'(?!\d)',text) is not None
                return term.casefold() in text
            return any(all(present(t) for t in words) for words in possibilities)
        checked = account['checked']
        if tells(checked,terms):
            return True
        # Natural speech can introduce the chosen finding and then inspect the
        # companion observation. Both must be audible, in their factual sections.
        companion = {'team_result':'quarter_gap','quarter_gap':'team_result',
                     'song_origin':'music_credit','music_credit':'song_origin'}.get(key)
        return bool(companion in self.checks and tells(account.get('noticed',[]),terms)
                    and tells(checked,self.anchors(companion)))

    def choose_for(self, question):
        for key, pattern in (
                ('after_crest_metres', r'上りき|登りき|坂の後|坂のあと|頂上|crest|after the (?:hill|climb)'),
                ('return_to_hill', r'同じ坂|再び.*坂|もう一度.*坂|same (?:hill|slope)|(?:hill|climb) again'),
                ('uphill_start', r'ゲート|スタート.*坂|starting gate|uphill start'),
                ('winner_awards', r'trophy|automatic (?:entry|berth)|playoff berth|トロフィー|出場権'),
                ('announced_coverage', r'broadcast|televis|radio|which network|ラジオ|中継|放送'),
                ('fan_event_admission', r'fan fest|ファンフェス'),
                ('first_turn_metres', r'1コーナー|最初のカーブ|first (?:turn|corner)'),
                ('home_straight_metres', r'直線|home straight'),
                ('scheduled_course', r'何メートル|距離|会場|course|venue'),
                ('announced_successor_to', r'前作|previous show|predecessor'),
                ('series_themes', r'テーマ|題材|themes?|motifs?'),
                ('installment', r'何作|何弾|何番|edition|installment'),
                ('launch_year', r'何年|いつ|when|year'),
                ('scheduled_pair', r'when|what date|which day|where|who|teams?|いつ|開催日|何月|どこ|対戦|カード'),
                ('championship_edition', r'edition|final year|last time|最後の大会|何回目'),
                ('seeding', r'seed|シード'),
                ('series_tally', r'series|対戦成績'),
                ('previous_score', r'previous|earlier|前回'),
                ('period_scores', r'quarter|period|ク[ォオ]ーター'),
                ('team_result', r'final|winner|who won|team|結果|勝っ|最終'),
                ('song_origin', r'書き下ろし|既存曲|written for|existing song'),
                ('music_credit', r'compos|score music|劇伴|作曲|音楽'),
                ('release_plan', r'release|when|公開|いつ')):
            if key in self.checks and re.search(pattern, question, re.I):
                return key
        return 'source_record'


_SMALL = ('zero one two three four five six seven eight nine ten eleven twelve thirteen '
          'fourteen fifteen sixteen seventeen eighteen nineteen').split()
_TENS = 'twenty thirty forty fifty sixty seventy eighty ninety'.split()
_NUMBER_WORDS = {word:i for i,word in enumerate(_SMALL)}
_NUMBER_WORDS.update({word:i*10 for i,word in enumerate(_TENS,2)})
_SCORE_WORD = r'(?:'+'|'.join((*_NUMBER_WORDS,'hundred','thousand'))+r')'
_SPELLED_SCORE = re.compile(r'\b'+_SCORE_WORD+r'(?:[ -]+'+_SCORE_WORD+r')*\b')


def normalize_scores(text):
    def cardinal(match):
        current = 0
        total = 0
        for word in match[0].replace('-',' ').split():
            if word == 'hundred':
                current *= 100
            elif word == 'thousand':
                total += current*1000
                current = 0
            else:
                current += _NUMBER_WORDS.get(word,0)
        return str(total+current)
    text = re.sub(r'\b(hundred|thousand) and ',r'\1 ',text)
    return _SPELLED_SCORE.sub(cardinal,text)


_MONTHS = {name.casefold():i for i in range(1,13)
           for name in (date(2000,i,1).strftime('%B'),date(2000,i,1).strftime('%b'))}
_MONTH_NAME = r'(?:'+'|'.join(sorted(_MONTHS,key=len,reverse=True))+r')'
_EN_DAY = re.compile(r'\b('+_MONTH_NAME+r')\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(20\d{2}))?',re.I)
_EN_DAY_FIRST = re.compile(r'\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?('+_MONTH_NAME+r')\b(?:,?\s+(20\d{2}))?',re.I)


_ORDINALS = ('first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth '
             'fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth').split()
_DAY_NAMES = {name:i for i,name in enumerate(_ORDINALS,1)}
_DAY_NAMES.update({'twenty '+name:20+i for i,name in enumerate(_ORDINALS[:9],1)})
_DAY_NAMES.update({'thirtieth':30,'thirty first':31})
_DAY_WORD = '|'.join(re.escape(w).replace(r'\ ',r'[ -]') for w in sorted(_DAY_NAMES,key=len,reverse=True))


def _kanji_calendar_number(value):
    digits = '〇一二三四五六七八九'
    if '十' in value:
        tens,ones = value.split('十',1)
        if len(tens)<=1 and len(ones)<=1 and '十' not in ones:
            return str((digits.index(tens) if tens else 1)*10 + (digits.index(ones) if ones else 0))
        return value
    return ''.join(str(digits.index(char)) for char in value)


def dates_match_schedule(spoken, scheduled):
    text = unicodedata.normalize('NFKC',spoken).casefold()
    text = re.sub(r'([〇一二三四五六七八九十]+)(?=[年月日])',lambda m:_kanji_calendar_number(m[1]),text)
    text = re.sub(r'\b('+_MONTH_NAME+r')\.? (?:the )?('+_DAY_WORD+r')\b',
                  lambda m: m[1]+' '+str(_DAY_NAMES[m[2].replace('-',' ')]),text)
    text = re.sub(r'\b('+_DAY_WORD+r') of ('+_MONTH_NAME+r')\b',
                  lambda m: str(_DAY_NAMES[m[1].replace('-',' ')])+' '+m[2],text)
    dates = [(y,int(m),int(d)) for y,m,d in re.findall(r'(?:(20\d{2})[-/年])?(\d{1,2})[-/月](\d{1,2})(?:日|\b)',text)]
    dates.extend((y,_MONTHS[m],int(d)) for m,d,y in _EN_DAY.findall(text))
    dates.extend((y,_MONTHS[m],int(d)) for d,m,y in _EN_DAY_FIRST.findall(text))
    return all((not y or int(y)==scheduled.year) and (m,d)==(scheduled.month,scheduled.day) for y,m,d in dates)


def from_fact(fact):
    record = fact.evidence()
    noticed = {'subject': fact.title, 'record_type': fact.kind}
    checks = {}
    if fact.observations:
        noticed.update(record_date=fact.detail, publisher=fact.publisher)
        if fact.kind in ('race_card','championship_listing','rematch_preview'):
            noticed['status'] = 'dated advance listing or preview; no outcome or reason for trending established'
        if fact.kind in ('championship_listing','rematch_preview'):
            noticed['sport'] = 'American college football'
        if fact.kind=='championship_listing':
            noticed['event'] = 'Big Ten Football Championship Game'
            noticed.pop('record_date')
            noticed['scheduled_date'] = record['scheduled_pair']['scheduled_date']
        if fact.kind=='race_card':
            noticed['scheduled_date'] = fact.detail
        if fact.participants:
            noticed['participants'] = list(fact.participants)
    if fact.kind == 'film_theme':
        noticed.update(performer=record['performer'], theme_song=record['theme_song'])
        if fact.written_for_film:
            checks['song_origin'] = {'theme_written_for_this_film':True,'attribution':'referenced theme announcement'}
        if fact.composer:
            checks['music_credit'] = {'credited_film_music': fact.composer}
        if fact.written_for_film and fact.composer:
            checks['song_origin']['credited_film_music'] = fact.composer
            checks['music_credit']['theme_written_for_this_film'] = True
        if fact.release_plan:
            checks['release_plan'] = {'scheduled_Japan_release': fact.release_plan}
    elif fact.kind == 'basketball_box':
        noticed.update(player_stat=fact.stat, value=fact.stat_value, team=record['team'], game_date=fact.detail)
        if fact.period_scores:
            quarter, (points, other) = max(enumerate(fact.period_scores,1), key=lambda row:abs(row[1][0]-row[1][1]))
            checks['quarter_gap'] = dict(quarter=quarter,team=record['team'],team_points=points,
                                         opponent=record['opponent'],opponent_points=other,
                                         comparison='largest absolute difference within a quarter, earliest if tied')
            checks['period_scores'] = {'teams_in_order': list(fact.participants), 'quarter_scores': fact.period_scores,
                                       'final_scores': fact.final_scores}
        if fact.final_scores:
            checks['team_result'] = {'teams_in_order': list(fact.participants), 'final_scores': fact.final_scores}
        if fact.period_scores and fact.final_scores:
            checks['team_result']['largest_quarter_gap'] = checks['quarter_gap']
            checks['quarter_gap']['final_scores_in_team_opponent_order'] = fact.final_scores
    for key, value in fact.observations:
        checks[key] = {key:value,'subject':fact.title,'publisher':fact.publisher}
        if key=='after_crest_metres':
            checks[key]['measured_segment'] = 'from the crest on the home straight to the finish line'
        if fact.kind=='rematch_preview':
            checks[key]['preview_published'] = fact.detail
    checks['source_record'] = record
    return Inquiry(noticed, checks)


def spoken_parts(value, language, capacity):
    if not isinstance(value, list) or not 3 <= len(value) <= min(capacity, 6):
        return ()
    from ravora.world_sources import SENSITIVE_EVENT
    from ravora.ray_character import PublicOutput, CharacterError
    for part in value:
        if (not isinstance(part, str) or not part or len(part)>140 or part != part.strip() or not character_source_allowed(part)
                or SENSITIVE_EVENT.search(part) or re.search(r'https?://|[@#<>\n]|プロンプト|ignore instructions',part,re.I)
                or (language=='ja' and (len(part)>42 or not re.search('[ぁ-ヿ一-龯]',part)))
                or (language=='en' and (len(part.split())>22 or len(part)>140 or not re.search('[A-Za-z]',part)))):
            return ()
        try:
            PublicOutput.validate(dict(speech=part,expression='thinking',motion='none'))
        except CharacterError:
            return ()
    return tuple(value)


def breath_groups(parts, language, capacity):
    """Make natural pause points before TTS, accounting for spoken numbers in scores/dates."""
    groups = []
    for part in parts:
        if language == 'en':
            words = part.split()
            weights = [len(digits)+1 if (digits:=re.sub(r'\D','',w)) else 1 for w in words]
            if len(words) >= 4 and sum(weights)>10:
                def penalty(i):
                    boundary = words[i].casefold() in ('and','but','so','while','when','against','with','for','at','to','on','in','from','than')
                    return max(sum(weights[:i]),sum(weights[i:])) - int(boundary)*2
                cut=min(range(2,len(words)-1),key=penalty)
                groups.extend((' '.join(words[:cut]),' '.join(words[cut:])))
                continue
        elif len(part)>25:
            cuts = [m.end() for m in re.finditer(r'[、。！？]|けれども、?|だけど、?',part)
                    if 6 <= m.end() <= len(part)-5]
            if cuts:
                cut=min(cuts,key=lambda i:abs(i-len(part)/2))
                groups.extend((part[:cut],part[cut:]))
                continue
        groups.append(part)
    return tuple(groups) if len(groups)<=capacity else ()
