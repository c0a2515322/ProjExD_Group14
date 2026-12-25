"""③ 雲。共通版の雲は背景用で、機体の手前を通過しない。"""

CUMULUS_M = 3000.0
CIRRUS_M = 7000.0
LAYERS = ((CIRRUS_M, 800.0), (CUMULUS_M, 400.0))  # 中心と厚さの目安（m）


def layer_heights() -> tuple[float, float]:
    """描画用の高さを低層、高層の順でkm単位で返す。"""
    return 3.0, 7.0


def update_drift(drift: float, dt: float, phase: str) -> float:
    """飛行段階に応じ、雲の描画に追加する累積秒数を返す。"""
    return drift


def camera_height(altitude: float, elevation: float, offset: float) -> float:
    """対地高度、発射場の標高、視点のずれからカメラの海抜（m）を返す。"""
    return altitude


def cloud_pass(altitude: float) -> float | None:
    """機体の海抜（m）を受け取り、雲の中での相対位置か、雲の外ならNoneを返す。"""
    return None
