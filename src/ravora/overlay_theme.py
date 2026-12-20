"""1920×1080 Ray broadcast overlay theme: layout geometry, palette, typography, and motion."""
from dataclasses import dataclass

SIZE = (1920, 1080)

# Avatar region: x=0..880 (45.8%), Ray centered around x=460 with clean breathing room.
AVATAR_X = -80
AVATAR_Y = 90
DESK_X = 880

# Single right-side frosted-glass main board.
BOARD_X = 912
BOARD_Y = 104
BOARD_W = 944
BOARD_H = 588
BOARD_RADIUS = 16
BOARD_BLUR_RADIUS = 22

# Transient bottom-right floating comment card (visible only when a viewer/host is active).
CHAT_X = 1236
CHAT_Y = 714
CHAT_W = 620
CHAT_H = 144
CHAT_RADIUS = 14

# Bottom-edge scrim and borderless subtitle area (lower center-left).
SUBTITLE_H = 240
SUBTITLE_TOP = SIZE[1] - SUBTITLE_H  # 840
SUBTITLE_CENTER_X = 900
CAPTION_WIDTH = 1440
CAPTION_PROFILES = ((34, 2), (30, 2))

# Subtle top-bar typography baseline and scrim.
HEADER_Y = 44
HEADER_LEFT = 56
HEADER_RIGHT = 1864
HEADER_SCRIM_H = 84

# Minimal voice / thinking indicator region (bottom-right, aligned with GPU kernel).
METER_X = 1768
METER_Y = 996
METER_W = 96
METER_H = 48

# Typography paths.
NOTO_SANS_REGULAR = '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'
NOTO_SANS_BOLD = '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'
NOTO_SERIF_REGULAR = '/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc'
NOTO_SERIF_BOLD = '/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc'

# Desaturated evening study / late-night cafe palette.
CREAM = '#F3EEE7'
SUBTITLE_INK = '#F6F2EB'
MUTED = '#C4BBB0'
DIM = '#8E857B'
AMBER = '#D6A66C'
BLUE = '#8BAFC2'
SAGE = '#86B3A6'
COPPER = '#9E744D'
LIVE_DOT = '#C96A55'

# Tier rank badges: (fill, ink)
RANK_STYLE = {
    'S': ('#C9A25B', '#1A150E'),
    'A': ('#B86556', '#F7F1EC'),
    'B': ('#5C968E', '#0F1A18'),
    'C': ('#5E7899', '#F2F5FA'),
    'F': ('#6F6373', '#EFEBF0'),
}

TIER_LABEL_COLOR = {
    '異議あり': '#CF7361',
    '再評価': '#CF7361',
    '持ち込み': '#D6A66C',
    '判定': '#DFB87E',
    '表が完成': '#DFB87E',
    '据え置き': '#8BAFC2',
}

JUDGE_LABEL_COLOR = {
    '控訴審': '#CE7C5C',
    '逆転判決': '#D6AE68',
    '控訴棄却': '#A8949E',
    '相談受付中': '#6EA89D',
    '視聴者の相談': '#D6A66C',
    '本日の相談': '#CDB89F',
}

# Verdict ink stamps: (border/ink, text_color, bg_rgba)
VERDICT_STYLE = {
    '有罪': ('#C45A50', '#E67B71', (42, 20, 20, 220)),
    '無罪': ('#539C8B', '#7AC2B1', (18, 36, 33, 220)),
    'ギリセーフ': ('#C79950', '#E3B974', (40, 31, 18, 220)),
    '却下': ('#7E8799', '#A8B0C2', (26, 29, 38, 220)),
}


@dataclass(frozen=True)
class OverlayTheme:
    # Geometry
    size: tuple[int, int] = SIZE
    avatar_x: int = AVATAR_X
    avatar_y: int = AVATAR_Y
    desk_x: int = DESK_X
    board_x: int = BOARD_X
    board_y: int = BOARD_Y
    board_w: int = BOARD_W
    board_h: int = BOARD_H
    board_radius: int = BOARD_RADIUS
    board_blur_radius: int = BOARD_BLUR_RADIUS
    chat_x: int = CHAT_X
    chat_y: int = CHAT_Y
    chat_w: int = CHAT_W
    chat_h: int = CHAT_H
    chat_radius: int = CHAT_RADIUS
    subtitle_h: int = SUBTITLE_H
    subtitle_center_x: int = SUBTITLE_CENTER_X
    caption_width: int = CAPTION_WIDTH
    header_y: int = HEADER_Y
    header_left: int = HEADER_LEFT
    header_right: int = HEADER_RIGHT
    header_scrim_h: int = HEADER_SCRIM_H
    meter_x: int = METER_X
    meter_y: int = METER_Y
    meter_w: int = METER_W
    meter_h: int = METER_H

    # Glass surfaces
    board_tint_rgba: tuple[int, int, int, int] = (24, 20, 19, 174)
    board_top_sheen: tuple[int, int, int, int] = (246, 236, 222, 42)
    board_edge: tuple[int, int, int, int] = (246, 236, 222, 22)
    board_shadow: tuple[int, int, int, int] = (8, 6, 5, 96)
    chat_tint_rgba: tuple[int, int, int, int] = (28, 24, 22, 186)
    scrim_rgb: tuple[int, int, int] = (12, 10, 9)
    subtitle_scrim_alpha: int = 198
    header_scrim_alpha: int = 76
    hairline_rgba: tuple[int, int, int, int] = (246, 236, 222, 26)
    subtle_fill_rgba: tuple[int, int, int, int] = (246, 236, 222, 14)

    # Colors
    cream: str = CREAM
    subtitle_ink: str = SUBTITLE_INK
    muted: str = MUTED
    dim: str = DIM
    amber: str = AMBER
    blue: str = BLUE
    sage: str = SAGE
    copper: str = COPPER
    live_dot: str = LIVE_DOT

    # Typography options
    headline_serif: bool = False
    stamp_serif: bool = True

    # Deterministic 30fps animation frame counts
    comment_fade_in_frames: int = 9
    comment_slide_in_px: int = 10
    comment_linger_frames: int = 45
    comment_fade_out_frames: int = 12
    comment_slide_out_px: int = 8
    stamp_frames: int = 10
    board_transition_frames: int = 8
    board_slide_px: int = 6

    # Background & debug flags
    background_image: str = ''
    background_dim: float = 0.42
    background_blur: float = 0.0
    backlight_strength: float = 1.0
    debug_mood: bool = False


DEFAULT_THEME = OverlayTheme()
