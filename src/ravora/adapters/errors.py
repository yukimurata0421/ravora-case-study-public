"""外部サービスの例外型。実装の読み込み、接続、認証は行わない。"""


class ProviderError(RuntimeError):
    """Only a stable code/status is exposed, never provider bodies or credentials."""


class EdgeError(RuntimeError):
    """音声クライアントが返す固定コード。"""
