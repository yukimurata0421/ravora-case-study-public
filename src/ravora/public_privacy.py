"""Text checks shared by public callbacks, chapter titles and highlight drafts."""
import re
import unicodedata

_DIRECT = re.compile(
    r'https?://|www\.|@\s*[\w-]+\s*[.。]\s*[\w-]+|[\w.+-]@[\w-]+|'
    r'(?:〒\s*\d{3}[- ]?\d{4}|(?:東京都|北海道|(?:京都|大阪)府|[一-龠]{2,3}県)[^。！？\n]{1,30}(?:丁目|番地|[0-9]+[-ー][0-9]+))|'
    r'(?<!\d)(?:\+?\d[\s().‐‑–ー-]*){9,}\d(?!\d)|\d{2,4}[-‐ ]\d{2,4}[-‐ ]\d{3,4}|'
    r'(?:住所|電話番号|本名|暗証番号|パスワード|口座番号)\s*(?:は|が|[:=])|'
    r'\bmy (?:address|phone number|password|real name) is\b|'
    r'-----BEGIN|(?:api[_ -]?key|password|passwd|秘密鍵|APIキー|マイナンバー)\s*[:=は]|'
    r'\bbearer\s+[a-z0-9._~-]{8,}', re.I)


def contact_details(text):
    """Direct contact details, including full-width and zero-width characters."""
    value = unicodedata.normalize('NFKC', text or '')
    return bool(_DIRECT.search(''.join(c for c in value if unicodedata.category(c) != 'Cf')))


_CONTACT = re.compile(
    r'@[\w.-]+|'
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
    return contact_details(value) or bool(_CONTACT.search(value))
