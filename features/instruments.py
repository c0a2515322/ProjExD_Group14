"""⑤ 計器・スタビライザー。共通版は箸との高低差と符号付きの鉛直速度だけを示す。"""


def altitude(height: float, ground: float) -> float | None:
    """箸を基準にした機体と地面の高さを受け取り、対地高度（m）を返す。"""
    return None  # 共通版の表示を使う。実装後は数値を返す。


def speed_reading(vy: float, landing: bool, limit: float = 6.0) -> tuple[str, str]:
    """鉛直速度、降下中か、回収速度の上限から、見出しと表示文字列を返す。"""
    return "鉛直速度", str(int(vy))


def target_tilt(speed: float) -> float:
    """横方向の移動速度（m/s）に応じた機体の目標角度を度単位で返す。"""
    return 0.0
