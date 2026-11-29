"""Text checks shared by public callbacks, chapter titles and highlight drafts."""
import re
import unicodedata

_CONTACT = re.compile(
    r'https?://|www\.|@[\w.-]+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|'
    r'(?<!\d)(?:\+?\d[\s().‐‑–ー-]*){9,}\d(?!\d)|\d{2,4}[-‐ ]\d{2,4}[-‐ ]\d{3,4}|'
    r'住所|電話番号|本名|学校名|会社名|口座番号|暗証番号|パスワード|'
    r'\b(?:my (?:address|phone|real name)|my name is|call me)\b|名前は|と申します|と呼んで|'
    r'(?:^|[。！!？?])私[はが][ァ-ヶー一-龯A-Za-z0-9]{2,18}(?:です|だよ)?[。！!]|'
    r'(?:です|だよ)?[、, ]*私の名前', re.I)


def contains_personal_details(text, *, display_name=''):
    value = unicodedata.normalize('NFKC', text or '').casefold()
    name = unicodedata.normalize('NFKC', display_name or '').strip().casefold()
    if name and re.search(re.escape(name) if not name.isascii() else
                          r'(?<![a-z0-9_])' + re.escape(name) + r'(?![a-z0-9_])', value):
        return True
    return bool(_CONTACT.search(value))
