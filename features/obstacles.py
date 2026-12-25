"""① 障害物・得点。共通版では最初の2組だけをテストに使う。"""

ENTRY_TIME = 2.1  # 秒
BALLOON_WAVES = (2,)  # 気球を付ける編隊番号。先頭を1とする。
WARNING_TIME = 1.35  # 落雷の予告時間（秒）
STRIKE_TIME = 0.2  # 雷の持続時間（秒）
BURN_POINTS = 0
CATCH_BONUS = 0


def should_spawn(now: float, meet_time: float) -> bool | None:
    """経過秒と遭遇予定秒を受け取る。出現させるならTrue、待つならFalse。"""
    return None  # 共通テスト用。実装後は常にboolを返す。


def pass_result(gap: float) -> tuple[str, int] | None:
    """最短の隙間（m）を受け取り、接触・極限回避・回避のいずれかと点数を返す。"""
    return None  # 共通テスト用。実装後は結果と基本点の組を返す。


def combo_points(base: int, combo: int) -> int:
    """基本点と今回を含む連続成功数を受け取り、獲得点を返す。"""
    return 0
