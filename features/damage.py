"""② 耐久度・爆発。共通版では接触しても耐久度は変わらない。"""

CONTACT_DAMAGE = {
    "鳥": 5,
    "パイロットペンギン": 5,
    "アザラシ": 10,
    "ドローン": 10,
    "宇宙ゴミ": 10,
    "航空機": 15,
    "UFO": 15,
    "隕石": 20,
    "落雷": 20,
}
REPAIR = 0
IMMUNITY_SECONDS = 0.0
NOTICE_SECONDS = 1.15  # 被弾表示の秒数


def can_take_hit(durability: int, now: float, immune_until: float) -> bool:
    """残りの耐久度と時刻（秒）を受け取り、新しい被弾を受け付けるか返す。"""
    return False


def damage_taken(durability: int, damage: int) -> int:
    """現在の耐久度と接触の強さから、今回差し引く量を返す。"""
    return 0


def repair(durability: int) -> int:
    """気球を取った後の耐久度を返す。"""
    return durability


def released_fuel(fill: float, rupture: float, broke_in_air: bool) -> float:
    """残量、タンク破損率、空中分解の有無から、地上で燃える量を0〜1で返す。"""
    return 0.0
