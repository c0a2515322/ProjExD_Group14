"""④ 回収判定。共通版は簡易回収を使う。距離はm、速度はm/s。"""

CAPTURE_X = 7.0
CAPTURE_Z = 4.6
CAPTURE_SPEED = 6.0
SLIDE_LIMIT = 10.0


def hits_tower(dx: float, z: float, height: float) -> bool:
    """タワーからの横の差、奥行き、箸からの高さを受け取り、接触したか返す。"""
    return False


def capture_conditions(x: float, z: float, vy: float) -> tuple[bool, bool, bool]:
    """位置と上向きを正とする鉛直速度から、左右・奥行き・降下速度の合否を返す。"""
    return False, False, False


def miss_reason(
    within_x: bool, within_z: bool, safe_speed: bool, slide: float = 0.0
) -> str | None:
    """3条件と水平速度を受け取り、成功時は空文字、失敗時は理由を返す。"""
    return None  # 共通版の簡易回収を使う。実装後は常に文字列を返す。
