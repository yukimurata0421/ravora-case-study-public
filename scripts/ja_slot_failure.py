"""日本語19時枠の失敗通知。生ログ、視聴者情報、外部サービスの応答は転送しない。"""

from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import re
import subprocess
import sys

from ravora.discord_notify import notify

TITLES = {
    'ray-twitch-slot@19.service': '本枠',
    'ray-twitch-boot@19.service': '起動後の復旧',
    'ray-twitch-fresh@19.service': '再開処理',
}
SUMMARY = {
    'JA_OUTPUT_CLOSED': '予定より早く送出が終了しました。',
    'JA_OUTPUT_FAILED': '送出器が異常終了しました。',
    'JA_OUTPUT_STALLED': '送出パケットの増加が100秒以上止まりました。',
    'PUBLISH_RECOVERY_EXHAUSTED': '送出器の再接続期限を超えました。',
    'TWITCH_SCHEDULE_FAILED': '番組処理でエラーが発生しました。',
    'JA_FAILED_CHILD_CLEANUP_TIMEOUT': '失敗後に処理が残ったため、対象プロセスを終了しました。',
}


def reason(unit, invocation):
    if not re.fullmatch('[0-9a-f]{32}', invocation):
        return ''
    try:
        result = subprocess.run(
            [
                'journalctl',
                '--user',
                '-b',
                '-o',
                'cat',
                '--quiet',
                '--no-pager',
                '_SYSTEMD_USER_UNIT=' + unit,
                '_SYSTEMD_INVOCATION_ID=' + invocation,
                '--grep=^(' + '|'.join(SUMMARY) + ')$',
                '--lines=8',
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        records = result.stdout.splitlines() if not result.returncode else []
    except (OSError, subprocess.SubprocessError):
        return ''
    return ' '.join(s for code, s in SUMMARY.items() if code in records)


def main(unit):
    if unit not in TITLES or os.environ.get('MONITOR_UNIT', unit) != unit:
        return 2
    detail = reason(unit, os.environ.get('MONITOR_INVOCATION_ID', ''))
    when = datetime.now(timezone(timedelta(hours=9))).strftime('%m月%d日 %H時%M分%S秒')
    text = f'RAY 日本語19時枠の{TITLES[unit]}が異常終了しました（{when} JST）。'
    if detail:
        text += '\n' + detail
    text += '\n自動復旧の成否と配信先の再生状態を確認してください。'
    ok = notify(text)
    print('JA_FAILURE_NOTICE_ACCEPTED' if ok else 'JA_FAILURE_NOTICE_UNCONFIRMED', flush=True)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
