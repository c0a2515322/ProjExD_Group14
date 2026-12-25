"""ロケット箸つかみの共通処理。物理演算、3D描画、音声、画面と入力を扱う。"""

from __future__ import annotations

import argparse
import ctypes as ct
import ctypes.util
import json
import math
import os
import random
import sys
import tempfile
import zlib
from abc import ABC, abstractmethod
from array import array
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pygame as pg

from features import clouds as cloud_rules
from features import damage as damage_rules
from features import instruments as instrument_rules
from features import landing as landing_rules
from features import obstacles as obstacle_rules

if TYPE_CHECKING:
    from main import Game, HomeFlight, SideGame, World

# region 共通設定と素材の場所

ROOT_DIR = Path(__file__).resolve().parent
FIG_DIR = ROOT_DIR / "fig"
SOUND_DIR = ROOT_DIR / "sound"

INK = (232, 238, 237)
SOFT = (174, 192, 196)
MINT = (151, 234, 196)
AMBER = (244, 191, 122)
RED = (253, 155, 137)
BASE_SIZE = (1080, 640)


# 目標や操作に関わる情報を画面の縁へ寄せ、機体周辺のスペースを空ける。
AQUA = (239, 243, 246)
PINK = (255, 111, 91)
YELLOW = (255, 190, 97)


SIZE = (1200, 711)
STEP = 1.0 / 120


WHITE = (255, 255, 255)
SILVER = (196, 202, 211)
SMOKE_WHITE = (225, 229, 234)
JET_BLACK = (6, 8, 10)
EMBER = (255, 132, 63)
CAUTION = (255, 190, 97)
DANGER = (255, 111, 91)
CONFIRM = (137, 227, 195)


TAU = math.tau
DEFAULT_YAW = 0.34
DEFAULT_PITCH = 0.16
FOV = math.radians(36)


# 2024年の第5回飛行試験を参考にしたゲーム内の近似モデル。
# 軌道と衝突判定は従来の単位を保ち、描画時にだけ発射場に合わせて縮尺を変える。
HULL_SCALE = 0.055
RADIUS_M = 4.5
SKIRT_Y = -60.2
ENGINE_Y = -62.0
RING_Y = 6.65
JOINT_Y = 8.8
SHIP_HEIGHT = 50.0
PAD_TOP = -2.98
SHIP_ROTATION = -148.0
FIN_AZIMUTHS = (45, 135, 225, 315)
FIN_BASE_Y = RING_Y - 3.13
FIN_PIVOT_Y = 2.55
GAS_LIFETIME = 0.41  # 噴出してから白いガスが消えるまでの秒数
GAS_RADIUS = 4.77
GAS_PORTS = ((-3.95, 1.0), (-55.3, -0.65))  # 噴口の高さ、上側を1とした相対噴射量


EARTH_RADIUS_M = 6_371_000.0
# 種子島南東部。カメラの位置は発射場を原点とした東・上・南方向の距離で扱う。
SITE_LATITUDE = 30.4018
SITE_LONGITUDE = 130.9774

# endregion


# region 機体の状態、飛行経路と燃料の計算


class Quality(Enum):
    """3Dの解像度だけを調整する。計器とメニューはウィンドウの解像度を保つ。"""

    HIGH = "高"
    LIGHT = "軽"

    def render_size(self, screen: tuple[int, int]) -> tuple[int, int]:
        """軽では3D部分を60%で描く。横幅は画面に収まる範囲で640～1152pxとする。"""
        if self is Quality.HIGH:
            return screen
        width, height = screen
        scale = min(1.0, max(640 / width, min(0.60, 1152 / width)))
        return round(width * scale), max(1, round(height * scale))


def settings_file() -> Path:
    """授業用フォルダの外に、ユーザー単位で最高得点と画質を保管する。"""
    parent = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME")
    root = Path(parent) if parent else Path.home() / ".local" / "state"
    return root / "RocketHashitsukami" / "settings.json"


@dataclass
class PlayerSettings:
    """ディスクに書けない場合でも、ゲーム中は選択した画質と記録を維持する。"""

    path: Path | None = None
    best: int = 0
    quality: Quality = Quality.HIGH

    @classmethod
    def load(cls, path: Path) -> PlayerSettings:
        data = cls(path)
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return data
        if isinstance(values, dict):
            score, mode = values.get("best"), values.get("quality")
            if type(score) is int and 0 <= score <= 999_999_999:
                data.best = score
            # 旧「標準」で遊んでいた人の描画負荷が急に増えないようにする。
            if mode in ("STANDARD", "LIGHT"):
                data.quality = Quality.LIGHT
        return data

    def save(self) -> bool:
        """書き込み完了後に同じフォルダ内で入れ替え、保存途中の中断に備える。"""
        if self.path is None:
            return True
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as f:
                tmp = Path(f.name)
                json.dump({"best": self.best, "quality": self.quality.name}, f)
            tmp.replace(self.path)
            return True
        except OSError:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            return False

    def record(self, score: int) -> bool:
        """記録を更新したときだけファイルを保存する。"""
        if score <= self.best:
            return True
        self.best = score
        return self.save()


class Phase(Enum):
    """発射準備から回収結果までの段階。"""

    READY = auto()
    PAD = auto()  # 操縦者の点火指示を待つ
    COUNTDOWN = auto()  # 自動デモ専用
    ASCENT = auto()
    SEPARATION = auto()
    RETURN = auto()
    DESCENT = auto()
    BREAKUP = auto()
    CAPTURED = auto()
    CRASH = auto()


PRELAUNCH = (Phase.PAD, Phase.COUNTDOWN)


@dataclass
class Rocket:
    """箸の中央を原点とする機体。距離は m、速度は m/s、傾きは度。"""

    x: float = -26.0
    z: float = 21.0
    height: float = 66.0
    vx: float = 0.0
    vz: float = 0.0
    vy: float = 0.0  # 上昇が正
    roll: float = 0.0
    pitch: float = 0.0
    fuel: float = 100.0  # 下段の推進剤満載時を100とする。上段の推進剤とは別に管理。
    durability: int = 100  # 機体の健全性。燃料残量や推進剤の質量とは独立。

    shake_roll: float = 0.0
    shake_pitch: float = 0.0

    def rotate_model(self) -> None:
        """機体本体と地面に落ちる影を同じ角度で描く。"""
        gl_rotate(self.pitch + self.shake_pitch, 1, 0, 0)
        gl_rotate(-self.roll - self.shake_roll, 0, 0, 1)

    def orient(self, local: pg.Vector3) -> pg.Vector3:
        """機体の描画と同じ順序でロールとピッチを適用する。"""
        return local.rotate_z(-self.roll - self.shake_roll).rotate_x(
            self.pitch + self.shake_pitch
        )

    @property
    def broken(self) -> bool:
        """操縦とエンジンの制御系が両方失われたかを返す。"""
        return self.durability <= 0

    @property
    def can_fire(self) -> bool:
        """燃料があっても機体破損後は逆噴射できない。"""
        return self.fuel > 0 and not self.broken

    def use_fuel(self, amount: float) -> float:
        """タンクの残量を下限0まで減らし、実際に使った量を返す。"""
        before = self.fuel
        self.fuel = max(0.0, before - max(0.0, amount))
        if self.fuel < 1e-9:
            self.fuel = 0.0
        return before - self.fuel

    def available_burn(self) -> float:
        """残量で全力逆噴射できる物理秒数を返す。出力が低いときは比例して長く使える。"""
        if not self.can_fire:
            return 0.0
        return math.log1p(self.fuel / DRY_MASS) * EXHAUST_SPEED / APPROACH_THRUST

    def burn_duration(self, dt: float, power: float) -> float:
        """指定の出力を保てる実際の秒数。燃料が途中で尽きたらその瞬間で区切る。"""
        if not self.can_fire or power <= 0:
            return 0.0
        return min(dt, self.available_burn() / power)

    def burn_engines(self, seconds: float) -> None:
        """全力換算の燃焼時間からロケット方程式で消費量を求める。慣性飛行では使わない。"""
        if seconds > 0 and self.can_fire:
            delta_v = APPROACH_THRUST * seconds
            fraction = -math.expm1(-delta_v / EXHAUST_SPEED)
            self.use_fuel((DRY_MASS + self.fuel) * fraction)

    @property
    def fuel_text(self) -> str:
        """帰還時は小数1桁まで示し、空のときだけ0%とする。"""
        if self.fuel <= 0.0:
            return "0%"
        if self.fuel < 0.05:
            return "<0.1%"
        if self.fuel >= 100.0:
            return "100%"
        return f"{min(self.fuel, 99.9):.1f}%"

    @property
    def fuel_color(self) -> tuple:
        """回収に必要な残量に近づいたら、燃料表示の色で警告する。"""
        if self.fuel <= CRITICAL_FUEL:
            return PINK
        return YELLOW if self.fuel <= LANDING_RESERVE else AQUA


@dataclass(slots=True)
class Controls:
    """カメラから見て右と奥が正。各方向の入力は -1、0、1。"""

    side: float = 0.0
    forward: float = 0.0
    thrust: bool = False


MOVE_SPEED = 34.0


def capture_conditions(rocket: Rocket) -> tuple[bool, bool, bool]:
    """左右、奥行き、降下速度の順に、各回収条件を満たすかを返す。"""
    return landing_rules.capture_conditions(rocket.x, rocket.z, rocket.vy)


# 機体の外板に与えるゲーム上の損傷。重い相手ほど大きく、飛行モード間で共有する。
CONTACT_DAMAGE = damage_rules.CONTACT_DAMAGE


@dataclass(frozen=True, slots=True)
class Contact:
    """①から②に渡す一度の接触。物体の種類から耐久度の減少量を求める。"""

    kind: str

    @property
    def damage(self) -> int:
        """障害物に設定されたダメージを返す。"""
        return CONTACT_DAMAGE[self.kind]


RESULTS = (Phase.CAPTURED, Phase.CRASH)


LAUNCH_PHASES = (*PRELAUNCH, Phase.ASCENT, Phase.SEPARATION, Phase.RETURN)


LAUNCH_X, LAUNCH_Z = -63.0, -15.0
COUNTDOWN_SECONDS = 2.4
COUNTDOWN_BEAT = COUNTDOWN_SECONDS / 3
DELUGE_LEAD = 1.03  # 点火の何秒前に放水を始めるか
TOWER_X = -29.0
UNIT = 0.125
LAUNCH_HEIGHT = -10.5
GROUND_HEIGHT = -32.0
SEPARATION_ALTITUDE = 70_000.0
DESCENT_START = 152.0
HANDOFF_DESCENT_SPEED = 4.8
GRAVITY = 9.80665
APPROACH_THRUST = 31.4
# ゲーム内のブースターの設定値。実機の燃料計測値ではない。
# 質量の単位は「満載した推進剤の1%」。機体本体は消費せず、上段は別タンクを使う。
STAGING_FUEL = 12.0
DRY_MASS = 8.0
EXHAUST_SPEED = 3300.0  # m/s。逆噴射時の有効排気速度
LANDING_RESERVE = 2.0
CRITICAL_FUEL = 1.0
APOGEE_GAIN = 8_500.0
SEPARATION_SPEED = math.sqrt(2 * GRAVITY * APOGEE_GAIN)
ASCENT_NET_ACCELERATION = 17.0
CLIMB_HEIGHT = GROUND_HEIGHT + SEPARATION_ALTITUDE - LAUNCH_HEIGHT
ASCENT_BURN_TIME = math.sqrt(
    (2 * CLIMB_HEIGHT + SEPARATION_SPEED**2 / GRAVITY)
    / (ASCENT_NET_ACCELERATION + ASCENT_NET_ACCELERATION**2 / GRAVITY)
)
ASCENT_BURN_SPEED = ASCENT_BURN_TIME * ASCENT_NET_ACCELERATION
ASCENT_COAST_TIME = (ASCENT_BURN_SPEED - SEPARATION_SPEED) / GRAVITY
ASCENT_END = ASCENT_BURN_TIME + ASCENT_COAST_TIME
ASCENT_FLOW = (100.0 - STAGING_FUEL) / ASCENT_BURN_TIME
SEPARATION_END = ASCENT_END + SEPARATION_SPEED / GRAVITY
APOGEE_HEIGHT = GROUND_HEIGHT + SEPARATION_ALTITUDE + APOGEE_GAIN
ASCENT_MAX_RATE = 17.0
RETURN_MAX_RATE = 8.0
RETURN_HEIGHT_STEP = 10.0
BALLISTIC_COEFFICIENT = 1_500.0  # 機体質量 / (抗力係数 × 面積) のゲーム用近似値（kg/m²）

# U.S. Standard Atmosphere 1976 の幾何高度 0–80 km の密度 (kg/m³)。
# 表I（Geometric Altitude, Metric Units）https://ntrs.nasa.gov/api/citations/19770009539/downloads/19770009539.pdf#page=82
LOG_DENSITY = tuple(
    math.log(value)
    for value in (
        1.225,
        0.4135,
        0.08891,
        0.01841,
        0.003996,
        0.001027,
        0.0003097,
        0.00008283,
        0.00001846,
    )
)


LANDING_SPEED = 3.8


DECK = -3.98
PAD_ELEVATION = 17.6
SEA_LEVEL = DECK - PAD_ELEVATION * UNIT
# 位置の原点はアーム。機体中心の座標から、ノズルが地面に届く高さを逆算する。
GROUND_CONTACT = (DECK - ENGINE_Y * HULL_SCALE) / UNIT
BASE_X = TOWER_X * UNIT
PAD_X, PAD_Z = BASE_X - 2.18, -0.57


# 発射台の横で上下するキャリッジと、タワーの固定部分の寸法。
TOWER_HALF = 0.524
TOWER_STEP = 0.856
TOWER_START = DECK + 0.44
TOWER_ROOF = TOWER_START + 9 * TOWER_STEP
SUPPLY_Y = PAD_TOP + (JOINT_Y - SKIRT_Y + 1.1) * HULL_SCALE
ARM_LENGTH = 3.98
PIVOT = 0.79


TOWER_BAYS = ((0, 2), (2, 4), (4, 6), (6, 9))


def clamp(value: float, low: float, high: float) -> float:
    """値を指定範囲に収める。"""
    return min(max(value, low), high)


def smooth(value: float) -> float:
    """0から1へ滑らかに変化する補間値を返す。"""
    t = clamp(value, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def air_density(height: float) -> float:
    """密度表の対数を補間し、アーム基準の高さでの空気密度を返す。"""
    band = clamp((height - GROUND_HEIGHT) / 10_000, 0.0, len(LOG_DENSITY) - 1)
    lower = min(int(band), len(LOG_DENSITY) - 2)
    fraction = band - lower
    return math.exp(LOG_DENSITY[lower] * (1 - fraction) + LOG_DENSITY[lower + 1] * fraction)


def drag_factor(height: float) -> float:
    """速度の二乗に掛ける係数（空気密度 / 弾道係数の2倍）。"""
    return air_density(height) / (2 * BALLISTIC_COEFFICIENT)


def downward_speed_squared(
    speed_squared: float, height: float, next_height: float, thrust: float
) -> float:
    """高度区間の平均密度を用いて、下向きの速さの二乗を積分する。"""
    coefficient = drag_factor(0.5 * (height + next_height))
    exponent = 2 * coefficient * (next_height - height)
    # 速さの二乗を q とすると、下向きの飛行では dq/dh = 2 (推力 - 重力 + 係数 × q)。
    return max(
        0.0,
        speed_squared + math.expm1(exponent) * (speed_squared + (thrust - GRAVITY) / coefficient),
    )


def plan_return() -> tuple[list[float], list[tuple[float, float]], float]:
    """落下経路を、手動回収地点まで速度を落とせる最後の点で逆噴射へつなぐ。"""
    count = math.ceil((APOGEE_HEIGHT - DESCENT_START) / RETURN_HEIGHT_STEP)
    step = (APOGEE_HEIGHT - DESCENT_START) / count
    heights = [DESCENT_START + i * step for i in range(count)] + [APOGEE_HEIGHT]
    coast = [0.0] * len(heights)
    for i in range(count - 1, -1, -1):
        coast[i] = downward_speed_squared(coast[i + 1], heights[i + 1], heights[i], 0.0)

    # 手動回収の入口から逆算し、必要な逆噴射を実際の落下速度と交差させる。
    brake = [HANDOFF_DESCENT_SPEED**2]
    for i in range(1, len(heights)):
        brake.append(
            downward_speed_squared(brake[-1], heights[i - 1], heights[i], APPROACH_THRUST)
        )
        if brake[i] >= coast[i]:
            break
    low = len(brake) - 2
    high = low + 1
    excess = coast[low] - brake[low]
    fraction = excess / (excess + brake[high] - coast[high])
    ignition_height = heights[low] + fraction * (heights[high] - heights[low])
    ignition_speed = -math.sqrt(coast[low] + fraction * (coast[high] - coast[low]))

    path = [
        (heights[i], -math.sqrt(coast[i]))
        for i in range(count, low, -1)
        if heights[i] > ignition_height
    ]
    ignition_index = len(path)
    path.append((ignition_height, ignition_speed))
    path.extend((heights[i], -math.sqrt(brake[i])) for i in range(low, -1, -1))
    times = [0.0]
    for (higher, vy_high), (lower, vy_low) in pairwise(path):
        times.append(times[-1] + 2 * (lower - higher) / (vy_high + vy_low))
    return times, path, times[ignition_index]


RETURN_TIMES, RETURN_PATH, RETURN_BURN_DELAY = plan_return()
RETURN_BURN_START = SEPARATION_END + RETURN_BURN_DELAY
RETURN_END = SEPARATION_END + RETURN_TIMES[-1]


def flight_clock_rate(height: float, flight_time: float = SEPARATION_END) -> float:
    """分離前に上昇用の早送りを緩め、帰還は地上付近で等速に戻す。"""
    climb = 1 - smooth((flight_time - (ASCENT_END - 22)) / 22)
    ascent_rate = 1 + (ASCENT_MAX_RATE - 1) * smooth((height - 245) / 1850)
    return_rate = 1 + (RETURN_MAX_RATE - 1) * smooth((height - 750) / 6500)
    return return_rate + climb * (ascent_rate - return_rate)


def sample_flight(t: float) -> tuple[Phase, float, float, bool]:
    """同じ飛行時計から、現在の段階、高さ、縦速度、噴射の有無を返す。"""
    if t < ASCENT_BURN_TIME:
        delta = 0.5 * ASCENT_NET_ACCELERATION * t * t
        return Phase.ASCENT, LAUNCH_HEIGHT + delta, ASCENT_NET_ACCELERATION * t, True
    if t < ASCENT_END:
        coast = t - ASCENT_BURN_TIME
        delta = 0.5 * ASCENT_NET_ACCELERATION * ASCENT_BURN_TIME**2
        delta += ASCENT_BURN_SPEED * coast - 0.5 * GRAVITY * coast * coast
        return Phase.ASCENT, LAUNCH_HEIGHT + delta, ASCENT_BURN_SPEED - GRAVITY * coast, False
    if t < SEPARATION_END:
        coast = t - ASCENT_END
        height = (
            GROUND_HEIGHT
            + SEPARATION_ALTITUDE
            + SEPARATION_SPEED * coast
            - 0.5 * GRAVITY * coast * coast
        )
        return Phase.SEPARATION, height, SEPARATION_SPEED - GRAVITY * coast, False
    if t >= RETURN_END:
        return Phase.DESCENT, DESCENT_START, -HANDOFF_DESCENT_SPEED, False
    elapsed = t - SEPARATION_END
    index = min(bisect_right(RETURN_TIMES, elapsed) - 1, len(RETURN_PATH) - 2)
    height, vy = RETURN_PATH[index]
    duration = RETURN_TIMES[index + 1] - RETURN_TIMES[index]
    dt = elapsed - RETURN_TIMES[index]
    acceleration = (RETURN_PATH[index + 1][1] - vy) / duration
    return (
        Phase.RETURN,
        height + vy * dt + 0.5 * acceleration * dt * dt,
        vy + acceleration * dt,
        t >= RETURN_BURN_START,
    )


def advance_vertical(height: float, vy: float, dt: float, thrust: float) -> tuple[float, float]:
    """中点の空気抵抗を用いて手動回収時の高さと速度を更新する。"""
    base_acceleration = thrust - GRAVITY
    acceleration = base_acceleration - drag_factor(height) * vy * abs(vy)
    mid_vy = vy + 0.5 * dt * acceleration
    mid_height = height + 0.5 * dt * vy
    acceleration = base_acceleration - drag_factor(mid_height) * mid_vy * abs(mid_vy)
    return height + vy * dt + 0.5 * acceleration * dt * dt, vy + acceleration * dt


def advance_approach(
    height: float, vy: float, dt: float, burn: float, power: float = 1.0
) -> tuple[float, float]:
    """燃料が途中で尽きるとき、噴射中と停止後をそれぞれ積分する。"""
    if burn > 0:
        height, vy = advance_vertical(height, vy, burn, APPROACH_THRUST * power)
    return advance_vertical(height, vy, dt - burn, 0.0) if burn < dt else (height, vy)


def manual_throttle(rocket: Rocket) -> float:
    """Space を押している間、残りの距離に合わせて逆噴射の出力を決める。"""
    speed = max(0.0, -rocket.vy)
    if speed < LANDING_SPEED:
        return 0.0
    # 減速すると抗力も弱くなる。braking_distance と同じ式を推力について解く。
    k = drag_factor(rocket.height)
    distance = max(0.05, rocket.height)
    slowdown = k * (speed**2 - LANDING_SPEED**2) / math.expm1(2 * k * distance)
    thrust = GRAVITY + slowdown - k * LANDING_SPEED**2
    return clamp(thrust / APPROACH_THRUST, 0.0, 1.0)


def time_at_height(height: float) -> float:
    """自動帰還中に指定した高さを通る時刻を、降下経路から求める。"""
    low, high = SEPARATION_END, RETURN_END
    for _ in range(34):
        mid = (low + high) / 2
        if sample_flight(mid)[1] > height:
            low = mid
        else:
            high = mid
    return (low + high) / 2


# プレイヤーが見る秒数。45秒には分離後の慣性上昇を含む。
ASCENT_SECONDS = 15.0
FREE_RETURN_SECONDS = 45.0
APPROACH_LEAD = 10.0
APPROACH_AT = ASCENT_SECONDS + FREE_RETURN_SECONDS - APPROACH_LEAD
CAMERA_TURN_SECONDS = 1.65
APPROACH_YAW = math.radians(32.0)
COAST_SECONDS = 5.2
COAST_RATE = (SEPARATION_END - ASCENT_END) / COAST_SECONDS

# 降下中は常に手動で逆噴射できる。アーム上空では着地用の出力制御に切り替える。
FINAL_BURN_HEIGHT = 1_200.0
MANUAL_START_TIME = time_at_height(FINAL_BURN_HEIGHT)


def unpowered_approach_seconds() -> float:
    """最後の区間をゲームと同じ刻みで一度だけ試算し、箸に届くまでの秒数を返す。"""
    _, height, vy, _ = sample_flight(MANUAL_START_TIME)
    elapsed = 0.0
    while True:
        next_height, vy = advance_vertical(height, vy, STEP, 0.0)
        if next_height <= 0:
            # 最後の1フレームは、アームを横切る瞬間までの時間だけを数える。
            return elapsed + STEP * height / (height - next_height)
        height = next_height
        elapsed += STEP


FALL_TO_MANUAL_SECONDS = FREE_RETURN_SECONDS - COAST_SECONDS - unpowered_approach_seconds()


def ramp_integral(t: float, center: float, width: float) -> float:
    """倍率を0から1に滑らかに変える曲線 smooth の積分値を秒単位で返す。"""
    offset = t - center
    if offset >= width / 2:
        return offset
    x = max(0.0, 0.5 + offset / width)
    return width * x**3 * (1.0 - 0.5 * x)


def side_flight_time(elapsed: float) -> float:
    """発射からの実時間を物理計算の時刻に変換する。高度・重力・抗力は変えない。"""
    # 物理ステップの加算誤差で分離が1フレーム遅れるのを防ぐ。
    elapsed = round(elapsed, 9)
    if elapsed < ASCENT_SECONDS:
        # 発射直後は等速。倍率の積分がちょうど分離時刻になるようにピークを決める。
        # 刻みを早め始めるのは発射直後の揺れが落ち着いてから。海岸が一瞬で
        # 飛び去らないよう、緩やかな増減速で分離前の時間倍率を均す。
        rise, settle = (2.95, 9.65), (10.4, ASCENT_SECONDS)
        up, down = sum(rise) / 2, sum(settle) / 2
        peak = (ASCENT_END - up - COAST_RATE * (ASCENT_SECONDS - down)) / (down - up)
        return (
            elapsed
            + (peak - 1) * ramp_integral(elapsed, up, rise[1] - rise[0])
            + (COAST_RATE - peak) * ramp_integral(elapsed, down, settle[1] - settle[0])
        )
    apogee = ASCENT_SECONDS + COAST_SECONDS
    if elapsed < apogee:
        return ASCENT_END + COAST_RATE * (elapsed - ASCENT_SECONDS)

    # 手動操作の境界をまたぐフレームでも、等速に戻った時計をそのまま進める。
    fall = elapsed - apogee
    center = (MANUAL_START_TIME - SEPARATION_END - FALL_TO_MANUAL_SECONDS) / (COAST_RATE - 1)
    return (
        SEPARATION_END + COAST_RATE * fall - (COAST_RATE - 1) * ramp_integral(fall, center, 7.0)
    )


# 高度から無噴射時のコース進行度を引く。位置や速度はこの表から上書きしない。
APOGEE_AT = ASCENT_SECONDS + COAST_SECONDS
FALL_SAMPLE_HZ = 60
FALL_DEPTHS = tuple(
    APOGEE_HEIGHT - sample_flight(side_flight_time(APOGEE_AT + i / FALL_SAMPLE_HZ))[1]
    for i in range(math.ceil(FALL_TO_MANUAL_SECONDS * FALL_SAMPLE_HZ) + 1)
)


def fall_progress(height: float) -> float:
    """飛来物の動きとカメラの切替を機体の降下に同期させる。"""
    depth = clamp(APOGEE_HEIGHT - height, 0.0, FALL_DEPTHS[-1])
    i = min(bisect_right(FALL_DEPTHS, depth) - 1, len(FALL_DEPTHS) - 2)
    fraction = (depth - FALL_DEPTHS[i]) / (FALL_DEPTHS[i + 1] - FALL_DEPTHS[i])
    return (i + fraction) / FALL_SAMPLE_HZ


def freefall_throttle(vy: float) -> float:
    """高速降下中は全力で減速し、低速では再上昇しないように出力を絞る。"""
    return clamp((GRAVITY + 0.65 * (-vy - 18.0)) / APPROACH_THRUST, 0.0, 1.0)


# 描画とゲーム判定で同じノズル幅、出力、広がりを使う。寸法は3D描画の単位。
RETRO_RADIUS = 0.079


def jet_spread(thin_air: float, power: float, bank: int) -> float:
    """上空ほど噴流が広がる。逆噴射では中央の3基だけに絞る。"""
    spread = (0.19 + 0.42 * thin_air) * (0.81 + 0.19 * power)
    return spread * 0.78 if bank == 0 else spread


@dataclass(frozen=True, slots=True)
class EnginePlume:
    """噴流の見た目と、障害物を焼ける高温部の形。"""

    power: float
    thin_air: float
    length: float

    def touches(self, across: float, along: float, radius: float) -> bool:
        """機体座標で表した障害物の円（m）が、ノズル下の高温部に触れるか調べる。"""
        if self.power <= 0.001:
            return False
        depth = ENGINE_Y * HULL_SCALE - along * UNIT
        size = radius * UNIT
        # 光のにじみと、ほぼ透明な最後の1割は判定から外す。
        tip = self.length * 0.90
        if depth < -size or depth > tip + size:
            return False
        distance = clamp(depth, 0.0, tip)
        h = distance / self.length
        spread = jet_spread(self.thin_air, self.power, 0)
        width = RETRO_RADIUS + spread * distance * (0.55 - 0.22 * h)
        width *= 1 - 0.50 * smooth((h - 0.55) / 0.35)
        edge = max(0.0, abs(across) * UNIT - width)
        return math.hypot(edge, depth - distance) <= size


# endregion


# region 視点と座標変換


@dataclass
class Camera:
    """方位、仰角、中心からの距離。"""

    yaw: float = DEFAULT_YAW
    pitch: float = DEFAULT_PITCH
    distance: float = 29.0
    show_hud: bool = True
    cinema: bool = False

    def tracking_yaw(self, height: float, follow: float) -> float:
        """高度が上がるにつれ、海岸線が見える方向へカメラを向ける。"""
        turn = 0.60 * smooth((height - 260) / 5700) - 0.10 * smooth((height - 5_000) / 49_000)
        return self.yaw - follow * turn

    def steering_yaw(self, world: World) -> float:
        """帰還中の自動カメラを含め、画面と操縦の方位をそろえる。"""
        if world.phase != Phase.RETURN:
            return self.yaw
        h = world.rocket.height
        return self.tracking_yaw(h, smooth((h - DESCENT_START) / 1260))


# 発表用のカメラ。各行は開始時刻（秒）、方位、仰角、距離、機体中心からの上下位置。
# 自動操縦とゲーム内の時間倍率は通常デモと共通。飛行経路自体は補間しない。
CINEMA_VIEWS = (
    (0.0, 37, 13, 17.4, 0.12),
    (4.1, 9, 3, 13.5, -0.48),
    (6.4, -20, -20, 17.7, -1.4),
    (9.3, -32, 45, 16.8, -1.2),
    (12.0, -15, -2, 18.3, -1.2),
    (15.1, -19, 11, 17.6, -0.85),
    (18.0, -7, 17, 13.6, -0.27),
    (19.6, -4, 17, 17.2, -0.28),
    (22.6, -15, 15, 9.0, -1.57),
    (26.0, -27, 20, 9.7, -1.57),
    (32.4, 41, 69, 8.0, -1.56),
    (37.0, 22, 21, 9.4, -1.55),
    (40.6, -17, 6, 10.6, -1.55),
    (44.2, -43, 24, 11.9, -1.55),
    (50.7, -23, 77, 13.7, -1.85),
    (56.3, 20, 64, 11.9, -2.35),
    (60.6, 34, 31, 10.9, -2.26),
    (63.1, 24, 11, 11.2, -1.56),
    (65.8, -8, 6, 10.2, -1.40),
)


def cinema_view(
    world: World, playhead: float | None = None
) -> tuple[pg.Vector3, float, float, float]:
    """機体に追従しつつ、発射・分離・回収の構図を時刻に合わせて滑らかにつなぐ。"""
    t = min(world.time if playhead is None else playhead, CINEMA_VIEWS[-1][0])
    a, b = next((a, b) for a, b in pairwise(CINEMA_VIEWS) if t <= b[0])
    blend = smooth((t - a[0]) / (b[0] - a[0]))
    yaw, pitch, distance, offset = (x + (y - x) * blend for x, y in zip(a[1:], b[1:]))
    target = SceneCoordinates.vehicle_center(world)
    target.y += offset
    split = SceneCoordinates.separation_time(world)
    wide = smooth(split / 1.72) * (1 - smooth((split - 2.0) / 2.04))
    target += pg.Vector3(wide * 1.46, wide * 1.04, wide * 0.1)
    return target, math.radians(pitch), math.radians(yaw), distance


class SceneCoordinates:
    """描画と当たり判定に共通する機体の表示位置を求める。"""

    @staticmethod
    def vehicle_y(world: World) -> float:
        """高高度はカメラ用の表示座標へ圧縮し、飛行データはmで保持する。"""
        height = world.rocket.height
        y = SceneCoordinates.display_y(height)
        if world.phase in (Phase.READY, *PRELAUNCH, Phase.ASCENT):
            # スカートを発射台に載せるための表示オフセットは離床後に滑らかに解消する。
            lift = PAD_TOP - SKIRT_Y * HULL_SCALE - LAUNCH_HEIGHT * UNIT
            y += lift * (1 - smooth((height - 180) / 1800))
        return y + SceneCoordinates.suspension(world)

    @staticmethod
    def suspension(world: World) -> float:
        """キャッチ時にアームと機体が一緒に沈む。物理判定用の座標は維持する。"""
        if world.phase != Phase.CAPTURED:
            return 0.0
        return world.recovery.compression(world.elapsed)

    @staticmethod
    def vehicle_center(world: World) -> pg.Vector3:
        """発射の表示位置を台に合わせ、離床後は元の飛行経路へ滑らかに戻す。"""
        c = world.rocket
        p = pg.Vector3(c.x * UNIT, SceneCoordinates.vehicle_y(world), c.z * UNIT)
        if world.phase in (Phase.READY, *PRELAUNCH, Phase.ASCENT):
            offset = pg.Vector3(PAD_X - LAUNCH_X * UNIT, 0, PAD_Z - LAUNCH_Z * UNIT)
            p += offset * (1 - smooth((c.height - 160) / 1160))
        return p

    @staticmethod
    def booster_jet(w: World) -> tuple[pg.Vector3, pg.Vector3]:
        """中央3基の首振り支点から、平均の噴口位置と噴流の単位ベクトルを求める。"""
        r = w.rocket
        down = pg.Vector3(0, -1, 0)
        pivot = SceneCoordinates.vehicle_center(w) + r.orient(down) * (-SKIRT_Y * HULL_SCALE)
        tilt = w.instruments.gimbal
        axis = r.orient(down.rotate_z(-tilt.x).rotate_x(tilt.y))
        return pivot + axis * ((SKIRT_Y - ENGINE_Y) * HULL_SCALE), axis

    @staticmethod
    def display_y(height: float) -> float:
        """アーム上空230mまでは等倍、それより上は見やすい距離へ圧縮する。"""
        if height <= 230:
            return height * UNIT
        return 230 * UNIT + 5.9 * math.log1p((height - 230) * UNIT / 5.9)

    @staticmethod
    def position(x: float, height: float, z: float) -> pg.Vector3:
        """箸基準の位置 (m) を機体と同じ倍率の3D座標に変換する。"""
        return pg.Vector3(x * UNIT, SceneCoordinates.display_y(height), z * UNIT)

    @staticmethod
    def separation_time(world: World) -> float:
        """上段が離れてからの演出時間。帰還へ移っても進行を保つ。"""
        return max(0.0, (world.flight_time - ASCENT_END) / RETURN_MAX_RATE)


# endregion


# region OpenGL の呼び出し


def _library() -> ct.CDLL:
    """OSに付属するOpenGLライブラリを開く。"""
    if sys.platform == "win32":
        return ct.WinDLL("opengl32.dll")
    if sys.platform == "darwin":
        return ct.CDLL("/System/Library/Frameworks/OpenGL.framework/OpenGL")
    return ct.CDLL(ctypes.util.find_library("GL") or "libGL.so.1")


_gl_library = _library()
U, GLint, F, D, P = ct.c_uint, ct.c_int, ct.c_float, ct.c_double, ct.c_void_p
GL_TEXTURE, GL_BLEND, GL_DEPTH = 0x0DE1, 0x0BE2, 0x0B71
GL_CUBE, GL_FACE_X = 0x8513, 0x8515
GL_RGBA, GL_UNSIGNED_BYTE = 0x1908, 0x1401
GL_QUADS, GL_QUAD_STRIP = 7, 8
GL_PROJECTION, GL_MODELVIEW = 0x1701, 0x1700


def bind(name: str, result: type | None, *args: type) -> Callable[..., Any]:
    """引数型を設定したOpenGL関数を返す。"""
    fn = getattr(_gl_library, "gl" + name)
    fn.restype, fn.argtypes = result, args
    return fn


def gl_extension(name: str, result: type | None, *args: type) -> Callable[..., Any]:
    """コンテキスト作成後にシェーダー用の関数を取得する。"""
    try:
        return bind(name, result, *args)
    except AttributeError:
        if sys.platform != "win32":
            raise
        loader = _gl_library.wglGetProcAddress
        loader.restype, loader.argtypes = ct.c_void_p, (ct.c_char_p,)
        location = loader(("gl" + name).encode("ascii"))
        if location in (None, 0, 1, 2, 3, ct.c_void_p(-1).value):
            raise RuntimeError("OpenGL function is not available: " + name)
        return ct.WINFUNCTYPE(result, *args)(location)


gl_enable = bind("Enable", None, U)
gl_disable = bind("Disable", None, U)
gl_begin = bind("Begin", None, U)
gl_end = bind("End", None)
gl_color = bind("Color4f", None, F, F, F, F)
gl_uv = bind("TexCoord2f", None, F, F)
gl_normal = bind("Normal3f", None, F, F, F)
gl_vertex = bind("Vertex3f", None, F, F, F)
gl_bind_texture = bind("BindTexture", None, U, U)
gl_gen_texture = bind("GenTextures", None, GLint, P)
gl_parameter = bind("TexParameteri", None, U, U, GLint)
gl_pixel_store = bind("PixelStorei", None, U, GLint)
gl_upload = bind("TexImage2D", None, U, GLint, GLint, GLint, GLint, GLint, U, U, P)
gl_sub_image = bind("TexSubImage2D", None, U, GLint, GLint, GLint, GLint, GLint, U, U, P)
gl_matrix = bind("MatrixMode", None, U)
gl_identity = bind("LoadIdentity", None)
gl_load_matrix = bind("LoadMatrixf", None, P)
gl_translate = bind("Translatef", None, F, F, F)
gl_rotate = bind("Rotatef", None, F, F, F, F)
gl_scale = bind("Scalef", None, F, F, F)
gl_mult = bind("MultMatrixf", None, P)
gl_push = bind("PushMatrix", None)
gl_pop = bind("PopMatrix", None)
gl_frustum = bind("Frustum", None, D, D, D, D, D, D)
gl_ortho = bind("Ortho", None, D, D, D, D, D, D)
gl_new_list = bind("NewList", None, U, U)
gl_end_list = bind("EndList", None)
gl_call = bind("CallList", None, U)
gl_gen_lists = bind("GenLists", U, GLint)
gl_clear = bind("Clear", None, U)
gl_clear_color = bind("ClearColor", None, F, F, F, F)
gl_depth_mask = bind("DepthMask", None, ct.c_ubyte)
gl_blend_func = bind("BlendFunc", None, U, U)
gl_viewport = bind("Viewport", None, GLint, GLint, GLint, GLint)
gl_read_pixels = bind("ReadPixels", None, GLint, GLint, GLint, GLint, U, U, P)
gl_gl_error = bind("GetError", U)


def shader_program(vertex: str, fragment: str) -> int:
    """地球・機体の頂点処理と着色処理をリンクする。"""
    return link_shaders(((0x8B31, vertex), (0x8B30, fragment)))


def link_shaders(stages: tuple[tuple[int, str], ...]) -> int:
    """描画と流体計算で共用するシェーダーの組み立てとエラー確認。"""
    compile_shader = gl_extension("CompileShader", None, ct.c_uint)
    create_shader = gl_extension("CreateShader", ct.c_uint, ct.c_uint)
    source_shader = gl_extension(
        "ShaderSource", None, ct.c_uint, ct.c_int, ct.c_void_p, ct.c_void_p
    )
    get_shader = gl_extension("GetShaderiv", None, ct.c_uint, ct.c_uint, ct.c_void_p)
    read_shader_log = gl_extension(
        "GetShaderInfoLog", None, ct.c_uint, ct.c_int, ct.c_void_p, ct.c_void_p
    )
    create_program = gl_extension("CreateProgram", ct.c_uint)
    attach = gl_extension("AttachShader", None, ct.c_uint, ct.c_uint)
    link = gl_extension("LinkProgram", None, ct.c_uint)
    get_program = gl_extension("GetProgramiv", None, ct.c_uint, ct.c_uint, ct.c_void_p)
    read_program_log = gl_extension(
        "GetProgramInfoLog", None, ct.c_uint, ct.c_int, ct.c_void_p, ct.c_void_p
    )
    delete_shader = gl_extension("DeleteShader", None, ct.c_uint)
    program = create_program()
    shaders = []
    for kind, source in stages:
        shader = create_shader(kind)
        shaders.append(shader)
        text = ct.c_char_p(source.encode("ascii"))
        source_shader(shader, 1, ct.byref(text), None)
        compile_shader(shader)
        status = ct.c_int(0)
        get_shader(shader, 0x8B81, ct.byref(status))
        if not status.value:
            log = ct.create_string_buffer(8192)
            read_shader_log(shader, len(log), None, log)
            raise RuntimeError("GLSL shader: " + log.value.decode("utf-8", "replace"))
        attach(program, shader)
    link(program)
    status = ct.c_int(0)
    get_program(program, 0x8B82, ct.byref(status))
    if not status.value:
        log = ct.create_string_buffer(8192)
        read_program_log(program, len(log), None, log)
        raise RuntimeError("GLSL program: " + log.value.decode("utf-8", "replace"))
    for shader in shaders:
        delete_shader(shader)
    return program


def gl_texture(surface: pg.Surface, repeat: bool = True, mipmaps: bool = True) -> int:
    """画像をテクスチャにし、遠距離のちらつきを抑える。"""
    index = U()
    gl_gen_texture(1, ct.byref(index))
    gl_bind_texture(GL_TEXTURE, index.value)
    gl_parameter(GL_TEXTURE, 0x2800, 0x2601)
    gl_parameter(GL_TEXTURE, 0x2801, 0x2703 if mipmaps else 0x2601)
    for axis in (0x2802, 0x2803):
        gl_parameter(GL_TEXTURE, axis, 0x2901 if repeat else 0x812F)
    image = surface
    level = 0
    while True:
        width, height = image.get_size()
        gl_upload(
            GL_TEXTURE,
            level,
            GL_RGBA,
            width,
            height,
            0,
            GL_RGBA,
            GL_UNSIGNED_BYTE,
            pg.image.tobytes(image, "RGBA"),
        )
        if not mipmaps or width == height == 1:
            break
        image = pg.transform.smoothscale(image, (max(1, width // 2), max(1, height // 2)))
        level += 1
    return index.value


def gl_update_texture(index: int, surface: pg.Surface, areas: list[pg.Rect]) -> None:
    """計器の32ビット画像は、毎フレーム全画面を変換・複製せず直接転送する。"""
    gl_bind_texture(GL_TEXTURE, index)
    if sys.byteorder != "little" or surface.get_shifts() != (16, 8, 0, 24):
        gl_sub_image(
            GL_TEXTURE,
            0,
            0,
            0,
            *surface.get_size(),
            GL_RGBA,
            GL_UNSIGNED_BYTE,
            pg.image.tobytes(surface, "RGBA"),
        )
        return
    # 標準の SRCALPHA は BGRA 順。部分転送でも次の行までは元画像の幅だけ進む。
    pitch = surface.get_pitch()
    gl_pixel_store(0x0CF2, pitch // 4)  # GL_UNPACK_ROW_LENGTH
    try:
        for x, y, w, h in areas:
            pixels = surface._pixels_address + pitch * y + 4 * x
            gl_sub_image(GL_TEXTURE, 0, x, y, w, h, 0x80E1, GL_UNSIGNED_BYTE, pixels)
    finally:
        gl_pixel_store(0x0CF2, 0)


def gl_look_at(
    eye: pg.Vector3,
    target: pg.Vector3,
    bank: float = 0.0,
    vertical: Point = (0, 1, 0),
) -> tuple[pg.Vector3, pg.Vector3, pg.Vector3]:
    """右、上、前向きベクトルを求め、ビュー行列をOpenGLに設定する。"""
    direction = (target - eye).normalize()
    right = direction.cross(vertical).normalize()
    if bank:
        right = right.rotate(-bank, direction)
    up = right.cross(direction)
    gl_load_matrix(
        (F * 16)(
            right.x,
            up.x,
            -direction.x,
            0,
            right.y,
            up.y,
            -direction.y,
            0,
            right.z,
            up.z,
            -direction.z,
            0,
            -right.dot(eye),
            -up.dot(eye),
            direction.dot(eye),
            1,
        )
    )
    return right, up, direction


def gl_screenshot(size: tuple[int, int]) -> pg.Surface:
    """GLの画面をPygameの画像として取り出す。"""
    data = ct.create_string_buffer(size[0] * size[1] * 4)
    gl_read_pixels(0, 0, *size, GL_RGBA, GL_UNSIGNED_BYTE, data)
    return pg.image.frombytes(data.raw, size, "RGBA", True)


# endregion

# region 立体モデルの共通部品

Point = tuple[float, float, float]
RGB = tuple[float, float, float]

MODEL_BLUE = (0.25, 0.32, 0.39)
MODEL_DARK = (0.105, 0.14, 0.17)
MODEL_SILVER = (0.56, 0.61, 0.65)
MODEL_STEEL = (0.39, 0.45, 0.49)
MODEL_AMBER = (0.89, 0.56, 0.23)
MODEL_RUST = (0.46, 0.23, 0.15)
MODEL_WHITE = (0.80, 0.81, 0.76)
MODEL_WARM = (0.95, 0.78, 0.50)


def tint(rgb: RGB, level: float) -> RGB:
    """明暗を色へ掛ける。"""
    r, g, b = rgb
    return min(1.0, r * level), min(1.0, g * level), min(1.0, b * level)


def quad(
    points: tuple[Point, ...], rgb: RGB, alpha: float = 1, repeat: tuple[float, float] = (1, 1)
) -> None:
    """色またはテクスチャ付きの面を描く。"""
    gl_color(*rgb, alpha)
    gl_begin(GL_QUADS)
    for point, (s, t) in zip(points, ((0, 0), (repeat[0], 0), repeat, (0, repeat[1]))):
        gl_uv(s, t)
        gl_vertex(*point)
    gl_end()


def box(
    x: float, y: float, z: float, width: float, height: float, depth: float, rgb: RGB
) -> None:
    """面ごとの明暗を持つ直方体。"""
    a, b = x - width / 2, x + width / 2
    c, d = y - height / 2, y + height / 2
    e, f = z - depth / 2, z + depth / 2
    quad(((a, c, f), (b, c, f), (b, d, f), (a, d, f)), tint(rgb, 0.77))
    quad(((a, c, e), (b, c, e), (b, d, e), (a, d, e)), tint(rgb, 0.69))
    quad(((a, c, e), (a, c, f), (a, d, f), (a, d, e)), tint(rgb, 0.51))
    quad(((b, c, e), (b, c, f), (b, d, f), (b, d, e)), tint(rgb, 1.04))
    quad(((a, d, e), (b, d, e), (b, d, f), (a, d, f)), tint(rgb, 1.23))
    quad(((a, c, e), (b, c, e), (b, c, f), (a, c, f)), tint(rgb, 0.38))


def beam(a: Point, b: Point, width: float, rgb: RGB, depth: float | None = None) -> None:
    """2点を結ぶ鉄骨。"""
    dx, dy, dz = (b[i] - a[i] for i in range(3))
    horizontal = math.hypot(dx, dz)
    length = math.hypot(horizontal, dy)
    gl_push()
    gl_translate(*((a[i] + b[i]) * 0.5 for i in range(3)))
    gl_rotate(math.degrees(math.atan2(dx, dz)), 0, 1, 0)
    gl_rotate(math.degrees(math.atan2(horizontal, dy)), 1, 0, 0)
    box(0, 0, 0, width, length, depth or width, rgb)
    gl_pop()


def cylinder(
    x: float,
    y: float,
    z: float,
    bottom: float,
    top: float,
    height: float,
    rgb: RGB,
    sides: int = 32,
    cap: bool = True,
) -> None:
    """円柱または円錐台。yは底面。"""
    gl_begin(GL_QUAD_STRIP)
    for i in range(sides + 1):
        a = i / sides * math.tau
        sx, sz = math.cos(a), math.sin(a)
        shade = 0.54 + 0.46 * max(0.0, 0.89 * sx - 0.32 * sz)
        shade += 0.36 * max(0.0, 0.74 * sx + 0.66 * sz) ** 12
        gl_normal(sx, (bottom - top) / max(0.0001, height), sz)
        gl_uv(4.0, shade)
        gl_color(*tint(rgb, shade), 1)
        gl_vertex(x + bottom * sx, y, z + bottom * sz)
        gl_color(*tint(rgb, shade * 1.12), 1)
        gl_uv(4.0, shade * 1.12)
        gl_vertex(x + top * sx, y + height, z + top * sz)
    gl_end()
    gl_uv(0.0, 0.0)
    if cap:
        gl_begin(6)
        gl_color(*tint(rgb, 1.12), 1)
        gl_vertex(x, y + height, z)
        for i in range(sides + 1):
            a = i / sides * math.tau
            gl_vertex(x + top * math.cos(a), y + height, z + top * math.sin(a))
        gl_end()


def ellipsoid(x: float, y: float, z: float, rx: float, ry: float, rz: float, rgb: RGB) -> None:
    """小型モデルで使う楕円体。"""
    for j in range(12):
        gl_begin(GL_QUAD_STRIP)
        for i in range(21):
            angle = i / 20 * math.tau
            ca, sa = math.cos(angle), math.sin(angle)
            for k in (j, j + 1):
                lat = -math.pi / 2 + math.pi * k / 12
                cl, sl = math.cos(lat), math.sin(lat)
                gl_color(*tint(rgb, 0.56 + 0.46 * max(0, ca * 0.56 + sl * 0.60 - sa * 0.20)), 1)
                gl_vertex(x + rx * ca * cl, y + ry * sl, z + rz * sa * cl)
        gl_end()


# endregion


# region 発射台の破損と空中分解


@dataclass(slots=True)
class Wreckage:
    """衝突で切り離された一片。座標と寸法は発射場の描画単位。"""

    model: str
    pos: pg.Vector3
    velocity: pg.Vector3
    scale: Point
    yaw: float
    tilt: float
    spin: float
    turn: float
    release: float
    floor: float
    resting: bool = False

    def advance(self, dt: float) -> None:
        """最初の反発後は、路面との摩擦で回転と横滑りを減衰させる。"""
        if self.resting or dt <= 0:
            return
        v = self.velocity
        v.y -= GRAVITY * UNIT * dt
        v *= math.exp(-0.26 * dt)
        self.pos += v * dt
        self.tilt += self.spin * dt
        self.yaw += self.turn * dt
        y = self.floor
        if self.model in ("tank", "cap", "motor"):
            angle = math.radians(self.tilt)
            y = self.pos_floor(angle)
        if self.pos.y <= y:
            self.pos.y = y
            # 落下直後の跳ね返りと、地面を擦る時間を区別する。
            bump = v.y < -0.42
            drag = 0.59 if bump else math.exp(-6.8 * dt)
            v.y = -0.18 * v.y if bump else 0.0
            v.x *= drag
            v.z *= drag
            self.spin *= drag
            self.turn *= drag
            self.resting = v.length_squared() < 0.0006 and abs(self.spin) + abs(self.turn) < 4.0

    def pos_floor(self, angle: float) -> float:
        """倒れた円筒は側面、立っている円筒は端面で接地する。"""
        radius, length, _ = self.scale
        return self.floor + 0.5 * length * abs(math.cos(angle)) + radius * abs(math.sin(angle))


# region 発射台の破損と剛体運動
Vec = pg.Vector3


def xyz(vector: pg.Vector3) -> Point:
    """計算用のベクトルを、描画や部品の初期位置に使う3要素の座標に変換する。"""
    return vector.x, vector.y, vector.z


UP_AXIS = Vec(0, 1, 0)
AXES = (Vec(1, 0, 0), UP_AXIS, Vec(0, 0, 1))
# 簡略化したゲーム内の寸法・相対質量。実在の設備の構造強度は扱わない。


class FramePart:
    """移動する部材。姿勢は直交する三本の局所軸、角速度はワールド座標で持つ。"""

    def __init__(
        self, origin: Point, size: Point, mass: float, start: float, speed: Vec, spin: Vec
    ) -> None:
        """外接箱の慣性モーメントと、部材同士の接触判定用の球列を初期化する。"""
        self.origin = Vec(origin)
        self.pos = self.origin.copy()
        self.x, self.y, self.z = (v.copy() for v in AXES)
        self.speed = speed
        self.spin = spin
        self.start = start
        self.inv_mass = 1.0 / mass
        a, b, c = size
        self.half = Vec(a, b, c) * 0.5
        self.inertia = (
            Vec(12 / (b * b + c * c), 12 / (a * a + c * c), 12 / (a * a + b * b)) / mass
        )
        self.radius = self.half.length()
        self.axis = max(range(3), key=lambda i: size[i])
        self.contact_radius = sorted(size)[1] * 0.482
        reach = max(0.0, self.half[self.axis] - self.contact_radius)
        n = max(1, math.ceil(reach / self.contact_radius * 1.22))
        self.samples = [reach * (i * 2 / n - 1) for i in range(n + 1)] if reach > 0.06 else [0.0]
        self.touchdown = False
        self.supported = False
        self.still = 0.0
        self.resting = False
        self.checkpoint = (self.pos.copy(), self.x.copy(), self.y.copy())
        self.contact_time = 0.0

    def rotate(self, offset: Vec) -> Vec:
        """部品を分離した時点の局所ベクトルを現在のワールド座標に回す。"""
        return self.x * offset.x + self.y * offset.y + self.z * offset.z

    def point(self, xyz: Point) -> Vec:
        """健全時のボルトやワイヤの取付点が今どこにあるか返す。"""
        return self.pos + self.rotate(Vec(xyz) - self.origin)

    def transform(self) -> None:
        """表示リストを重心まわりに回し、同じ変換を本描画と影に使う。"""
        self.pose_matrix()
        gl_translate(*-self.origin)

    def pose_matrix(self) -> None:
        """部品の重心を原点とした変換行列。"""
        gl_translate(*self.pos)
        gl_mult((F * 16)(*self.x, 0, *self.y, 0, *self.z, 0, 0, 0, 0, 1))

    def lever(self, torque: Vec) -> Vec:
        """局所軸上で慣性テンソルの逆数を掛けてからワールド座標に戻す。"""
        return (
            self.x * (self.x.dot(torque) * self.inertia.x)
            + self.y * (self.y.dot(torque) * self.inertia.y)
            + self.z * (self.z.dot(torque) * self.inertia.z)
        )

    def inverse_weight(self, arm: Vec, n: Vec) -> float:
        """接触点に加えた力積が並進と回転に与える変化を求める。"""
        r = arm.cross(n)
        return self.inv_mass + self.lever(r).dot(r)

    def push(self, arm: Vec, j: Vec) -> None:
        """重心から arm の位置に力積 j を加える。"""
        self.speed += j * self.inv_mass
        self.spin += self.lever(arm.cross(j))

    def move(self, dt: float) -> None:
        """重力と抵抗を加え、角速度で局所座標系を回す。"""
        self.supported = False
        self.speed.y -= GRAVITY * UNIT * dt
        self.speed *= math.exp(-0.074 * dt)
        self.pos += self.speed * dt
        self.spin *= math.exp(-0.16 * dt)
        self.turn_axes(dt)

    def turn_axes(self, dt: float) -> None:
        """三軸の角速度で回転し、毎ステップ再直交化して長い落下でも形状を保つ。"""
        rate = self.spin.length()
        if rate > 1e-7:
            turn = rate * dt
            axis = self.spin / rate
            self.x.rotate_rad_ip(turn, axis)
            self.y.rotate_rad_ip(turn, axis)
            self.z = self.x.cross(self.y).normalize()
            self.x = self.y.cross(self.z).normalize()
            self.y.normalize_ip()

    def horizon(self) -> float:
        """傾いた箱の重心から最も低い角までの鉛直距離。"""
        return (
            abs(self.x.y) * self.half.x
            + abs(self.y.y) * self.half.y
            + abs(self.z.y) * self.half.z
        )

    def floor_contact(self, dt: float) -> tuple[Vec, float] | None:
        """床と接する角に反発・摩擦力積を加える。最初の着地位置と速さを返す。"""
        a, b, c = self.half
        foot = self.pos.y - self.horizon()
        floor = DECK + 0.018
        if foot > floor + 0.003:
            self.still = 0.0
            return None
        self.pos.y += max(0.0, floor - foot)
        event = None
        lowest = self.pos.y - floor
        normal = UP_AXIS
        for u in (a, -a):
            for v in (b, -b):
                xy = self.x * u + self.y * v
                for w in (c, -c):
                    arm = xy + self.z * w
                    if arm.y + lowest > 0.008:
                        continue
                    impact = self.speed + self.spin.cross(arm)
                    if impact.y >= 0:
                        continue
                    approach = -impact.y
                    rebound = 0.145 if approach > 0.57 else 0.0
                    force = (1.0 + rebound) * approach / self.inverse_weight(arm, normal)
                    self.push(arm, normal * force)
                    horizontal = self.speed + self.spin.cross(arm)
                    horizontal.y = 0
                    slip = horizontal.length()
                    if slip > 0.00001:
                        tangent = horizontal / slip
                        friction = min(force * 0.77, slip / self.inverse_weight(arm, tangent))
                        self.push(arm, -tangent * friction)
                    if approach > 0.56 and not self.touchdown:
                        self.touchdown = True
                        event = self.pos + arm, approach
        self.spin *= math.exp(-1.48 * dt)
        self.speed *= math.exp(-0.84 * dt)
        if self.speed.length_squared() + self.spin.length_squared() * self.radius**2 < 0.010:
            self.still += dt
            if self.still > 0.41:
                self.sleep()
        else:
            self.still = 0.0
        return event

    def check_rest(self, dt: float) -> None:
        """重なって静止した部品は反力が残るため、時間を空けて位置と向きも比較する。"""
        if self.resting:
            return
        # 小さな接触や、地面へ直接届かず他の残骸に支えられた場合も静止可能。
        # 土煙を出すほどの強い接地 (touchdown) を必須にはしない。
        if not (self.touchdown or self.supported or self.pos.y - self.horizon() < DECK + 0.08):
            return
        self.contact_time += dt
        if self.contact_time < 0.76:
            return
        self.contact_time = 0.0
        pos, x, y = self.checkpoint
        drift = self.pos.distance_squared_to(pos)
        rotation = self.x.distance_squared_to(x) + self.y.distance_squared_to(y)
        if (
            drift < 0.058**2
            and rotation < 0.11**2
            and self.speed.length_squared() < 0.26**2
            and self.spin.length_squared() < 0.31**2
        ):
            self.sleep()
        self.checkpoint = (self.pos.copy(), self.x.copy(), self.y.copy())

    def sleep(self) -> None:
        """静止後は積分と衝突の再計算を打ち切る。"""
        self.resting = True
        self.spin.update(0, 0, 0)
        self.speed.update(0, 0, 0)


def collide_parts(a: FramePart, b: FramePart) -> None:
    """梁の長さに沿って球で近似し、最深の接触に等しく逆向きの力積を加える。"""
    if a.pos.distance_squared_to(b.pos) > (a.radius + b.radius) ** 2:
        return
    ax = (a.x, a.y, a.z)[a.axis]
    bx = (b.x, b.y, b.z)[b.axis]
    radius = a.contact_radius + b.contact_radius
    dist2 = radius**2
    point = None
    for s in a.samples:
        pa = a.pos + ax * s
        for t in b.samples:
            pb = b.pos + bx * t
            d = pa.distance_squared_to(pb)
            if 1e-8 < d < dist2:
                dist2 = d
                point = pa, pb
    if point is None:
        return
    pa, pb = point
    length = math.sqrt(dist2)
    n = (pa - pb) / length
    if b.resting and n.y > 0.32:
        a.supported = True
    if a.resting and n.y < -0.32:
        b.supported = True
    ca = pa - n * a.contact_radius - a.pos
    cb = pb + n * b.contact_radius - b.pos
    approach = (b.speed + b.spin.cross(cb) - a.speed - a.spin.cross(ca)).dot(n)
    wa = 0.0 if a.resting else a.inv_mass
    wb = 0.0 if b.resting else b.inv_mass
    if wa + wb <= 0:
        return
    # 鉄骨の隙間は少し重なれる。押し出しを速度に足すと残骸が勝手に跳ぶ。
    correction = n * (max(0.0, radius - length - 0.018) * 0.42 / (wa + wb))
    a.pos += correction * wa
    b.pos -= correction * wb
    if approach <= 0:
        return
    eff = (a.inverse_weight(ca, n) if wa else 0.0) + (b.inverse_weight(cb, n) if wb else 0.0)
    impulse = n * (approach * 1.06 / eff)
    if wa:
        a.push(ca, impulse)
    if wb:
        b.push(cb, -impulse)


@dataclass
class TrussJoint:
    """鉄塔の継ぎ手。上下の節が過度に曲がるか引き離されたときに破断する。"""

    lower: FramePart | None
    upper: FramePart
    anchor: Vec
    limit: float
    broken: bool = False

    def solve(self, dt: float) -> None:
        """両側のピンの速度を一致させ、曲げと伸びが許容値を超えたら切り離す。"""
        a, b = self.lower, self.upper
        if b.resting or self.broken:
            return
        ca = a.rotate(self.anchor - a.origin) if a else Vec()
        cb = b.rotate(self.anchor - b.origin)
        gap = (a.pos + ca if a else self.anchor) - (b.pos + cb)
        cosine = b.y.dot(a.y if a else UP_AXIS)
        if gap.length_squared() > 0.24**2 or cosine < self.limit or (a and a.resting):
            self.broken = True
            return
        for n in AXES:
            va = a.speed + a.spin.cross(ca) if a else Vec()
            rel = va - b.speed - b.spin.cross(cb)
            mass = b.inverse_weight(cb, n) + (a.inverse_weight(ca, n) if a else 0.0)
            j = n * ((rel.dot(n) + gap.dot(n) * 0.19 / dt) / mass)
            b.push(cb, j)
            if a:
                a.push(ca, -j)


def hoist_lines(height: float) -> tuple[tuple[Point, Point], ...]:
    """巻上げワイヤ四本の下端と上端。破断判定と描画で同じ取付点を使う。"""
    return tuple(
        ((BASE_X + x, height - 0.393, side * 0.61), (BASE_X + x, TOWER_ROOF + 0.196, side * 0.47))
        for side in (-1, 1)
        for x in (0.358, 0.429)
    )


# region 空中分解
# 元のブースターの高さに対応する各部の切断位置。最上部は蓋を含む。
FRACTURES = (ENGINE_Y, -51.4, -36.5, -25.3, -14.6, -3.3, RING_Y + 1.06)


class AirPart(FramePart):
    """空中で独立した部材。圧縮前のワールド座標で積分し、地上の剛体と同じ単位を使う。"""

    def __init__(
        self,
        section: int,
        kind: str,
        place: Vec,
        size: Point,
        mass: float,
        beta: float,
        speed: Vec,
        spin: Vec,
        axes: tuple[Vec, Vec, Vec],
    ) -> None:
        """弾道係数の大きなエンジン部、軽い外板、継ぎ手を区別する。"""
        super().__init__(xyz(place), size, mass, 0.0, speed, spin)
        self.section = section
        self.kind = kind
        self.beta = beta
        self.x, self.y, self.z = (v.copy() for v in axes)
        self.landed = False
        self.impact_time = -1.0
        self.trace: list[tuple[float, Vec, Vec]] = []

    def fly(self, dt: float, wind: Vec) -> None:
        """重力と対気速度の二乗に比例する抗力を、姿勢ごとの投影面積で補正する。"""
        self.supported = False
        h = (self.pos.y + 0.5 * dt * self.speed.y) / UNIT
        density = air_density(h)
        self.speed.y -= GRAVITY * UNIT * dt
        rel = self.speed - wind
        speed = rel.length()
        if speed > 1e-6:
            facing = abs(self.y.dot(rel)) / speed
            # 円筒は横向き、薄板は面を風に向けた姿勢で抵抗が増える。
            area = 1.07 - 0.13 * facing if self.section >= 0 else 0.36 + 1.30 * facing
            k = 0.5 * density * area * speed / (self.beta * UNIT)
            self.speed -= rel * (k * dt / (1.0 + k * dt))
        self.pos += self.speed * dt
        self.spin *= math.exp(-dt * density * (0.035 if self.section >= 0 else 0.063))
        self.turn_axes(dt)

    def ground(self, dt: float, clock: float) -> tuple[Vec, Vec] | None:
        """地面を横切る時刻を補間し、塑性変形で失う運動量を除いて反発させる。"""
        floor = DECK + 0.018 + self.horizon()
        strike = None
        if not self.landed and self.pos.y <= floor and self.speed.y <= 0.0:
            self.landed = True
            incoming = self.speed.copy()
            late = min(dt, (floor - self.pos.y) / max(-incoming.y, 1e-6))
            self.impact_time = clock - late
            self.pos -= incoming * late
            self.pos.y = floor
            strike = (Vec(self.pos.x, DECK, self.pos.z), incoming)
            # 地上衝突で外板は潰れる。速度を全て剛体の跳ね返りに変えない。
            self.speed.y = -incoming.y * (0.045 if self.section >= 0 else 0.075)
            self.speed.x *= 0.49
            self.speed.z *= 0.49
            self.spin *= 0.47
            self.spin += self.z * min(1.8, abs(incoming.y) * 0.067)
            self.touchdown = True
        if self.landed:
            self.floor_contact(dt)
            self.check_rest(dt)
        return strike


class AirBreakup:
    """壊れたブースターに代わって全破片を追跡し、最初の主要部材の衝突を地上へ渡す。"""

    def __init__(self, w: World) -> None:
        """機体の姿勢と速度を全片に引き継ぎ、放出速度の質量加重平均をゼロにする。"""
        r = w.rocket
        self.altitude = max(0.0, r.height - GROUND_HEIGHT)
        self.source = Vec(r.x, r.height, r.z) * UNIT
        self.time = 0.0
        self.stopped = False
        self.impact_point = Vec()
        self.impact_velocity = Vec()
        self.last_sound = -5.0
        self.glints: list[tuple[float, Vec, float]] = []
        self.arrival: AirPart | None = None
        self.arrival_pose: tuple[Vec, float, float, float, float] | None = None
        self.parts: list[AirPart] = []
        self.initial_view = w.obstacles.view(w)
        right, up, front = (v.rotate_z(-r.roll).rotate_x(r.pitch) for v in AXES)
        self.axis = up
        self.direction = -1 if w.damage.strike_point.x > self.source.x else 1
        self.base_velocity = Vec(r.vx, r.vy, r.vz) * UNIT
        rng = random.Random(2049 + w.round_number * 13 + int(self.altitude * 0.13))
        self.flash = (
            w.damage.strike_point + Vec(0, self.source.y, 0)
            if w.damage.marks
            else self.source - up * 1.4
        )
        # 露出断面、破断後の回転、重量差をゲーム用に簡略化した六つの剛体。
        specs = (
            (8.6, 1580, 0.58, -1.34, -0.3),
            (4.1, 1500, -4.9, -0.42, 2.15),
            (3.7, 1435, 3.85, 0.6, -2.6),
            (3.4, 1350, -3.4, 1.84, -2.18),
            (2.1, 1270, 3.14, 2.48, 2.45),
            (3.2, 1220, 3.91, 4.65, 2.13),
        )
        for i, (low, high) in enumerate(pairwise(FRACTURES)):
            mass, beta, dx, dy, dz = specs[i]
            offset = 0.5 * (low + high) * HULL_SCALE
            spin_sign = self.direction if i % 2 == 0 else -self.direction
            speed = (right * (dx * self.direction) + up * dy + front * dz) * UNIT
            spin = Vec(
                rng.uniform(-0.93, 0.93),
                rng.uniform(-0.68, 0.68),
                spin_sign * rng.uniform(0.73, 1.55),
            )
            diameter = RADIUS_M * 2 * HULL_SCALE
            self.parts.append(
                AirPart(
                    i,
                    "body",
                    self.source + up * offset,
                    (diameter, (high - low) * HULL_SCALE, diameter),
                    mass,
                    beta,
                    speed,
                    spin,
                    (right, up, front),
                )
            )

        self.heavy = tuple(self.parts)
        self.core = self.heavy[0]
        for i in range(36):
            panel = i % 3 != 1
            theta = i * 2.39996
            out = right * math.cos(theta) + front * math.sin(theta)
            side = out.cross(up)
            length = rng.uniform(0.075, 0.31) if panel else rng.uniform(0.08, 0.215)
            width = length * rng.uniform(0.39, 0.77) if panel else 0.042
            size = (length, 0.017 if panel else width, width)
            seam = FRACTURES[1 + i % 5] + rng.uniform(-1.2, 1.2)
            place = self.source + (out * RADIUS_M + up * seam) * HULL_SCALE
            kick = (
                out * rng.uniform(4.4, 17.4)
                + up * rng.uniform(-4.0, 6.0)
                + side * rng.uniform(-2.0, 2.0)
            )
            spin = Vec(*(rng.uniform(-6.5, 6.5) for _ in range(3)))
            fragment_beta = rng.uniform(145, 520) if panel else rng.uniform(570, 1130)
            self.parts.append(
                AirPart(
                    -1,
                    "panel" if panel else "beam",
                    place,
                    size,
                    0.043 if panel else 0.094,
                    fragment_beta,
                    kick * UNIT,
                    spin,
                    (up, out, -side),
                )
            )
        mass = sum(1.0 / p.inv_mass for p in self.parts)
        recoil = sum((p.speed / p.inv_mass for p in self.parts), Vec()) / mass
        for p in self.parts:
            p.speed += self.base_velocity - recoil
        self.remember()

    def remember(self) -> None:
        """濃い大気へ入った破断面の残煙を、実際に通過した位置から引く。"""
        for p in self.heavy:
            if p.landed:
                continue
            if not p.trace or self.time - p.trace[-1][0] >= 0.032:
                if len(p.trace) >= 43:
                    p.trace.pop(0)
                p.trace.append((self.time, p.pos + p.y * (p.half.y * 0.92), p.speed.copy()))

    def contact(self, w: World, p: AirPart, place: Vec, velocity: Vec) -> None:
        """大きな部材が初めて地面に届いた時だけ主衝突を記録する。"""
        force = min(1.0, 0.047 * abs(velocity.y) / (p.inv_mass**0.25))
        if p.section >= 0 and self.arrival is None:
            self.arrival = p
            self.last_sound = self.time
            self.impact_point = place
            self.impact_velocity = velocity
            return
        if force > 0.072:
            self.glints.append((self.time, place, force))
        frame = w.damage.frame
        if frame and force > 0.19:
            frame.puffs.append((w.elapsed, place - frame.center, force))
            if force > 0.46:
                frame.chips(w, place, force * 0.63)
            if force > 0.45 and self.time - self.last_sound > 0.34:
                self.last_sound = self.time
                w.sound_events.append("metal")

    def advance(self, w: World, dt: float) -> bool:
        """空中と地上で同じ破片を動かす。初回の大型部材の着地だけ True を返す。"""
        if self.stopped:
            return False
        flying = self.arrival is None
        r = w.rocket
        if flying:
            # 分解直後は等速で見せる。上空の長い落下だけ、従来のように時計を速める。
            scale = 1.0 + smooth((self.time - 1.05) / 1.85) * (
                1.65 * smooth((r.height - 760.0) / 2220.0)
                + 4.3 * smooth((r.height - 7200.0) / 28000.0)
            )
            w.flight_rate = scale
            dt *= scale
        steps = max(1, math.ceil(dt * 100.0))
        step = dt / steps
        for _ in range(steps):
            self.time += step
            if flying:
                w.flight_time += step
            # 横風は密度を介して各片に作用する。高速のまま地面を突き抜けないよう細分化する。
            wind = (
                Vec(0.44 * math.sin(0.38 * self.time), 0.0, 0.24 * math.sin(0.67 * self.time))
                * UNIT
            )
            for p in self.parts:
                if not p.resting:
                    p.fly(step, wind)
            for i, p in enumerate(self.heavy):
                for other in self.heavy[i + 1 :]:
                    if not (p.resting and other.resting):
                        collide_parts(p, other)
            for p in self.parts:
                if p.resting:
                    continue
                strike = p.ground(step, self.time)
                if strike:
                    self.contact(w, p, *strike)
            if flying and self.arrival is not None:
                break
        self.remember()
        self.glints = [g for g in self.glints if self.time - g[0] < 1.05]
        if all(p.resting for p in self.parts) and not self.glints:
            self.stopped = all(self.time - p.impact_time > 1.52 for p in self.heavy)
        if not flying:
            return False
        c = self.core
        # 戻り値の高度と速度は飛行中のエンジン架台を基準にする。
        r.x, r.height, r.z = c.pos / UNIT
        r.height += (self.source.y - c.origin.y) * (1.0 - smooth(self.time / 1.28)) / UNIT
        r.vx, r.vy, r.vz = c.speed / UNIT
        if self.arrival is not None:
            if self.initial_view is not None:
                self.arrival_pose = self.view(w)
            r.x, _, r.z = self.impact_point / UNIT
            r.height = GROUND_CONTACT
            r.vx, r.vy, r.vz = self.impact_velocity / UNIT
            w.flight_rate = 1.0
            return True
        return False

    def shift(self, w: World) -> float:
        """機体と同じカメラ用の高度圧縮を、相対距離を保ったまま全破片へ適用する。"""
        return SceneCoordinates.vehicle_y(w) - w.rocket.height * UNIT

    def view(self, w: World) -> tuple[Vec, float, float, float, float]:
        """分解直前の画角から破片群に寄り、下降とともにエンジン部の上へ回り込む。"""
        t = self.time
        r = w.rocket
        track = self.core.pos + Vec(0, self.shift(w), 0)
        near = 1.0 - smooth((r.height - 320.0) / 1070.0)
        around = smooth((t - 0.48) / 14.0)
        yaw = math.radians(-self.direction * (15.0 * smooth(t / 5.7) + 16.0 * around))
        yaw += (APPROACH_YAW - yaw) * near
        pitch = math.radians(13.0 * smooth(t / 7.0) + 27.0 * around)
        pitch += (math.radians(65.0) - pitch) * near
        # 最初は破断面全体、その後は空力特性の近い下段の2片を同時に追跡する。
        spread = smooth((t - 1.5) / 3.9)
        centre = sum((p.pos for p in self.heavy), Vec()) / len(self.heavy)
        group = centre - self.core.pos
        if group.length() > 3.6:
            group.scale_to_length(3.6)
        pair = self.heavy[1].pos - self.core.pos
        if pair.length() > 12.5:
            pair.scale_to_length(12.5)
        lead = group.lerp(pair * 0.46, spread)
        target = track + lead * (1.0 - near) + Vec(0, 0.11 * (1.0 - near), 0)
        distance = 12.4 + 5.7 * smooth((t - 1.1) / 2.0) - 7.2 * spread + 2.5 * around
        distance += (7.65 - distance) * near + 7.3 * (1.0 - smooth((r.height - 6.0) / 430.0))
        framing = 0.0
        if self.initial_view:
            start, angle, heading, dist, offset = self.initial_view
            blend = smooth(t / 0.94)
            drift = self.core.pos - self.core.origin
            drift.y += (
                self.shift(w) + self.source.y - SceneCoordinates.display_y(self.source.y / UNIT)
            )
            start = start + drift
            target = start.lerp(target, blend)
            pitch = angle + (pitch - angle) * blend
            yaw = heading + (yaw - heading) * blend
            distance = dist + (distance - dist) * blend
            framing = offset + (framing - offset) * blend
        tremor = 0.087 * math.exp(-4.8 * t)
        target += Vec(math.sin(73 * t), math.sin(54 * t), math.sin(47 * t)) * tremor
        return target, pitch, yaw, distance, framing


# endregion


class PadFailure:
    """発射場の支持状態と破片化を一回の試行内で管理する。距離と荷重は演出用。"""

    def __init__(self, hit: DamageEffects) -> None:
        """衝突点に近い箇所から接合を外す。残った箇所は元の表示リストを保つ。"""
        self.parts: dict[str, FramePart] = {}
        self.cuts: set[Point] = set()
        self.pins: list[TrussJoint] = []
        self.puffs: list[tuple[float, Vec, float]] = []
        self.stopped = False
        self.last_bang = -1.0
        self.center = hit.center.copy()
        self.load = hit.damage_at(BASE_X, 0)
        self.tower = self.load > 0.52
        self.weakness = 0.0
        self.sway = 0.0
        self.sway_speed = 0.0
        self.yielded = False
        self.arrival = 0.15 + 0.04 * math.hypot(BASE_X - hit.center.x, hit.center.z)
        self.mount = False
        self.direction = Vec(BASE_X - hit.center.x, 0, -hit.center.z)
        self.direction.z += 1.22 if self.direction.z >= 0 else -1.22
        self.direction.normalize_ip()
        self.break_mount(hit)
        self.break_tower()
        self.break_arms(hit)
        self.stopped = not self.parts

    def break_mount(self, hit: DamageEffects) -> None:
        """逐次的に脚を外し、残った支持点の範囲から重心が外れた時にリングを落とす。"""
        supports = []
        feet = {}
        failures = []
        for i in range(6):
            theta = math.radians(30 + i * 60)
            radial = Vec(math.sin(theta), 0, math.cos(theta))
            center = Vec(PAD_X, DECK + 0.47, PAD_Z) + radial * 0.76
            force = hit.damage_at(center.x, center.z)
            if force < 0.47 + 0.05 * (i % 2):
                supports.append(i)
                feet[i] = (center, radial)
                continue
            away = center - hit.center
            away.y = 0
            if away.length_squared() < 0.002:
                away = radial.copy()
            direction = away.normalize()
            tangent = UP_AXIS.cross(radial)
            start = 0.08 + 0.047 * away.length() + 0.022 * i
            impulse = (
                (direction * 1.58 + radial * 1.29) + tangent * (0.55 if i % 2 else -0.55)
            ) * force
            impulse.y = 0.45 * force
            self.parts[f"leg{i}"] = FramePart(
                xyz(center), (0.49, 0.68, 0.50), 0.82, start, impulse, tangent * (1.33 + force)
            )
            failures.append((start, radial))
        if not failures:
            return
        gaps = [(b - a) % 6 for a, b in zip(supports, supports[1:] + supports[:1])]
        self.mount = len(supports) < 3 or max(gaps, default=0) >= 3
        if not self.mount:
            return
        fall = sum((radial for _, radial in failures), Vec())
        if fall.length_squared() < 0.01:
            fall = Vec(0.19, 0, 0.53)
        fall.normalize_ip()
        tilt = UP_AXIS.cross(fall)
        drop = max(t for t, _ in failures) + 0.04
        # 重心を支える多角形を失うとリングが片側を引き上げ、反対側から脚が座屈する。
        for i, (origin, radial) in feet.items():
            side = radial.dot(fall)
            start = drop + 0.08 + 0.11 * (1.0 - side)
            impulse = fall * 0.38 + radial * 0.49 - UP_AXIS * 0.14
            self.parts[f"leg{i}"] = FramePart(
                xyz(origin),
                (0.49, 0.68, 0.50),
                0.82,
                start,
                impulse,
                UP_AXIS.cross(radial) * 0.94 + tilt * 0.59,
            )
        center = Vec(PAD_X, PAD_TOP - 0.12, PAD_Z)
        lateral = Vec(PAD_X - hit.center.x, 0, PAD_Z - hit.center.z)
        if lateral.length_squared() > 0.001:
            lateral.normalize_ip()
        self.parts["table"] = FramePart(
            xyz(center),
            (1.45, 0.33, 1.45),
            3.7,
            drop,
            lateral * 0.48 + UP_AXIS * 0.16,
            tilt * 0.82 + UP_AXIS * 0.32,
        )

    def break_tower(self) -> None:
        """下端の支持を失った塔を、折れ曲がる継ぎ手と複数の鉄骨区間で扱う。"""
        if not self.tower:
            return
        start = self.arrival
        previous = None
        away = self.direction
        axis = UP_AXIS.cross(away)
        turning = 0.17 + 0.23 * self.load
        for i, (first, last) in enumerate(TOWER_BAYS):
            low = TOWER_START + first * TOWER_STEP
            high = TOWER_START + last * TOWER_STEP + (0.32 if last == 9 else 0.0)
            h = (low + high) * 0.5
            v = away * (turning * (h - TOWER_START) + 0.12) + axis * (0.12 * math.sin(i * 3.9))
            v.y = 0.14 - 0.08 * i
            omega = axis * (turning * (1.43 - i * 0.22)) + UP_AXIS * (0.09 * math.cos(i * 3.1))
            seg = FramePart(
                (BASE_X, h, 0.0),
                (1.13, high - low, 1.15),
                1.75 * (last - first),
                math.inf,
                v,
                omega,
            )
            self.parts[f"bay{i}"] = seg
            joint = Vec(BASE_X, low, 0)
            if not previous:
                joint += away * 0.54
            self.pins.append(TrussJoint(previous, seg, joint, (0.80, 0.935, 0.85, 0.91)[i]))
            previous = seg
        self.parts["supply"] = FramePart(
            (BASE_X - 0.70, SUPPLY_Y - 0.09, -0.64),
            (0.35, 0.42, 1.34),
            0.8,
            start + 0.085,
            away * 0.9 + Vec(0, 0.2, -1.14),
            Vec(0.84, 0.7, 1.08),
        )

    def break_arms(self, hit: DamageEffects) -> None:
        """アーム根元と衝突に最も近い箇所を評価し、左右を別個に切り離す。"""
        base = BASE_X + PIVOT
        nearest = clamp(hit.center.x - base, 0, ARM_LENGTH)
        for sign in (-1, 1):
            z = sign * (0.655 + nearest * 0.09)
            distance = math.hypot(hit.center.x - base - nearest, hit.center.z - z)
            contact = hit.damage_at(base + nearest, z)
            load = contact * (0.44 + 0.56 * hit.fire) + 0.25 * hit.severity * max(
                0.0, 1.0 - distance / 1.23
            )
            if not self.tower and load < 0.455:
                continue
            force = max(load, 0.5 * self.load)
            v = Vec(0.22 - 1.08 * force, 0.13 + force * 0.38, sign * (0.63 + force * 0.97))
            spin = Vec(sign * 0.37, -sign * (0.35 + 0.23 * force), -0.41 - 0.38 * force)
            self.parts[f"arm{sign}"] = FramePart(
                (base + ARM_LENGTH * 0.5, -0.18, sign * 0.83),
                (ARM_LENGTH, 0.38, 0.4),
                1.35,
                0.07 + 0.049 * distance + (0.08 if sign > 0 else 0.0),
                v,
                spin,
            )
        if self.tower:
            self.parts["lift"] = FramePart(
                (BASE_X + 0.57, -0.15, 0.0),
                (0.56, 0.87, 1.61),
                2.3,
                0.42,
                Vec(0.57, -0.04, 0.61),
                Vec(0.36, 0.39, -0.66),
            )

    def weaken(self, w: World, dt: float) -> None:
        """接合部の変形を積算し、耐力を失うまではばねで根元のたわみを支える。"""
        if w.elapsed < self.arrival:
            return
        plume = w.damage.plume_at(w.elapsed)
        self.weakness += dt * self.load * (0.27 + 0.20 * plume.heat + 0.25 * plume.pool)
        stiffness = 14.0 * (1.0 - min(1.0, self.weakness) ** 2)
        torque = self.load * (0.14 + 0.25 * plume.heat) + 0.68 * self.sway
        self.sway_speed += dt * (torque - stiffness * self.sway - 1.71 * self.sway_speed)
        self.sway += dt * self.sway_speed
        axis = UP_AXIS.cross(self.direction)
        foot = self.pins[0].anchor
        self.yielded = self.weakness >= 1.0
        for joint in self.pins:
            part = joint.upper
            part.x, part.y, part.z = (v.rotate_rad(self.sway, axis) for v in AXES)
            part.pos = foot + part.rotate(part.origin - foot)
            if self.yielded:
                part.start = w.elapsed
                part.spin += axis * self.sway_speed
                part.speed += axis.cross(part.pos - foot) * self.sway_speed

    def advance(self, w: World, dt: float) -> None:
        """固定時間刻みで荷重を伝え、着地した場所に二次的な砂塵を発生させる。"""
        t = w.elapsed
        if self.tower and not self.yielded:
            self.weaken(w, dt)
        active = [p for p in self.parts.values() if t >= p.start]
        for p in active:
            if not p.resting:
                p.move(dt)
        for _ in range(3):
            for pin in self.pins:
                if not pin.broken and t >= pin.upper.start:
                    pin.solve(dt)
        for i, a in enumerate(active):
            for b in active[i + 1 :]:
                if a.resting and b.resting:
                    continue
                collide_parts(a, b)
        for p in active:
            if p.resting:
                continue
            impact = p.floor_contact(dt)
            p.check_rest(dt)
            if impact:
                pt, speed = impact
                strength = min(1.0, 0.17 * speed / math.sqrt(p.inv_mass))
                self.puffs.append((t, pt - self.center, strength))
                if strength > 0.26:
                    self.chips(w, pt, strength)
                if strength > 0.29 and t - self.last_bang > 0.27:
                    self.last_bang = t
                    w.sound_events.append("metal")
        if self.tower and len(self.cuts) < 4:
            for bottom, top_anchor in hoist_lines(0.0):
                if bottom in self.cuts:
                    continue
                end = self.position("lift", bottom)
                top = self.position("bay3", top_anchor)
                length = top_anchor[1] - bottom[1]
                if self.parts["lift"].touchdown or end.distance_to(top) > 1.06 * length:
                    self.cuts.add(bottom)
        self.stopped = all(p.resting for p in self.parts.values())

    def recent_contacts(self, t: float) -> list[tuple[float, float, float, float]]:
        """流体を更新する時刻に、着地から0.6秒以内の砂塵の源を最大五点返す。"""
        return [
            (p.x, p.z, force, t - age) for age, p, force in self.puffs if 0.0 <= t - age < 0.6
        ][-5:]

    def chips(self, w: World, point: Vec, force: float) -> None:
        """鉄骨が落ちた位置で留め具と砕けた床材が散る。機体破片と同じ運動を使う。"""
        rng = random.Random(1171 + len(self.puffs))
        for i in range(3 + int(14 * force)):
            rad = rng.random() * math.tau
            outward = Vec(math.sin(rad), 0, math.cos(rad))
            v = outward * rng.uniform(0.45, 2.34) * force
            v.y = rng.uniform(0.17, 1.25) * force
            beam = i % 3 == 0
            length = rng.uniform(0.26, 0.97) if beam else rng.uniform(0.044, 0.25)
            tall = 0.042 if beam else 0.43 * length
            loc = point + outward * rng.uniform(0.12, 0.58)
            loc.y = DECK + tall + 0.05
            w.damage.pieces.append(
                Wreckage(
                    "beam" if beam else "stone",
                    loc,
                    v,
                    (length, tall, tall * 1.25),
                    math.degrees(rad),
                    0,
                    rng.uniform(-147.0, 147.0),
                    rng.uniform(-190.0, 190.0),
                    w.elapsed,
                    DECK + 0.49 * tall + 0.018,
                )
            )
        w.damage.settled = False

    def position(self, key: str, pt: Point) -> Vec:
        """変形した設備の取付点。外れていない部材は元の位置を変えない。"""
        return self.parts[key].point(pt) if key in self.parts else Vec(pt)

    def shake(self, t: float) -> float:
        """鉄骨が接地した直後だけ、小さく減衰する揺れを重ねる。"""
        return sum(
            force * math.exp(-6.0 * (t - start))
            for start, _, force in self.puffs
            if 0 <= t - start < 1.1
        )


# endregion

# endregion


# region 機体・障害物・カメラで共用する計算と定数

# 空中で煙を引く外板の上限と気流の更新周期。破片はこれより細かい 120 Hz で進む。
SMOKE_HZ = 30
HOT_FRAGMENTS = 8


SPECIAL_BIRD = "パイロットペンギン"
ROASTABLE = ("鳥", SPECIAL_BIRD)
MODEL_SIZE = {
    "UFO": 1.66,
    "鳥": 2.04,
    "アザラシ": 1.57,
    "宇宙ゴミ": 1.77,
    "隕石": 1.91,
    "航空機": 2.04,
    "ドローン": 1.87,
    SPECIAL_BIRD: 1.68,
    "気球": 1.98,
}
STRIKE_RADIUS = 4.2  # 落雷で電流が流れる帯の半幅（m）
BURN_LIFETIME = 0.68


@dataclass(frozen=True, slots=True)
class FlybyPose:
    """描画と衝突判定で共有する横位置、高さ（m）、傾きと羽ばたき（度）。"""

    x: float
    y: float
    bank: float
    flap: float


def engine_plume(w: World, *, preview: bool = False) -> EnginePlume:
    """描画と接触判定のために噴流を計算する。preview は試験用の点火直後の推定値。"""
    thin_air = 1 - (air_density(w.rocket.height) / 1.225) ** 0.38
    if w.rocket.fuel <= 0:
        return EnginePlume(0.0, thin_air, 0.0)
    power = w.throttle if w.thrusting else 0.0
    if preview:
        power = freefall_throttle(w.rocket.vy)
    elif w.obstacles.side_view:
        power *= 0.18 + 0.82 * smooth(w.course.burn_age / 0.13)
    length = (5.32 if w.phase == Phase.ASCENT else 3.12) * (0.26 + 0.74 * math.sqrt(power))
    length *= (1 - 0.13 * thin_air) * (1 + 0.022 * math.sin(w.time * 37.0))
    return EnginePlume(power, thin_air, length)


def approach_elapsed(w: World) -> float:
    """逆噴射で到達が遅れた分だけ視点変更も遅らせる。"""
    if w.obstacles.side_view and w.phase in (Phase.RETURN, Phase.DESCENT, *RESULTS):
        return ASCENT_SECONDS + COAST_SECONDS + w.course.progress - APPROACH_AT
    flight = w.time - w.liftoff_time
    if w.phase in RESULTS:
        flight -= w.elapsed
    return flight - APPROACH_AT


def approach_blend(w: World) -> float:
    """横から斜め上への移行率。撮影と操作で同じ方位を使う。"""
    return smooth(approach_elapsed(w) / CAMERA_TURN_SECONDS)


def camera_axes(dx: float, dz: float, yaw: float) -> tuple[float, float]:
    """地上のベクトルを、カメラから見た右と奥の成分に変換する。"""
    cos, sin = math.cos(yaw), math.sin(yaw)
    return dx * cos - dz * sin, -dx * sin - dz * cos


# endregion


# region 飛行状態、飛行の物理演算と回収判定


@dataclass
class GroundDust:
    """逆噴射で巻き上がった砂塵。消火後も横に広がりながら薄くなる。"""

    center: pg.Vector3 = field(default_factory=pg.Vector3)
    flow: float = 0.0
    density: float = 0.0
    age: float = 0.0
    quiet: float = 0.0  # 噴流が地面から離れていた時間（秒）

    def advance(self, w: World, dt: float) -> None:
        """ノズルと地面の距離、推力と向きから砂が舞う位置と濃さを求める。"""
        self.flow = 0.0
        if (
            w.phase == Phase.DESCENT
            and w.thrusting
            and w.rocket.can_fire
            and w.rocket.height < 54.0
        ):
            nozzle, axis = SceneCoordinates.booster_jet(w)
            distance = max(0.0, (nozzle.y - DECK) / max(0.08, -axis.y))
            reach = engine_plume(w).length
            self.flow = w.throttle * (1 - smooth((distance - 0.54) / max(0.01, 1.83 * reach)))
            if self.flow > 0.001:
                point = nozzle + axis * distance
                # 新しい噴流の位置が変わっても、先に巻き上げた砂は急に動かない。
                weight = 1.0 if not self.age else 1 - math.exp(-dt * (3.4 + self.flow))
                self.center = self.center.lerp(point, weight)
        self.quiet = self.quiet + dt if self.flow < 0.002 else 0.0
        tau = 0.13 if self.flow > self.density else 0.86
        self.density += (self.flow - self.density) * (1 - math.exp(-dt / tau))
        if self.density < 0.002 and self.flow < 0.002:
            self.age = self.density = self.quiet = 0.0
        else:
            self.age += dt


ARM_CLOSE_TIME = 0.49  # 回収ピンを受け止めてからロックするまで（秒）


@dataclass
class CatchMotion:
    """接触時の運動を記録し、回収後の機体とアームに同じ荷重を反映する。"""

    vx: float = 0.0
    vz: float = 0.0
    roll: float = 0.0
    pitch: float = 0.0
    load: float = 0.0

    @classmethod
    def from_rocket(cls, r: Rocket) -> CatchMotion:
        """降下速度と水平速度からレールにかかる相対荷重を求める。"""
        down = max(0.0, -r.vy) / landing_rules.CAPTURE_SPEED
        slide = math.hypot(r.vx, r.vz) / landing_rules.SLIDE_LIMIT
        return cls(r.vx, r.vz, r.roll, r.pitch, min(1.0, math.hypot(down, 0.6 * slide)))

    def compression(self, t: float) -> float:
        """接触でレールが沈み、アームが閉じた瞬間に小さく振動する。"""
        if t >= 1.8:
            return 0.0
        sink = -(0.031 + 0.127 * self.load) * math.exp(-4.6 * t) * math.sin(12.7 * t)
        lock = max(0.0, t - ARM_CLOSE_TIME)
        return sink + 0.028 * math.exp(-8.1 * lock) * math.sin(37.0 * lock)

    def settle(self, w: World, dt: float) -> None:
        """横滑りをばねと減衰で受け止め、回収ピンを支点に機体を静止させる。"""
        r, t = w.rocket, w.elapsed
        if t - dt < ARM_CLOSE_TIME <= t:
            w.sound_events.append("lock")
        if t >= 1.8:
            r.x = r.z = r.roll = r.pitch = 0.0
            return
        # 接触直後の横速度を保ち、アームの閉鎖に合わせて中心へ寄せる。
        opening = 1.0 - smooth(t / ARM_CLOSE_TIME)
        slide = t * math.exp(-9.2 * t)
        r.x = w.capture_x * opening + self.vx * slide
        r.z = w.capture_z * opening + self.vz * slide
        # 支点が止まっても機体の下端には慣性が残る。
        sway = math.exp(-3.2 * t)
        phase = 8.7 * t
        tilt = sway * (math.cos(phase) + (3.2 / 8.7) * math.sin(phase))
        kick = -0.46 * sway * math.sin(phase)
        r.roll = self.roll * tilt + self.vx * kick
        r.pitch = self.pitch * tilt + self.vz * kick


@dataclass(frozen=True)
class ArmPass:
    """判定面を通過した瞬間の測定値。地面に衝突するまでの運動とは切り離す。"""

    x: float
    z: float
    down: float
    slide: float
    fuel: float

    def readings(self) -> tuple[tuple[str, float, float, str], ...]:
        """結果画面用の実測値と上限を、判定と同じ定数で返す。"""
        return (
            ("左右", abs(self.x), landing_rules.CAPTURE_X, "m"),
            ("前後", abs(self.z), landing_rules.CAPTURE_Z, "m"),
            ("降下", self.down, landing_rules.CAPTURE_SPEED, "m/s"),
            ("水平", self.slide, landing_rules.SLIDE_LIMIT, "m/s"),
        )


@dataclass
class FlightState:
    """1回の挑戦で使う状態。time は全体、elapsed は現在の段階の経過秒数。"""

    phase: Phase = Phase.READY
    rocket: Rocket = field(default_factory=Rocket)
    time: float = 0.0
    elapsed: float = 0.0
    pad_entry: float = 0.0
    liftoff_time: float = 0.0
    flight_time: float = 0.0
    flight_rate: float = 1.0
    round_number: int = 1
    result: str = ""
    arm_pass: ArmPass | None = None
    missed: str = ""
    catch_speed: float = 0.0
    catch_offset: float = 0.0
    dust: GroundDust = field(default_factory=GroundDust)
    recovery: CatchMotion = field(default_factory=CatchMotion)
    capture_x: float = 0.0
    capture_z: float = 0.0
    thrusting: bool = False
    throttle: float = 0.0
    show_vehicle: bool = True
    paused: bool = False
    sound_events: list[str] = field(default_factory=list)

    @property
    def sun(self) -> tuple[float, float, float]:
        """通常の昼の光を使う。ホームでは日の出の方向を返す。"""
        return (0.0, 0.0, 0.0)

    @property
    def launch_age(self) -> float:
        """発射前の演出は点火直前まで進め、待っている間は離床後の演出を始めない。"""
        if self.phase in PRELAUNCH:
            return min(0.0, self.elapsed - COUNTDOWN_SECONDS)
        return self.time - self.liftoff_time

    def set_throttle(self, power: float) -> None:
        """燃料切れと機体破損を同じフレームの物理・炎・音・計器に反映する。"""
        self.throttle = power if self.rocket.can_fire else 0.0
        self.thrusting = self.throttle > 0.0


class Flight(ABC):
    """機体の運動と発射・回収処理。各モードは状態の初期化と接触処理を定める。"""

    world: World

    def __init__(self) -> None:
        """発射台に機体を準備する。"""
        self.reset()

    @abstractmethod
    def reset(self, round_number: int = 1) -> None:
        """1回の飛行で使う状態を作る。"""

    @abstractmethod
    def check_contacts(self, dt: float) -> None:
        """飛行経路上の障害物を進めて接触を処理する。"""

    def begin_launch(self, *, automatic: bool = False) -> None:
        """発射台に移動する。デモと非表示テストだけカウントダウンで点火する。"""
        w = self.world
        if w.phase != Phase.READY:
            return
        w.pad_entry = w.time
        self.set_phase(Phase.COUNTDOWN if automatic else Phase.PAD)
        w.sound_events.append("vent")
        if not automatic:
            w.sound_events.append("switch")

    def ignite(self) -> None:
        """点火した瞬間を飛行時計の原点にする。待機中の長さは飛行経路に影響しない。"""
        w = self.world
        if w.paused or w.phase not in PRELAUNCH:
            return
        if w.elapsed < COUNTDOWN_SECONDS - DELUGE_LEAD:
            w.sound_events.append("spray")
        w.liftoff_time = w.time
        self.set_phase(Phase.ASCENT)
        w.set_throttle(1.0)
        w.sound_events.append("ignition")

    def begin_descent(self, *, from_return: bool = False) -> None:
        """通常の帰還では機体を引き継ぎ、練習と再挑戦では新しい機体を使う。"""
        if not from_return:
            rocket = Rocket(height=DESCENT_START, vy=-HANDOFF_DESCENT_SPEED, fuel=STAGING_FUEL)
            rocket.burn_engines(RETURN_END - RETURN_BURN_START)
            # 手動回収を直接始める場合も、各モードが用意する障害物と得点を保持する。
            self.reset(self.world.round_number)
            self.world.rocket = rocket
        self.world.flight_rate = 1.0
        self.world.set_throttle(0.0)
        self.set_phase(Phase.DESCENT)

    def set_phase(self, phase: Phase) -> None:
        """段階を変え、段階内の経過時間を初期化する。"""
        if phase in RESULTS:
            self.world.instruments.stop_steering()
        self.world.phase = phase
        self.world.elapsed = 0.0

    def advance_flight(self, dt: float) -> tuple[Phase, float, float, bool]:
        """通常プレイは発射からの秒数、従来モードは高度に応じた倍率で飛行時計を進める。"""
        w = self.world
        craft = w.rocket
        if w.obstacles.side_view:
            previous = w.flight_time
            w.flight_time = side_flight_time(w.time - w.liftoff_time)
            w.flight_rate = (w.flight_time - previous) / dt
            return sample_flight(w.flight_time)

        # 自動帰還の予定経路には終盤の逆噴射が含まれる。燃料切れなら惰性で降下する。
        if w.phase == Phase.RETURN and not craft.can_fire:
            w.flight_rate = flight_clock_rate(craft.height, w.flight_time)
            elapsed = dt * w.flight_rate
            w.flight_time += elapsed
            height, vy = advance_vertical(craft.height, craft.vy, elapsed, 0.0)
            phase = Phase.DESCENT if height <= DESCENT_START else Phase.RETURN
            return phase, height, vy, False
        halfway = w.flight_time + dt * 0.5 * flight_clock_rate(craft.height, w.flight_time)
        w.flight_rate = flight_clock_rate(sample_flight(halfway)[1], halfway)
        cutoff = max(RETURN_BURN_START, w.flight_time) + craft.available_burn()
        w.flight_time = min(RETURN_END, cutoff, w.flight_time + dt * w.flight_rate)
        return sample_flight(w.flight_time)

    def update_launch(self, dt: float, controls: Controls, yaw: float) -> None:
        """段階をまたいでも位置・速度・飛行時計を連続させる。"""
        w = self.world
        craft = w.rocket
        was_thrusting = w.thrusting
        start = w.flight_time
        phase, craft.height, craft.vy, w.thrusting = self.advance_flight(dt)
        # 物理時計の残り燃焼秒数から求めて、フレームごとの丸め誤差を防ぐ。
        # 慣性上昇中と上段分離時は下段のタンクを使わない。
        if start < ASCENT_BURN_TIME:
            remaining = max(0.0, ASCENT_BURN_TIME - w.flight_time)
            craft.fuel = min(craft.fuel, STAGING_FUEL + remaining * ASCENT_FLOW)
        # 従来の自動帰還モード用。横視点ではこの時刻より前に手動飛行へ移る。
        if w.flight_time > RETURN_BURN_START:
            craft.burn_engines(w.flight_time - max(start, RETURN_BURN_START))
        w.set_throttle(1.0 if w.thrusting else 0.0)
        if phase == Phase.RETURN and w.thrusting and not was_thrusting:
            w.sound_events.append("ignition")
        if phase in (Phase.ASCENT, Phase.SEPARATION):
            progress = smooth(w.flight_time / ASCENT_END)
            craft.x = LAUNCH_X + 28 * progress
            craft.z = LAUNCH_Z + 12 * progress
            craft.roll = 5.0 * math.sin(progress * math.pi)
            if phase != w.phase:
                self.set_phase(phase)
            return

        if phase == Phase.DESCENT:
            self.begin_descent(from_return=True)
        elif phase != w.phase:
            self.set_phase(phase)
        self.steer(dt, controls, yaw)
        self.check_contacts(dt)

    def update_freefall(self, dt: float, controls: Controls, yaw: float) -> None:
        """高度に応じた時間倍率で現在の速度を積分する。Space を離しても減速分を保つ。"""
        w = self.world
        r = w.rocket
        clock = APOGEE_AT + w.course.progress
        physics_dt = side_flight_time(clock + dt) - side_flight_time(clock)
        w.flight_time += physics_dt
        w.flight_rate = physics_dt / dt
        power = freefall_throttle(r.vy) if controls.thrust and r.can_fire else 0.0
        burn = r.burn_duration(physics_dt, power)
        r.height, r.vy = advance_approach(r.height, r.vy, physics_dt, burn, power)
        r.burn_engines(burn * power)
        progress = fall_progress(r.height)
        w.course.progress_rate = (progress - w.course.progress) / dt
        w.course.progress = progress
        if r.height <= FINAL_BURN_HEIGHT:
            self.begin_descent(from_return=True)
        w.set_throttle(power)
        self.steer(dt, controls, yaw)
        self.check_contacts(dt)

    def align_for_return(self) -> None:
        """分離後の慣性上昇が終わるところで、機体を回避開始位置にそろえる。"""
        w = self.world
        f = 1 - smooth((w.flight_time - ASCENT_END) / (SEPARATION_END - ASCENT_END))
        w.rocket.x = (LAUNCH_X + 28) * f
        w.rocket.z = (LAUNCH_Z + 12) * f

    def steer_course(self, dt: float, controls: Controls) -> None:
        """回避中は左右だけ、回収中は画面の上を奥として前後左右を操縦する。"""
        w = self.world
        r = w.rocket
        turn = approach_blend(w)
        response = 0.56 + 0.44 * smooth((r.height - 130) / 380)
        forward = controls.forward * turn
        movement = Controls(controls.side * response, forward * response, controls.thrust)
        self.move_horizontal(dt, movement, APPROACH_YAW * turn)
        r.x = clamp(r.x, -62.0, 62.0)
        if turn == 0 and not r.broken:
            r.z = r.vz = r.pitch = 0.0
        else:
            r.z = clamp(r.z, -46.0, 46.0)

    def steer(self, dt: float, controls: Controls, yaw: float) -> None:
        """飛行モードに合った向きと移動範囲で操縦する。"""
        if self.world.obstacles.side_view:
            self.steer_course(dt, controls)
        else:
            self.move_horizontal(dt, controls, yaw)

        r = self.world.rocket
        if not r.can_fire:
            # 画面端で止められた方向の速度を持ち越さない。
            limit_x, limit_z = (62, 46) if self.world.obstacles.side_view else (88, 68)
            if abs(r.x) >= limit_x and r.vx * r.x > 0:
                r.vx = 0.0
            if abs(r.z) >= limit_z and r.vz * r.z > 0:
                r.vz = 0.0
        for pulse in self.world.instruments.pulses:
            pulse.advance(self.world, dt)

    def move_horizontal(self, dt: float, controls: Controls, yaw: float) -> None:
        """画面の向きに合わせた操縦入力と機体の慣性から水平位置を更新する。"""
        w = self.world
        craft = w.rocket
        side, forward = controls.side, controls.forward
        distance = max(1.0, math.hypot(side, forward))
        cos, sin = math.cos(yaw), math.sin(yaw)
        dx = (side * cos - forward * sin) / distance
        dz = (-side * sin - forward * cos) / distance
        authority = w.instruments.steer(w, dx, dz, dt)
        craft.vx, craft.vz = w.instruments.update_stabilizer(
            craft, dx * MOVE_SPEED, dz * MOVE_SPEED, dt * authority
        )
        craft.x = clamp(craft.x + craft.vx * dt, -88, 88)
        craft.z = clamp(craft.z + craft.vz * dt, -68, 68)

    def update_descent(self, dt: float, controls: Controls, yaw: float) -> None:
        """手動回収時の推力と重力を反映し、塔と箸の位置で判定する。"""
        w = self.world
        craft = w.rocket
        power = manual_throttle(craft) if controls.thrust and craft.can_fire else 0.0
        burn = craft.burn_duration(dt, power)
        height, vy = advance_approach(craft.height, craft.vy, dt, burn, power)
        # 箸を通り抜けたら、次の接触面はアームの下の地面になる。
        boundary = GROUND_CONTACT if w.missed or craft.height < 0 else 0.0
        crossed = height <= boundary
        remaining = 0.0
        if crossed:
            # 判定面に到達した瞬間までだけ進め、最後の燃料と速度の両方を正確に残す。
            low, high = 0.0, dt
            for _ in range(18):
                mid = (low + high) / 2
                y, _ = advance_approach(craft.height, craft.vy, mid, min(burn, mid), power)
                if y > boundary:
                    low = mid
                else:
                    high = mid
            remaining = dt - high
            dt = high
            burn = min(burn, dt)
            _, vy = advance_approach(craft.height, craft.vy, dt, burn, power)
            height = boundary

        craft.burn_engines(burn * power)
        w.set_throttle(power)
        self.steer(dt, controls, yaw)
        craft.height, craft.vy = height, vy
        self.check_contacts(dt)
        if w.phase == Phase.BREAKUP:
            return
        if landing_rules.hits_tower(craft.x - TOWER_X, craft.z, craft.height):
            self.crash("タワーに接触した")
        elif crossed and boundary == GROUND_CONTACT:
            # アームを通り過ぎてからの燃料切れで失敗理由を上書きしない。
            fuel = w.arm_pass.fuel if w.arm_pass else craft.fuel
            if fuel <= 0:
                self.crash("燃料切れで地面に衝突した")
            else:
                self.crash(w.missed or "地面に衝突した")
        elif crossed:
            # 箸の高さで判定する。外した場合は理由を保存して地面まで落下させる。
            w.arm_pass = ArmPass(
                craft.x, craft.z, -craft.vy, math.hypot(craft.vx, craft.vz), craft.fuel
            )
            reason = landing_rules.miss_reason(*capture_conditions(craft), slide=w.arm_pass.slide)
            if reason is None:
                # ④が未実装の間だけ、半径4 m・合成速度6 m/sの簡易回収で一周できる。
                distance = math.hypot(craft.x, craft.z)
                speed = math.hypot(craft.vx, craft.vy, craft.vz)
                reason = "" if distance <= 4 and speed <= 6 else "簡易回収の範囲外"
            w.missed = reason
            if not w.missed and not craft.broken:
                # 最後の一滴で減速しきった場合も、位置と速度が合えば回収できる。
                self.capture()
                return
            if remaining > 0:
                self.update_descent(remaining, controls, yaw)

    def capture(self) -> None:
        """接触時の値を保存してアームを閉じる。"""
        w = self.world
        craft = w.rocket
        w.catch_speed = -craft.vy
        w.catch_offset = math.hypot(craft.x, craft.z)
        w.recovery = CatchMotion.from_rocket(craft)
        w.capture_x, w.capture_z = craft.x, craft.z
        craft.height = 0
        craft.vx = craft.vy = craft.vz = 0.0
        w.set_throttle(0.0)
        self.set_phase(Phase.CAPTURED)
        w.sound_events.extend(("pin", "capture"))

    def crash(self, reason: str) -> None:
        """失敗の理由を保存し、担当②へ一度だけ通知する。"""
        w = self.world
        if w.phase not in (Phase.RETURN, Phase.DESCENT, Phase.BREAKUP):
            return
        w.result = reason
        w.set_throttle(0.0)
        self.set_phase(Phase.CRASH)
        w.damage.spawn_explosion(w)
        w.sound_events.append("impact")
        if w.damage.released > 0:
            w.sound_events.append("explosion")


# endregion


# region ホーム画面の視点と光源


def home_sun(world: World) -> Point:
    """球面の接線よりわずかに高い位置を太陽の方向にする。"""
    dip = math.acos(EARTH_RADIUS_M / (EARTH_RADIUS_M + world.rocket.height))
    altitude = -dip + 0.009 + 0.003 * math.sin(world.time * 0.19)
    a = math.radians(8.45)
    return (
        -math.sin(a) * math.cos(altitude),
        math.sin(altitude),
        -math.cos(a) * math.cos(altitude),
    )


def home_view(world: HomeFlight) -> tuple[pg.Vector3, float, float, float, float]:
    """カメラを緩やかに周回させ、傾いた画面の右側に機体を収める。"""
    t = world.time
    world.rocket.pitch = 11.0 + 1.6 * math.sin(t * 0.17)
    world.rocket.roll = 30.5 + 1.4 * math.sin(t * 0.26)
    pitch = 10.6 + 0.75 * math.sin(t * 0.18) + 0.64 * world.look.y
    yaw = 12.3 + 3.4 * math.sin(t * 0.13) + 0.94 * world.look.x
    bank = 11.3 + 1.85 * math.sin(t * 0.14)
    distance = 10.28 + 0.19 * math.cos(t * 0.225)
    back = pg.Vector3(0, 0, 1).rotate_x(-pitch).rotate_y(yaw)
    right = pg.Vector3(1, 0, 0).rotate_y(yaw).rotate(bank, back)
    up = back.cross(right)
    target = SceneCoordinates.vehicle_center(world) - right * (0.228 * distance)
    target += (
        up * (0.01 + 0.08 * math.sin(0.29 * t) - 0.052 * world.look.y)
        + right * 0.059 * world.look.x
    )
    return target, math.radians(pitch), math.radians(yaw), distance, bank


# endregion


# region シーンとカメラの描画


class Scene(SceneCoordinates):
    """PygameウィンドウのOpenGLコンテキストで描く。"""

    course: SideDisplay

    def __init__(
        self,
        size: tuple[int, int],
        home_flight: HomeFlight,
        world_factory: Callable[..., World],
        quality: Quality = Quality.HIGH,
    ) -> None:
        """共通のテクスチャと立体モデルを一度だけ読み込む。"""
        self.quality = quality
        self.output_size = size
        self.size = quality.render_size(size)
        self.home_flight = home_flight
        self.world_factory = world_factory
        self.earth = EarthRenderer(home_flight.weather.layer_heights())
        pg.event.pump()
        self.lens = CameraFinish(self.size)
        self.flow: SmokeGrid | None = None
        self.flow_checked = False
        self.prepare_smoke()
        self.fumes = 0
        if self.flow:
            # 初回の衝突フレームでシェーダーのコンパイルが起きないようにする。
            self.flow.update(home_flight.damage, 1.0 / SmokeGrid.HZ, self.earth.noise)
        self.finish = HullFinish()
        self.concrete = gl_texture(pg.image.load(FIG_DIR / "concrete.jpg"))
        self.water = gl_texture(pg.image.load(FIG_DIR / "water.jpg"))
        self.soft = gl_texture(make_soft_light(), False)
        self.cloud_maps = [gl_texture(make_cloud_map(i), False) for i in (14, 35, 79)]
        self.eye = pg.Vector3()
        self.close_up = False
        self.right, self.up, self.forward = (
            pg.Vector3(1, 0, 0),
            pg.Vector3(0, 1, 0),
            pg.Vector3(0, 0, -1),
        )
        self.hud_texture = gl_texture(pg.Surface((1, 1)), False, False)
        self.hud_size = (1, 1)
        self.site = SiteLighting()
        pg.event.pump()
        self.site_prepared = False
        self.water_model = self.compile(self.build_water)
        chart = pg.image.load(FIG_DIR / "coast.png")
        self.chart = gl_texture(chart, False)
        # R は地盤と樹冠を含む標高、G は植生、B は明るさ、A は斜面と樹木による日陰。
        belt = zlib.decompress((FIG_DIR / "site_habitat.zlib").read_bytes())
        self.habitat = gl_texture(pg.image.frombytes(belt, (1024, 1024), "RGBA"), False)
        self.shore_model = self.compile(lambda: lowland(belt))
        pg.event.pump()
        self.harbor_model = self.compile(launch_complex)
        self.marker = self.compile(safety_cone)
        self.masts = [self.compile(partial(light_mast, 0.0, 0.0, h)) for _, _, h in MASTS]
        self.bays = [self.compile(partial(tower_bay, a, b)) for a, b in TOWER_BAYS]
        self.legs = [self.compile(partial(mount_support, i)) for i in range(6)]
        self.table = self.compile(mount_table)
        self.scrap = {
            name: self.compile(partial(debris_mesh, name))
            for name in ("tank", "cap", "motor", "beam", "panel", "stone")
        }
        self.broken_ground = self.compile(broken_deck)
        self.arm_model = self.compile(catch_arm)
        self.carriage_model = self.compile(carriage)
        self.supply_model = self.compile(supply_arm)
        self.rear_model = self.compile(rear_coupler)
        self.silhouette = self.compile(shadow_stack)
        bell = self.compile(engine_bell)
        simple_bell = self.compile(distant_bell)
        self.engines_flight = (
            simple_bell,
            self.compile(lambda: engine_cluster(simple_bell, False)),
        )
        self.engines_close = (bell, self.compile(lambda: engine_cluster(bell, True)))
        self.grid = self.compile(grid_fin)
        self.booster_shell = self.compile(booster_skin)
        self.booster_model = self.compile(booster_hardware)
        self.fractured = [
            (
                self.compile(partial(split_shell, i)),
                self.compile(partial(booster_hardware, i)),
            )
            for i in range(len(FRACTURES) - 1)
        ]
        self.staging_ring = self.compile(hot_stage_ring)
        self.ship_shell = self.compile(ship_skin)
        self.upper_model = self.compile(lambda: ship_hardware(bell))
        self.upper_flight = self.compile(lambda: ship_hardware(simple_bell))
        self.obstacle_models = {
            kind: self.compile(partial(obstacle_model, kind)) for kind in MODEL_SIZE
        }
        self.wing = self.compile(bird_wing)
        gl_clear_color(0.112, 0.17, 0.23, 1)
        gl_blend_func(0x0302, 0x0303)

    @staticmethod
    def compile(draw: Callable[[], None]) -> int:
        """静的モデルを一度作り、毎フレーム呼び出せるようにする。"""
        index = gl_gen_lists(1)
        if not index:
            raise RuntimeError("OpenGL互換コンテキストでモデルを確保できません。")
        gl_new_list(index, 0x1300)
        draw()
        gl_end_list()
        return index

    def reflect_site(self, center: Point, landing: bool) -> tuple[Point, int]:
        """発射位置と回収位置から実際の塔、アーム、海と空を6方向に一度だけ描く。"""
        size = min(256, *self.size)
        name = U()
        gl_gen_texture(1, ct.byref(name))
        gl_bind_texture(GL_CUBE, name.value)
        for axis in (0x2802, 0x2803, 0x8072):
            gl_parameter(GL_CUBE, axis, 0x812F)
        gl_parameter(GL_CUBE, 0x2800, 0x2601)
        # キューブマップの面方向と上向き。真上と真下はZ軸で姿勢を固定する。
        faces = (
            ((1, 0, 0), (0, -1, 0)),
            ((-1, 0, 0), (0, -1, 0)),
            ((0, 1, 0), (0, 0, 1)),
            ((0, -1, 0), (0, 0, -1)),
            ((0, 0, 1), (0, -1, 0)),
            ((0, 0, -1), (0, -1, 0)),
        )
        env = self.world_factory(
            phase=Phase.DESCENT if landing else Phase.ASCENT, show_vehicle=False
        )
        self.eye = pg.Vector3(center)
        self.site.update_shadow(self, env, self.pad_pose(env))
        gl_viewport(0, 0, size, size)
        gl_matrix(GL_PROJECTION)
        gl_identity()
        gl_frustum(-0.04, 0.04, -0.04, 0.04, 0.04, 395)
        gl_matrix(GL_MODELVIEW)
        for i, (direction, vertical) in enumerate(faces):
            self.right, self.up, self.forward = gl_look_at(
                self.eye, self.eye + pg.Vector3(direction), vertical=vertical
            )
            gl_clear(0x4100)
            gl_disable(GL_DEPTH)
            gl_disable(GL_BLEND)
            gl_depth_mask(False)
            self.earth.draw(
                (center[0] / UNIT, (center[1] - DECK) / UNIT + PAD_ELEVATION, center[2] / UNIT),
                self.forward,
                self.right,
                self.up,
                1.0,
                math.pi / 2,
                0.0,
            )
            gl_depth_mask(True)
            gl_enable(GL_DEPTH)
            self.site.draw_water(self, env)
            self.draw_launch_site(env)
            gl_bind_texture(GL_CUBE, name.value)
            gl_upload(GL_FACE_X + i, 0, GL_RGBA, size, size, 0, GL_RGBA, GL_UNSIGNED_BYTE, None)
            self.lens.copy(GL_FACE_X + i, 0, 0, 0, 0, 0, size, size)
        try:
            gl_extension("GenerateMipmap", None, U)(GL_CUBE)
            gl_parameter(GL_CUBE, 0x2801, 0x2703)
        except (RuntimeError, AttributeError):
            gl_parameter(GL_CUBE, 0x2801, 0x2601)
        gl_bind_texture(GL_CUBE, 0)
        return center, name.value

    def build_water(self) -> None:
        """海面の奥行きを書き込み、波打ち際で地形と交差させる。"""
        gl_bind_texture(GL_TEXTURE, self.water)
        gl_normal(0, 1, 0)
        # 近海は実際に上下する格子。水平線側で間隔を広げる。
        coords = [
            i * 0.55 + math.copysign(max(0, abs(i) - 63) ** 2 * 0.04, i) for i in range(-115, 116)
        ]
        for a, b in pairwise(coords):
            gl_begin(GL_QUAD_STRIP)
            for x in coords:
                gl_vertex(x, SEA_LEVEL, a)
                gl_vertex(x, SEA_LEVEL, b)
            gl_end()

    def prepare_smoke(self) -> None:
        """軽量設定では計算シェーダーを使わず、簡易版の煙を描く。"""
        if self.quality is not Quality.LIGHT and self.lens.available and not self.flow_checked:
            self.flow_checked = True
            self.flow = SmokeGrid.create()

    def resize(self, screen: tuple[int, int], quality: Quality) -> None:
        """同じ飛行と3Dモデルを維持し、描画先だけを作り直す。"""
        self.quality = quality
        self.output_size = screen
        size = quality.render_size(screen)
        if size != self.size:
            self.size = size
            self.lens.resize(size)
        self.prepare_smoke()

    def set_view(self, world: World, camera: Camera) -> None:
        """シーンの段階に合わせてビューと投影を設定する。"""
        craft = world.rocket
        flight = world.phase in LAUNCH_PHASES
        ready = world.phase == Phase.READY
        high_crash = world.phase == Phase.CRASH and craft.height > DESCENT_START + 15
        catching = world.phase == Phase.CAPTURED
        pan = smooth(world.elapsed / 1.8) if catching else 0
        yaw = camera.yaw + 0.60 * pan
        pitch = camera.pitch + 0.13 * pan
        distance = camera.distance - 14.0 * pan
        target = pg.Vector3(0, 3.0 - 4.58 * pan, 0)
        approach_pose = world.phase in (Phase.DESCENT, Phase.RETURN) or high_crash
        if approach_pose and pitch < 0.8:
            above = max(0.0, min(craft.height, DESCENT_START) * UNIT - 7)
            target.y += above * 0.53
            distance += min(24, above * 0.94)
        if ready:
            yaw += 0.085 * math.sin(world.time * 0.15)
        if ready or flight or high_crash:
            follow = smooth((craft.height - DESCENT_START) / 1260) if approach_pose else 1.0
            tracked = self.vehicle_center(world) - pg.Vector3(0, 0.33, 0)
            tracking_distance = camera.distance * 0.50
            pad_view = follow * (1 - smooth((craft.height - 5) / 115))
            pitch += 0.019 * pad_view
            yaw += 0.084 * pad_view
            tracked += pg.Vector3(-0.51, 0.38, 0) * pad_view
            tracking_distance += 3.12 * pad_view
            # 火炎が伸びるときだけ引き、上下段を切らずに噴射も見せる。
            if world.phase == Phase.ASCENT:
                plume = smooth((craft.height - LAUNCH_HEIGHT) / 34) * (
                    1 - smooth((world.flight_time - ASCENT_BURN_TIME) / 4)
                )
                tracked.y -= plume * 0.97
                tracking_distance += plume * 3.65
            if flight or high_crash:
                descent_angle = smooth((craft.height - 5_000) / 49_000)
                high = smooth((craft.height - 260) / 5700)
                split = self.separation_time(world)
                shot = smooth(split / 1.7) * (1 - smooth((split - 1.9) / 2.2))
                solo = smooth((split - 2.18) / 2.0)
                tracked.y -= solo * 1.24
                tracking_distance *= 1 - 0.23 * solo
                yaw = camera.tracking_yaw(craft.height, follow)
                pitch += follow * high * (-0.235 + 0.39 * descent_angle)
                tracked += pg.Vector3(shot * 1.36, shot * 0.92, shot * 0.10)
                tracking_distance += shot * 4.5
            target = target.lerp(tracked, follow)
            distance = distance + (tracking_distance - distance) * follow
        if approach_pose:
            # 塔へ視点を下げる間も、減速中の機体を画面上部に収める。
            craft_top = self.vehicle_y(world) + 1.2
            # 高空では分離後の距離を保ち、操縦へ入るときに画面上部を広く取る。
            top_slope = (0.59 + 0.21 * smooth((craft.height - 700) / 1400)) * math.tan(FOV / 2)
            distance = max(distance, min(54.0, (craft_top - target.y) / top_slope))
            target.y = max(target.y, craft_top - distance * top_slope)
        if camera.cinema:
            target, pitch, yaw, distance = cinema_view(world)
        self.framing = 0.0
        bank = 0.0
        if world is self.home_flight:
            target, pitch, yaw, distance, bank = self.home_flight.view()
        elif world.obstacles.side_view:
            target, pitch, yaw, distance, self.framing = world.course.view(world)
        # 地上で下から見上げるとき、カメラを岸壁の上に保つ。
        horizon = (GROUND_HEIGHT * UNIT + 0.17 - target.y) / distance
        pitch = max(pitch, math.asin(clamp(horizon, -1, 0.9999)))
        horizontal = distance * math.cos(pitch)
        self.eye = target + pg.Vector3(
            math.sin(yaw) * horizontal, math.sin(pitch) * distance, math.cos(yaw) * horizontal
        )
        width, height = self.size
        gl_viewport(0, 0, width, height)
        gl_matrix(GL_PROJECTION)
        gl_identity()
        top = 0.11 * math.tan(FOV / 2)
        right = top * width / height
        # 投影範囲を下へずらし、水平なカメラのまま障害物の進入側を広く見せる。
        gl_frustum(-right, right, -top * (1 + self.framing), top * (1 - self.framing), 0.11, 395)
        gl_matrix(GL_MODELVIEW)
        self.right, self.up, self.forward = gl_look_at(self.eye, target, bank)

    def draw(self, world: World, camera: Camera) -> None:
        """地球、発射場、機体を描いた後に各担当の3D描画を呼び出す。"""
        if world.phase == Phase.READY and world.obstacles.side_view:
            self.home_flight.time = world.time
            world = self.home_flight
        self.fumes = 0
        if (
            world.phase == Phase.CRASH
            and world.elapsed < world.damage.duration
            and self.quality is not Quality.LIGHT
            and self.flow
        ):
            self.fumes = self.flow.update(world.damage, world.elapsed, self.earth.noise)
        self.set_view(world, camera)
        self.close_up = self.eye.distance_to(self.vehicle_center(world)) < 10.0
        if not self.site_prepared:
            # ドライバが初回描画時にシェーダーを最適化する間、地形の一部が欠ける
            # 場合がある。起動時だけ裏画面で描画を完了してから本描画に入る。
            gl_enable(GL_DEPTH)
            gl_disable(GL_TEXTURE)
            gl_disable(GL_BLEND)
            finish = bind("Finish", None)
            for _ in range(2):
                gl_clear(0x4100)
                self.draw_launch_site(world)
                finish()
                self.site.key = ()
            self.reflections = (
                self.reflect_site((PAD_X, 0.24, PAD_Z), False),
                self.reflect_site((0, -1.26, 0), True),
            )
            self.set_view(world, camera)
            self.site_prepared = True
        gl_clear(0x4100)
        gl_disable(GL_BLEND)
        gl_disable(GL_TEXTURE)
        altitude = world.rocket.height - GROUND_HEIGHT
        # 近距離は同じ投影を共有する。先に不透明な敷地の奥行きを確定し、
        # 海・空の計算を、塔や地面の陰になる画素では省く。
        ground_first = world.rocket.height <= 230.0
        if ground_first:
            gl_enable(GL_DEPTH)
            self.draw_launch_site(world)
        else:
            gl_disable(GL_DEPTH)
        gl_depth_mask(False)
        world.weather.draw_clouds(world, self)
        gl_depth_mask(True)
        gl_enable(GL_DEPTH)
        if ground_first:
            self.site.draw_water(self, world)
        elif altitude < 2150 or self.forward.y < -0.66:
            self.draw_coast(world)
        if world.show_vehicle:
            self.draw_vehicle(world)
            if world.phase in (Phase.RETURN, Phase.DESCENT) and world.damage.marks:
                self.draw_torn_plates(world)
        if world.damage.air:
            self.draw_fragments(world)
        if world.phase in (Phase.RETURN, Phase.DESCENT, Phase.BREAKUP):
            world.obstacles.draw_obstacles(world, self)
        self.draw_atmosphere(world)
        if world.phase == Phase.RETURN and world.obstacles.side_view:
            self.course.foreground(self, world)
        self.lens.develop(self, world, altitude)

    def draw_fragments(self, w: World, shadow: bool = False) -> None:
        """塗装面、配管、エンジンと小片を衝突判定と共通の重心・姿勢で描く。"""
        air = w.damage.air
        if air is None:
            return
        gl_push()
        gl_translate(0, air.shift(w), 0)
        if not shadow:
            self.finish.prepare_steel(self, w)
        for part in air.parts:
            gl_push()
            part.pose_matrix()
            i = part.section
            if i >= 0:
                shell, fittings = self.fractured[i]
                gl_scale(HULL_SCALE, HULL_SCALE, HULL_SCALE)
                gl_translate(0, -0.5 * (FRACTURES[i] + FRACTURES[i + 1]), 0)
                if shadow:
                    gl_call(shell)
                    gl_call(fittings)
                else:
                    self.finish.paint_body(shell, fittings, self, w, engines=i == 0)
            else:
                gl_scale(*(part.half * 2))
                gl_call(self.scrap[part.kind])
            gl_pop()
        if not shadow:
            self.finish.use(0)
        gl_pop()

    def draw_rupture(self, w: World) -> None:
        """破断時に吹き出すガスは、発生時の速度を保ちながら気流に取り残される。"""
        a = w.damage.air
        if a is None:
            return
        t = a.time
        dy = Vec(0, a.shift(w), 0)
        fuel = smooth(w.rocket.fuel / (STAGING_FUEL * 0.12))
        haze = clamp(air_density(w.rocket.height) / 0.74, 0.04, 1.0)
        gl_bind_texture(GL_TEXTURE, self.soft)
        if t < 0.36:
            center = a.flash + dy + a.base_velocity * t
            gl_blend_func(0x0302, 1)
            size = 1.65 + t * 10.0
            strength = (1.0 - smooth(t / 0.36)) * (0.23 + 0.77 * fuel)
            self.billboard(center, size, size, (1.0, 0.38, 0.08), strength)
            self.billboard(center, size * 0.72, size * 0.54, (1.0, 0.91, 0.65), strength)
            gl_blend_func(0x0302, 0x0303)
        for p in a.heavy:
            if p.landed and t - p.impact_time > 1.6:
                continue
            hot = p.section in (0, 2, 4) and fuel > 0.0
            gl_bind_texture(GL_TEXTURE, self.cloud_maps[p.section % len(self.cloud_maps)])
            previous = None
            for when, origin, vel in reversed(p.trace):
                age = t - when
                if age > 1.47:
                    break
                k = 1.52 * haze
                point = origin + dy + vel * (-math.expm1(-k * age) / k)
                phase = (p.section + when) * 15.0
                point += Vec(math.sin(phase), math.cos(phase * 0.67), math.cos(phase)) * (
                    0.03 + 0.38 * age
                )
                width = (0.18 + 0.84 * age) * (0.95 + 0.16 * math.sin(phase * 1.65))
                strength = (1.0 - smooth(age / 1.47)) * haze
                strength *= 0.29 + 0.71 * (1.0 - smooth((when - 1.0) / 4.6))
                if previous is not None:
                    diff = previous - point
                    density = 0.31 if hot else 0.19
                    ash = (0.25, 0.224, 0.215) if hot else (0.88, 0.93, 0.95)
                    self.billboard(
                        (previous + point) * 0.5,
                        width,
                        width * 1.68 + 1.72 * abs(diff.dot(self.up)),
                        ash,
                        strength * density,
                    )
                previous = point
            if hot and t < 3.21 and not p.landed:
                gl_blend_func(0x0302, 1)
                gl_bind_texture(GL_TEXTURE, self.soft)
                for when, origin, vel in reversed(p.trace):
                    age = t - when
                    if age > 0.28:
                        break
                    point = origin + dy + vel * (-math.expm1(-1.7 * age) / 1.7)
                    heat = fuel * (1.0 - smooth(when / 3.21)) * (1.0 - smooth(age / 0.28))
                    size = 0.19 + 0.21 * math.sin(when * 29.0 + p.section) ** 2
                    self.billboard(point, size, size * 1.9, (1.0, 0.32, 0.026), heat)
                    self.billboard(
                        point, size * 0.41, size * 0.64, (1.0, 0.75, 0.21), heat * 0.84
                    )
                gl_blend_func(0x0302, 0x0303)
        gl_bind_texture(GL_TEXTURE, self.soft)
        for when, origin, force in a.glints:
            age = t - when
            size = 0.32 + age * (0.86 + force * 2.4)
            self.billboard(
                origin + Vec(0, 0.24 * size, 0),
                size,
                0.6 * size,
                (0.43, 0.39, 0.34),
                force * (1.0 - smooth(age)),
            )

    def draw_peeled_skin(self, w: World) -> None:
        """被弾点の縁に薄い曲面を立て、残った付け根を支点に風でわずかに揺らす。"""
        damage = w.damage
        wear = 1 - w.rocket.durability / 100
        if not damage.marks or wear < 0.10:
            return
        pressure = 0.5 * air_density(w.rocket.height) * w.rocket.vy**2
        wind = smooth(pressure / 30000)
        gl_disable(GL_TEXTURE)
        for index, (x, y, z, radius) in enumerate(damage.marks):
            seam = math.atan2(x, z)
            bend = smooth((wear - 0.06) / 0.84)
            exposed = (
                smooth((w.time - damage.struck_at) / 0.12)
                if index == len(damage.marks) - 1
                else 1
            )
            for edge in range(1 + int(2.7 * wear)):
                seed = index * 2.19 + edge * 4.33
                side = -1 if (index + edge) % 2 else 1
                hinge = seam + side * (0.17 + 0.18 * edge + 0.14 * math.sin(seed))
                half = 0.076 + 0.11 * (0.5 + 0.5 * math.cos(2.51 * seed))
                start = y - 0.69 * radius + math.sin(seed)
                length = radius * (0.8 + 0.91 * bend + 0.47 * math.sin(seed * 3.2))
                flutter = (0.04 + 0.08 * bend) * wind * math.sin(w.time * 29 + seed)
                lift = (0.12 + 1.19 * bend + flutter) * exposed * (0.91 + 0.24 * math.cos(seed))
                # 単色の板に見えないよう、折れ曲がるたびに鋼の反射と焦げた裏面を切り替える。
                gl_begin(GL_QUAD_STRIP)
                for section, growth in ((0.0, 0.0), (0.36, 0.13), (0.82, 0.92), (1.0, 1.0)):
                    for sign in (-1, 1):
                        ragged = math.sin(5 * seed + sign * 1.7)
                        theta = hinge + sign * half * (1 - 0.29 * section) + side * 0.12 * growth
                        rim = RADIUS_M + 0.036 + lift * growth * (1 + 0.3 * ragged)
                        along = start + length * section * (1 + 0.21 * ragged * section)
                        glint = max(0, math.cos(theta - 0.6 + 3 * section + seed + flutter)) ** 6
                        value = 0.15 + 0.57 * glint + 0.072 * sign
                        if section == 1:
                            value = 0.48 + 0.38 * glint
                        gl_color(value, value * 0.97, value * 0.95 + 0.03, 1.0)
                        gl_vertex(
                            math.sin(theta) * rim,
                            clamp(along, SKIRT_Y + 0.4, RING_Y - 1.0),
                            math.cos(theta) * rim,
                        )
                gl_end()
        gl_enable(GL_TEXTURE)

    def draw_torn_plates(self, w: World) -> None:
        """被弾地点から外板を散らす。機体と同じ慣性を持つ破片が気流に遅れて上方へ抜ける。"""
        hit = w.damage
        elapsed = w.time - hit.struck_at
        wear = 1.0 - w.rocket.durability / 100
        count = 4 + hit.lost // 3 + round(8 * wear)
        lifetime = 1.32 + 0.28 * wear
        if not 0 <= elapsed < lifetime:
            return
        point = hit.strike_point + pg.Vector3(0, self.vehicle_y(w), 0)
        air = math.exp(-max(w.rocket.height, 0.0) / 8300.0)
        speed = abs(w.rocket.vy) * UNIT
        for i in range(count):
            t = elapsed - i * 0.018
            if t <= 0:
                continue
            a = i * 2.39996
            resistance = 0.15 + air * (0.46 + 0.31 * math.cos(a))
            travel = -math.expm1(-resistance * t) / resistance
            spread = travel * (1.28 + 2.87 * math.sin(i * 1.17) ** 2)
            v = point + pg.Vector3(math.cos(a), math.sin(a), math.sin(2.7 * a)) * spread
            v.y += speed * (t - travel)
            if v.y < DECK + 0.06:
                continue
            scale = (0.065 + (0.116 + 0.063 * wear) * math.cos(i * 1.58) ** 2) * (
                1 - smooth((elapsed / lifetime - 0.64) / 0.36)
            )
            gl_push()
            gl_translate(*v)
            gl_rotate(57 * i + 385 * t, 0, 1, 0)
            gl_rotate(29 * i - 270 * t, 0, 0, 1)
            gl_scale(scale, 0.108 * scale, 0.58 * scale)
            gl_call(self.scrap["panel"])
            gl_pop()

    def draw_coast(self, world: World) -> None:
        """上空から見た発射場を飛行高度に合わせて縮小し、遠方でのちらつきを抑える。"""
        height = world.rocket.height
        # 機体を追うカメラ用に圧縮した分だけ、地表の描画時に視点の高度を戻す。
        shift = height * UNIT - self.display_y(height)
        if shift <= 0.0:
            self.site.draw_water(self, world)
            self.draw_launch_site(world)
            return

        gl_matrix(GL_PROJECTION)
        gl_push()
        gl_identity()
        near = max(0.11, shift * 0.46 - 8.0)
        top = near * math.tan(FOV / 2)
        right = top * self.size[0] / self.size[1]
        gl_frustum(
            -right, right, -top * (1 + self.framing), top * (1 - self.framing), near, shift + 395
        )
        gl_matrix(GL_MODELVIEW)
        gl_push()
        gl_translate(0, -shift, 0)
        original_eye = self.eye
        self.eye = original_eye + pg.Vector3(0, shift, 0)
        try:
            self.site.draw_water(self, world)
            self.draw_launch_site(world)
        finally:
            self.eye = original_eye
            gl_pop()
            gl_matrix(GL_PROJECTION)
            gl_pop()
            gl_matrix(GL_MODELVIEW)
        # 地上と機体は投影範囲が異なるため、奥行き情報を共有しない。
        gl_clear(0x0100)

    @staticmethod
    def pad_pose(world: World) -> tuple[float, float, float, float]:
        """給油系の退避量、回収装置の待機高さ、箸の閉じ具合と荷重による変位を返す。"""
        if world.phase == Phase.READY:
            clear = 0.0
        elif world.phase in PRELAUNCH:
            clear = smooth((world.elapsed - 0.92) / 1.13)
        elif world.phase == Phase.ASCENT:
            # 早い点火でも給油アームを瞬間移動させずに退避させる。
            ready = smooth((world.liftoff_time - world.pad_entry - 0.92) / 1.13)
            clear = ready + (1.0 - ready) * smooth(world.elapsed / 0.30)
        else:
            clear = 1.0
        parked = 0.0
        if world.phase in (Phase.READY, *PRELAUNCH, Phase.ASCENT):
            parked = 1.0 - smooth((world.flight_time - 4.0) / 7.0)
        close = smooth(world.elapsed / ARM_CLOSE_TIME) if world.phase == Phase.CAPTURED else 0.0
        return clear, parked, close, Scene.suspension(world)

    def draw_wreckage(self, world: World) -> None:
        """光源とプレイヤーの両方から、同じ位置と姿勢の破片を描く。"""
        w = world.damage
        age = world.elapsed
        radius = w.crater * smooth(age / 0.21)
        if radius > 0.002:
            gl_push()
            gl_translate(*w.center)
            gl_scale(radius, min(1.09, radius), radius)
            gl_call(self.broken_ground)
            gl_pop()
        for piece in w.pieces:
            if age < piece.release:
                continue
            gl_push()
            gl_translate(*piece.pos)
            gl_rotate(piece.yaw, 0, 1, 0)
            gl_rotate(-piece.tilt, 0, 0, 1)
            gl_scale(*piece.scale)
            gl_call(self.scrap[piece.model])
            gl_pop()

    def draw_fittings(self, world: World) -> None:
        """衝突点に近い照明柱を傾け、周囲のコーンを外向きに転がす。"""
        crash = world.phase == Phase.CRASH
        hit = world.damage
        for (x, z, _), model in zip(MASTS, self.masts):
            gl_push()
            gl_translate(x, DECK, z)
            if crash:
                dx, dz = x - hit.center.x, z - hit.center.z
                distance = math.hypot(dx, dz)
                # 照明柱は離れた場所でも揺れる。根元が曲がるのは衝突点の近くだけ。
                age = max(0.0, world.elapsed - 0.026 * distance)
                load = hit.damage_at(x, z)
                sway = (hit.severity + hit.fire) * (1.0 - smooth(distance / 13.0))
                angle = 85.0 * smooth(age / 1.16) * load**1.35
                angle += 9.0 * sway * math.sin(8.1 * age) * math.exp(-1.82 * age)
                gl_rotate(angle, dz if distance > 0.001 else 1.0, 0, -dx)
            gl_translate(0, -DECK, 0)
            gl_call(model)
            gl_pop()
        for index, (x, z) in enumerate(MARKERS):
            gl_push()
            gl_translate(x, DECK, z)
            if crash:
                dx, dz = x - hit.center.x, z - hit.center.z
                t = max(0.0, world.elapsed - 0.028 * math.hypot(dx, dz))
                force = hit.damage_at(x, z) * (0.74 + 0.25 * math.sin(7.1 * index))
                gust = 1.0 - math.exp(-3.36 * t)
                bearing = math.atan2(dz, dx) + 0.128 * math.cos(1.77 * index)
                travel = force * gust * 2.15
                rise = max(0.0, force * t - 0.5 * GRAVITY * UNIT * t * t)
                tipped = smooth(force * 6.0) * smooth(t / 0.49)
                gl_translate(
                    math.cos(bearing) * travel, rise + tipped * 0.027, math.sin(bearing) * travel
                )
                gl_rotate(-math.degrees(bearing), 0, 1, 0)
                gl_rotate(-tipped * (90.0 + 360.0 * round(force)), 0, 0, 1)
            gl_call(self.marker)
            gl_pop()

    def draw_tower(self, pose: tuple[float, float, float, float], world: World) -> None:
        """塔、発射台、腕の各表示リストを、物理更新で得た姿勢で描く。"""
        frame = world.damage.frame if world.phase == Phase.CRASH else None
        self.draw_building_parts(pose, frame)
        self.draw_fittings(world)
        if frame:
            self.draw_wreckage(world)

    def draw_building_parts(
        self, pose: tuple[float, float, float, float], frame: PadFailure | None
    ) -> None:
        """表示用と影用で同じ変換を使い、壊れた鉄骨を二重に描画しない。"""
        clear, parked, close, compression = pose
        parts = frame.parts if frame else {}

        def place(key: str) -> None:
            """現在の座標系を退避し、外れた構造物には落下中の姿勢を適用する。"""
            gl_push()
            if key in parts:
                parts[key].transform()

        for i, model in enumerate(self.bays):
            place(f"bay{i}")
            gl_call(model)
            gl_pop()
        for i, model in enumerate(self.legs):
            place(f"leg{i}")
            gl_call(model)
            gl_pop()
        place("table")
        gl_call(self.table)
        gl_translate(PAD_X, PAD_TOP + 0.018, PAD_Z - 0.443 - 0.231 * smooth(clear / 0.68))
        gl_call(self.rear_model)
        gl_pop()

        place("supply")
        gl_translate(BASE_X - 0.718, SUPPLY_Y, 0)
        yaw = -math.degrees(math.atan2(PAD_Z, PAD_X - BASE_X + 0.718))
        gl_rotate(yaw - 71 * smooth((clear - 0.12) / 0.88), 0, 1, 0)
        gl_scale(1.0 - 0.069 * smooth(clear / 0.15), 1, 1)
        gl_call(self.supply_model)
        gl_pop()

        rail_height = 1.82 * parked + compression
        for a, b in hoist_lines(rail_height):
            if frame and frame.tower:
                self.draw_loose_wire(frame, a, b)
            else:
                tube(a, b, 0.015, SHAFT)
        place("lift")
        gl_translate(BASE_X, rail_height, 0)
        gl_call(self.carriage_model)
        gl_pop()
        for side in (-1, 1):
            place(f"arm{side}")
            gl_translate(BASE_X + PIVOT, rail_height, side * 0.655)
            angle = math.atan2(0.36 - 0.66 * close, ARM_LENGTH)
            gl_rotate(-side * (math.degrees(angle) + parked * 20), 0, 1, 0)
            gl_call(self.arm_model)
            gl_pop()

    @staticmethod
    def draw_loose_wire(frame: PadFailure, a: Point, b: Point) -> None:
        """巻上げワイヤは両端を追従し、張り切ると両側に切れ端を残す。"""
        left = frame.position("lift", a)
        right = frame.position("bay3", b)
        length = Vec(a).distance_to(b)
        distance = left.distance_to(right)
        if a in frame.cuts:
            for point, owner, ratio in ((left, "lift", 0.28), (right, "bay3", 0.72)):
                end = point + frame.parts[owner].rotate(Vec(0, -0.36, 0))
                end.y = max(DECK + 0.025, point.y - length * ratio)
                end.x -= length * ratio * 0.23
                tube(xyz(point), xyz(end), 0.014, SHAFT)
        else:
            last = left
            sag = math.sqrt(max(0.0, length * length - distance * distance)) * 0.42
            for i in range(1, 9):
                u = i / 8
                p = left.lerp(right, u)
                p.y = max(DECK + 0.026, p.y - sag * 4 * u * (1 - u))
                tube(xyz(last), xyz(p), 0.015, SHAFT)
                last = p

    def draw_launch_site(self, world: World) -> None:
        """太陽からの深度情報と本画面に、同じ状態のモデルを使う。"""
        pose = self.pad_pose(world)
        self.site.update_shadow(self, world, pose)
        self.site.begin(self, world)
        gl_call(self.harbor_model)
        self.draw_tower(pose, world)
        self.site.use(0)

    def draw_spray(self, world: World) -> None:
        """充填中の白い蒸気と、点火の少し前に放水を始める冷却板。"""
        if world.phase not in (Phase.READY, *PRELAUNCH, Phase.ASCENT):
            return
        t = world.flight_time if world.phase == Phase.ASCENT else -COUNTDOWN_SECONDS
        if world.phase in PRELAUNCH:
            t = world.launch_age
        if t > 3.2:
            return
        vent = 1.0 - smooth((t + 1.47) / 1.09)
        if vent > 0:
            for j in range(2):
                start = (
                    pg.Vector3(PAD_X + 0.201, SUPPLY_Y + 0.02, PAD_Z + 0.15)
                    if j == 0
                    else (pg.Vector3(PAD_X - 0.168, PAD_TOP + 0.29, PAD_Z + 0.16))
                )
                for i in range(18):
                    gl_bind_texture(GL_TEXTURE, self.cloud_maps[(i + j) % 3])
                    u = (world.time * (0.48 + 0.13 * j) + i / 18) % 1
                    drift = pg.Vector3(
                        (-0.04 if j == 0 else -0.39) * u - 1.18 * u * u,
                        -0.83 * u + 0.46 * u * u,
                        0.45 * u + 0.076 * math.sin(i * 3) * u,
                    )
                    w = 0.126 + u * (1.04 + 0.19 * math.sin(i * 6.76))
                    self.billboard(
                        start + drift,
                        w,
                        w * (0.89 - 0.24 * u),
                        (0.96, 0.98, 1.0),
                        vent * 0.56 * (1.0 - u) ** 1.09 * smooth(u / 0.11),
                    )
        water = smooth((t + 1.04) / 0.67) * (1.0 - smooth((t - 1.7) / 1.5))
        if water > 0:
            # 水流は細い帯状に描く。中心部は白く密にし、着水点に向けてほぐす。
            gl_bind_texture(GL_TEXTURE, self.soft)
            for j in range(24):
                a = (j + 0.5) * TAU / 24
                dx, dz = math.sin(a), math.cos(a)
                rise = water * (1.67 + 0.54 * math.sin(j * 3.12) + 0.051 * math.cos(19 * t + j))
                span = water * (1.51 + 0.38 * math.sin(j * 5.1))
                gl_begin(GL_QUAD_STRIP)
                for i in range(10):
                    u = i / 9
                    r = 0.224 + span * u
                    y = DECK + 0.12 + rise * u * (1.0 - u) - 0.049 * u
                    tangent = pg.Vector3(dx * span, rise * (1.0 - 2.0 * u) - 0.049, dz * span)
                    strip = tangent.cross(self.forward)
                    if strip.length_squared() > 0.00001:
                        strip.scale_to_length(0.041 + u * u * 0.211)
                    pressure = 0.79 + 0.21 * math.sin(t * 48.0 + j * 7.0 + i * 4.0)
                    gl_color(0.86, 0.934, 1.0, water * pressure * (1 - u * 0.94))
                    for sign in (-1, 1):
                        gl_uv(0.5 + 0.5 * sign, 0.5)
                        gl_vertex(
                            PAD_X + dx * r + sign * strip.x,
                            y + sign * strip.y,
                            PAD_Z + dz * r + sign * strip.z,
                        )
                gl_end()
                # 落下点で霧になって外側へ広がる。
                gl_bind_texture(GL_TEXTURE, self.cloud_maps[j % 3])
                u = (world.time * 2.4 + j * 0.382) % 1
                r = 0.22 + span * (0.75 + u * 0.73)
                size = 0.66 + 0.98 * u
                pos = pg.Vector3(PAD_X + dx * r, DECK + 0.21 + 0.155 * u, PAD_Z + dz * r)
                self.billboard(
                    pos,
                    size,
                    size * 0.61,
                    (0.934, 0.976, 1.0),
                    water * 0.66 * math.sin(math.pi * u),
                )
                gl_bind_texture(GL_TEXTURE, self.soft)
        gl_bind_texture(GL_TEXTURE, self.soft)

    @staticmethod
    def upper_pose(t: float) -> tuple[pg.Vector3, float]:
        """上段の船尾位置と傾きを返す。噴射と模型で同じ変換を使う。"""
        return pg.Vector3(
            0.52 * t * t, JOINT_Y * HULL_SCALE + 0.50 * t + 0.30 * t * t, 0.17 * t
        ), -11 * t

    def draw_grid_fins(self, world: World) -> None:
        """四つの固定軸に同じ格子を取り付け、機体の傾きとは独立に回す。"""
        for angle in FIN_AZIMUTHS:
            gl_push()
            gl_rotate(angle, 0, 1, 0)
            gl_translate(0, FIN_BASE_Y + FIN_PIVOT_Y, 0)
            gl_rotate(world.instruments.fin_angle(angle), 0, 0, 1)
            gl_translate(0, -FIN_PIVOT_Y, 0)
            gl_call(self.grid)
            gl_pop()

    def draw_vehicle(self, world: World) -> None:
        """ブースターの回収ピンを原点に、段間リングと上段を別々に描く。"""
        craft = world.rocket
        gl_push()
        gl_translate(*self.vehicle_center(world))
        craft.rotate_model()
        gl_push()
        gl_scale(HULL_SCALE, HULL_SCALE, HULL_SCALE)
        self.finish.draw(self.booster_shell, self.booster_model, self, world)
        self.draw_peeled_skin(world)
        gl_pop()
        t = self.separation_time(world)
        if world.phase in (Phase.READY, *LAUNCH_PHASES):
            if t < 5.9:
                offset, angle = self.upper_pose(t)
                gl_push()
                gl_translate(*offset)
                gl_rotate(angle, 0, 0, 1)
                gl_rotate(SHIP_ROTATION, 0, 1, 0)
                gl_scale(HULL_SCALE, HULL_SCALE, HULL_SCALE)
                fittings = self.upper_model if self.close_up else self.upper_flight
                self.finish.draw(self.ship_shell, fittings, self, world, ship=True)
                gl_pop()
            if t < 8.3:
                # 上段が離れてからリングだけを放出し、下段の上蓋を露出させる。
                elapsed = max(0.0, t - 3.78)
                gl_push()
                gl_translate(-0.90 * elapsed**2, 1.20 * elapsed, 0.36 * elapsed)
                gl_scale(HULL_SCALE, HULL_SCALE, HULL_SCALE)
                gl_translate(0, RING_Y, 0)
                gl_rotate(elapsed * 85, 0, 0, 1)
                gl_translate(0, -RING_Y, 0)
                self.finish.draw_ring(self.staging_ring)
                gl_pop()
        gl_pop()

    def exhaust(
        self,
        nozzle: pg.Vector3,
        axis: pg.Vector3,
        width: float,
        length: float,
        power: float,
        time: float,
        thin_air: float,
        bank: int,
    ) -> None:
        """ノズル群を包む四角錐台の手前側だけに、奥行きのある噴流を描く。"""
        if power <= 0.001 or length <= 0.01:
            return
        # カメラから見える面は最大3枚。横からも上からも同じ体積を一度だけ積分する。
        across = pg.Vector3(0, 0, 1).cross(axis).normalize()
        depth = axis.cross(across)
        eye = self.eye - nozzle
        observer = pg.Vector3(eye.dot(across), eye.dot(axis), eye.dot(depth))
        flare = jet_spread(thin_air, power, bank)
        start = width * 1.55
        end = start + length * flare

        def face(center: pg.Vector3, radius: float) -> list[Point]:
            """中心から横方向と奥行き方向に半径を取り、断面の四隅を返す。"""
            return [
                xyz(center + across * (x * radius) + depth * (z * radius))
                for x, z in ((-1, -1), (1, -1), (1, 1), (-1, 1))
            ]

        upstream = face(nozzle, start)
        downstream = face(nozzle + axis * length, end)
        # 高温の境界層だけで背景が揺れるよう、描画済みの景色を退避する。
        finish = self.finish
        finish.active(0x84C1)
        gl_bind_texture(GL_TEXTURE, self.lens.image)
        # 背景の屈折に必要な範囲は噴流を包む8頂点の投影矩形と、その外側の数px。
        width_px, height_px = self.size
        focal = 0.5 * height_px / math.tan(0.5 * FOV)
        projected: list[tuple[float, float]] = []
        for corner in upstream + downstream:
            offset = pg.Vector3(corner) - self.eye
            z = offset.dot(self.forward)
            if z <= 0.11:
                projected = [(0, 0), self.size]
                break
            projected.append(
                (
                    width_px * 0.5 + focal * offset.dot(self.right) / z,
                    height_px * 0.5 * (1.0 + self.framing) + focal * offset.dot(self.up) / z,
                )
            )
        xs, ys = zip(*projected)
        x0, y0 = max(0, math.floor(min(xs)) - 10), max(0, math.floor(min(ys)) - 10)
        x1, y1 = min(width_px, math.ceil(max(xs)) + 10), min(height_px, math.ceil(max(ys)) + 10)
        if x1 > x0 and y1 > y0:
            self.lens.copy(GL_TEXTURE, 0, x0, y0, x0, y0, x1 - x0, y1 - y0)
        finish.active(0x84C0)
        gl_bind_texture(GL_TEXTURE, self.earth.noise)
        finish.use(finish.exhaust_program)
        finish.vector(finish.gas["Pixel"], 1 / self.size[0], 1 / self.size[1], 0.0)
        for name, value in (
            ("Clock", time),
            ("Power", power),
            ("Rare", thin_air),
            ("Radius", width),
            ("Reach", length),
            ("Flare", flare),
            ("Bank", float(bank)),
        ):
            finish.scalar(finish.gas[name], value)
        for name, vector in (
            ("Origin", nozzle),
            ("Axis", axis),
            ("Across", across),
            ("Observer", observer),
        ):
            finish.vector(finish.gas[name], *vector)
        if observer.y < 0:
            quad(tuple(upstream), (1, 1, 1))
        elif observer.y > length:
            quad(tuple(downstream), (1, 1, 1))
        threshold = start + observer.y * flare
        for i, side in enumerate((-observer.z, observer.x, observer.z, -observer.x)):
            if side > threshold:
                j = (i + 1) % 4
                quad((upstream[i], upstream[j], downstream[j], downstream[i]), (1, 1, 1))
        finish.use(0)
        finish.active(0x84C1)
        gl_bind_texture(GL_TEXTURE, 0)
        finish.active(0x84C0)
        gl_bind_texture(GL_TEXTURE, self.soft)
        gl_blend_func(0x0302, 1)
        self.billboard(
            nozzle + axis * width, width * 5.9, width * 4.1, (0.50, 0.69, 1.0), 0.42 * power
        )
        self.billboard(
            nozzle + axis * (length * 0.22),
            width * 4.4,
            width * 4.6,
            (1.0, 0.65, 0.46),
            0.23 * power,
        )
        gl_blend_func(0x0302, 0x0303)

    def billboard(
        self, pos: pg.Vector3, width: float, height: float, rgb: RGB, opacity: float
    ) -> None:
        """柔らかい画像をカメラに向けて置く。"""
        r, u = self.right * width * 0.5, self.up * height * 0.5
        quad(
            tuple(xyz(p) for p in (pos - r + u, pos + r + u, pos + r - u, pos - r - u)),
            rgb,
            opacity,
        )

    def draw_grit(self, dust: GroundDust) -> None:
        """着地面から弾かれた粗い砂粒は、細かい砂煙より早く落ちる。"""
        if dust.density < 0.025 or dust.quiet > 0.70:
            return
        gl_disable(GL_TEXTURE)
        gl_begin(GL_QUADS)
        for i in range(114):
            lifetime = 0.31 + 0.39 * math.cos(i * 9.17) ** 2
            age = (dust.age + (0.619 * i) % 1.0) % lifetime
            if age > dust.age or age < dust.quiet:
                continue
            angle = 2.4 * i + 0.18 * (dust.age - age)
            travel = pg.Vector3(math.cos(angle), 0, math.sin(angle))
            speed = 3.9 + 3.4 * math.sin(i * 2.16) ** 2
            pos = dust.center + travel * (0.24 + speed * age / (1 + 0.66 * age))
            pos.y += 0.018 + 0.5 * GRAVITY * UNIT * age * (lifetime - age)
            tail = travel * (0.017 + 0.009 * math.sin(i)) / (1 + age)
            edge = self.up * (0.0035 + 0.0021 * math.sin(i * 4.8))
            opacity = math.sin(math.pi * age / lifetime) * dust.density
            gl_color(0.84, 0.71, 0.51, opacity)
            for point in (pos - edge, pos + edge, pos + edge - tail, pos - edge - tail):
                gl_vertex(*point)
        gl_end()
        gl_enable(GL_TEXTURE)

    def draw_outwash(self, impact: pg.Vector3, t: float, power: float, launch: bool) -> None:
        """発射時は冷却水の蒸気、回収時は弱い砂ぼこりを噴射の着地点から外へ流す。"""
        if power < 0.01:
            return
        count = 38 if launch else 15
        for i in range(count):
            # 速い流れは薄くはがれ、外周で広がりながら少しずつ上昇する。
            phase = (t * (0.76 + 0.19 * math.cos(4.2 * i)) + 0.618 * i) % 1.0
            a = i * 2.4 + phase * 0.13
            radius = (0.22 + (4.6 if launch else 2.54) * phase**0.73) * (
                1 + 0.12 * math.sin(2.8 * i)
            )
            rise = (0.16 + 0.72 * phase**1.8) * (0.83 + 0.23 * math.sin(7.3 * i))
            size = (0.46 + 2.4 * phase) * (1.0 if launch else 0.60)
            spot = impact + pg.Vector3(
                radius * math.cos(a), rise if launch else rise * 0.43, radius * math.sin(a)
            )
            density = power * math.sin(math.pi * phase) * (0.75 if launch else 0.34)
            light = (1 - phase) ** 3
            tint = (0.80 + 0.20 * light, 0.82 - 0.12 * light, 0.86 - 0.44 * light)
            gl_bind_texture(GL_TEXTURE, self.cloud_maps[i % 3])
            self.billboard(spot, size * 1.45, size * (0.81 if launch else 0.50), tint, density)
        gl_bind_texture(GL_TEXTURE, self.soft)

    def draw_droplets(self, age: float) -> None:
        """点火直後に冷却水が外側へ吹き飛び、風に減速して落ちる短い軌跡を描く。"""
        if not 0 < age < 1.87:
            return
        gl_disable(GL_TEXTURE)
        gl_begin(GL_QUADS)
        for i in range(143):
            t = age - 0.0072 * ((i * 53) % 117)
            if not 0.0 < t < 1.01:
                continue
            a = i * 2.399963
            speed = 4.3 + 7.6 * math.cos(i * 4.13) ** 2
            vy = 0.76 + 3.86 * math.sin(i * 6.68) ** 2
            drag = math.exp(-1.63 * t)
            flight = (1.0 - drag) / 1.63
            r = 0.339 + speed * flight
            y = DECK + 0.233 + vy * flight - 1.82 * t * t
            if y < DECK:
                continue
            dx, dz = math.cos(a), math.sin(a)
            pos = pg.Vector3(PAD_X + r * dx, y, PAD_Z + r * dz)
            tail = pg.Vector3(dx * speed * drag, vy * drag - 3.64 * t, dz * speed * drag) * 0.012
            width = self.up * (0.0029 + 0.002 * (i % 3))
            light = 0.35 * (1.0 - smooth(t)) * (1.0 - smooth((age - 0.4) / 1.41))
            gl_color(1.0, 0.946 - 0.26 * drag, 0.927 - 0.43 * drag, light)
            for vertex in (
                pos - width,
                pos + width,
                pos - tail + width * 0.31,
                pos - tail - width * 0.31,
            ):
                gl_vertex(*vertex)
        gl_end()
        gl_enable(GL_TEXTURE)

    def stage_vents(self, w: World, origin: pg.Vector3, age: float) -> None:
        """上段点火時だけ段間リングから放射状に漏れる排気と氷片を描く。"""
        if not 0 < age < 1.25:
            return
        axis = w.rocket.orient(pg.Vector3(0, 1, 0))
        center = origin + axis * ((JOINT_Y + RING_Y) * 0.5 * HULL_SCALE)
        extent = min(2.69, 0.58 + 4.71 * age)
        flash = smooth(age / 0.074) * (1.0 - smooth((age - 0.132) / 0.706))
        gl_bind_texture(GL_TEXTURE, self.earth.noise)
        gl_blend_func(1, 0x0303)
        finish = self.finish
        finish.use(finish.staging)
        for name, value in (
            ("Eye", self.eye),
            ("Centre", center),
            ("Axis", axis),
            ("Stage", (age, extent, flash)),
        ):
            finish.vector(finish.vent[name], *value)
        self.billboard(center, 2.11 * extent, 2.11 * extent, (1.0, 1.0, 1.0), 1.0)
        finish.use(0)
        gl_bind_texture(GL_TEXTURE, self.soft)
        gl_blend_func(0x0302, 1)
        self.billboard(center, 1.87, 1.42, (1.0, 0.62, 0.345), 0.72 * flash)
        # 小さな霜の欠片は機体から離れた後も速度を保つ。
        right = self.right
        up = self.up
        gl_disable(GL_TEXTURE)
        gl_begin(GL_QUADS)
        for i in range(61):
            t = age - 0.19 * (i % 11) / 11
            if t < 0:
                continue
            theta = 2.39996 * i
            velocity = pg.Vector3(
                math.cos(theta), -0.21 + 0.38 * math.sin(i * 4.18), math.sin(theta)
            )
            velocity *= 0.42 + 1.54 * math.sin(i * 8.81) ** 2
            at = center + (0.258 + t * velocity.length()) * velocity.normalize()
            size = 0.0034 + 0.0053 * math.sin(i * 14.0) ** 2
            u, v = size * right, size * up
            tail = velocity * 0.011
            gl_color(
                0.8, 0.935, 1.0, (0.68 + 0.32 * math.cos(i + t * 7)) * (1.0 - smooth(t / 1.08))
            )
            for point in (at - u + v, at + u + v, at + u - v - tail, at - u - v - tail):
                gl_vertex(*point)
        gl_end()
        gl_enable(GL_TEXTURE)
        gl_blend_func(0x0302, 0x0303)

    def draw_vapor_cone(self, w: World) -> None:
        """遷音速の短い区間だけ、進行方向と逆に広がる凝結雲を立体的に描く。"""
        strength = w.weather.cone
        if strength < 0.002 or not w.show_vehicle:
            return
        ascent = w.phase == Phase.ASCENT
        r = w.rocket
        # 上昇時は上段の肩、帰還時はエンジン側の外周が先に空気を切る。
        axis = r.orient(pg.Vector3(0, -1 if ascent else 1, 0))
        front = self.vehicle_center(w) - axis * ((42 if ascent else 54) * HULL_SCALE)
        centre = front + axis * 0.85
        normal = (self.eye - centre).normalize()
        side = self.up.cross(normal).normalize()
        up = normal.cross(side)
        radius = 1.88
        face = centre + normal * min(1.80, 0.55 * (self.eye - centre).length())
        angles = ((-1, -1), (1, -1), (1, 1), (-1, 1))
        shader = self.finish
        shader.use(shader.cone)
        gl_bind_texture(GL_TEXTURE, self.earth.noise)
        shader.vector(shader.fog["Eye"], *self.eye)
        shader.vector(shader.fog["Front"], *front)
        shader.vector(shader.fog["Axis"], *axis)
        shader.vector(shader.fog["Vapor"], w.time, strength, float(ascent))
        points = tuple(xyz(face + (x * side + y * up) * radius) for x, y in angles)
        quad(points, (1, 1, 1))
        shader.use(0)
        gl_bind_texture(GL_TEXTURE, self.soft)

    def draw_control_gas(self, w: World) -> None:
        """反力を生む上側の噴口と、機体を回す下側の小さな対向噴口から白いガスを放つ。"""
        jets = w.instruments.pulses
        r = w.rocket
        if not jets or not r.can_fire or not w.show_vehicle or w.phase != Phase.RETURN:
            return
        finish = self.finish
        gl_bind_texture(GL_TEXTURE, self.earth.noise)
        finish.use(finish.control_gas)
        loc = finish.pulse
        finish.vector(loc["Eye"], *self.eye)
        for jet in jets:
            age = (w.time - jet.start) / GAS_LIFETIME
            for i, force in enumerate(jet.push):
                if abs(force) < 0.04:
                    continue
                for y, ratio in GAS_PORTS:
                    local = pg.Vector3()
                    local[2 * i] = -math.copysign(1.0, force * ratio)
                    point = local * GAS_RADIUS + pg.Vector3(0, y, 0)
                    offset = point.rotate_z(-jet.roll).rotate_x(jet.pitch)
                    port = jet.center + offset * HULL_SCALE
                    axis = local.rotate_z(-jet.roll).rotate_x(jet.pitch)
                    strength = abs(force * ratio)
                    finish.vector(loc["Port"], *port)
                    finish.vector(loc["Axis"], *axis)
                    finish.vector(loc["Pulse"], age, strength, jet.start * 5.3 + y)
                    self.billboard(port + axis * 0.54, 1.75, 1.75, (1, 1, 1), 1.0)
        finish.use(0)
        gl_bind_texture(GL_TEXTURE, self.soft)

    def draw_atmosphere(self, world: World) -> None:
        """半透明の効果を描く。各担当はここで有効になる billboard を利用できる。"""
        craft = world.rocket
        gl_enable(GL_TEXTURE)
        gl_bind_texture(GL_TEXTURE, self.soft)
        gl_enable(GL_BLEND)
        gl_depth_mask(False)
        self.draw_spray(world)
        if world.phase == Phase.ASCENT and world is not self.home_flight:
            self.draw_droplets(world.time - world.liftoff_time)
        origin = self.vehicle_center(world)
        if world.phase in (Phase.DESCENT, Phase.CAPTURED) and world.dust.density > 0:
            self.draw_grit(world.dust)
            if not self.lens.available:
                self.draw_outwash(world.dust.center, world.time, world.dust.density, False)
        self.draw_vapor_cone(world)
        self.draw_control_gas(world)
        if world.thrusting and world.phase != Phase.CRASH:
            launch = world.phase == Phase.ASCENT
            nozzle, axis = self.booster_jet(world)
            plume = engine_plume(world)
            power, length = plume.power, plume.length
            visible_length = length
            # 雲の奥から来る光ほど短い距離で散乱する。実際の推力と撃破判定は保つ。
            if world.phase == Phase.RETURN and world.obstacles.side_view:
                visible_length *= world.weather.exhaust_visibility
            # 噴流の軸が地面に当たる位置で広がる。噴流自体はデッキを貫通しない。
            deck_distance = max(0.03, (nozzle.y - DECK) / max(0.08, -axis.y))
            impact = nozzle + axis * deck_distance
            outwash = power * (1.0 - smooth((deck_distance - 0.5) / (length * 1.17)))
            if not self.lens.available and launch:
                self.draw_outwash(impact, world.time, outwash, launch)
            self.exhaust(
                nozzle,
                axis,
                0.238 if launch else RETRO_RADIUS,
                min(visible_length, deck_distance),
                power,
                world.time,
                plume.thin_air,
                2 if launch else 0,
            )
            illumination = power * (1 - smooth((nozzle.y + 3.3) / 3.05))
            if illumination > 0:
                gl_blend_func(0x0302, 1)
                # 見下ろしたときも反射光が地面に沿い、途中で切れないようにする。
                x, z = impact.x, impact.z
                quad(
                    tuple(
                        (x + dx, DECK + 0.06, z + dz)
                        for dx, dz in ((-3, -3), (3, -3), (3, 3), (-3, 3))
                    ),
                    (1.0, 0.374, 0.065),
                    illumination * (0.68 if launch else 0.29),
                )
                gl_blend_func(0x0302, 0x0303)
        t = self.separation_time(world)
        if world.phase in (Phase.SEPARATION, Phase.RETURN) and 0 < t < 5.9:
            offset, angle = self.upper_pose(t)
            nozzle = origin + craft.orient(offset)
            axis = craft.orient(pg.Vector3(0, -1, 0).rotate_z(angle))
            self.exhaust(
                nozzle,
                axis,
                0.218,
                min(2.85, 0.13 + t * 1.8),
                smooth(t / 0.13),
                world.time,
                1.0,
                1,
            )
            self.stage_vents(world, origin, t)

        if world.damage.air:
            self.draw_rupture(world)
        if world.phase == Phase.CRASH:
            world.damage.draw_explosion(world, self)
        gl_depth_mask(True)
        gl_disable(GL_BLEND)
        gl_disable(GL_TEXTURE)

    def draw_hud(self, surface: pg.Surface, areas: list[pg.Rect] | None = None) -> None:
        """計器がある範囲だけを転送し、同じピクセル位置で3D画面に重ねる。"""
        if areas is None:
            areas = [surface.get_rect()]
        if not areas:
            return
        gl_disable(GL_DEPTH)
        gl_enable(GL_TEXTURE)
        gl_enable(GL_BLEND)
        if surface.get_size() != self.hud_size:
            self.hud_size = surface.get_size()
            gl_bind_texture(GL_TEXTURE, self.hud_texture)
            gl_upload(GL_TEXTURE, 0, GL_RGBA, *self.hud_size, 0, GL_RGBA, GL_UNSIGNED_BYTE, None)
        gl_update_texture(self.hud_texture, surface, areas)
        width, height = self.hud_size
        gl_matrix(GL_PROJECTION)
        gl_identity()
        gl_ortho(0, width, height, 0, -1, 1)
        gl_matrix(GL_MODELVIEW)
        gl_identity()
        gl_color(1, 1, 1, 1)
        gl_begin(GL_QUADS)
        for rect in areas:
            for x, y in (rect.topleft, rect.topright, rect.bottomright, rect.bottomleft):
                gl_uv(x / width, y / height)
                gl_vertex(x, y, 0)
        gl_end()
        gl_disable(GL_BLEND)
        gl_disable(GL_TEXTURE)


def make_soft_light() -> pg.Surface:
    """炎の縁に使う半透明の画像を作る。"""
    surface = pg.Surface((64, 64), pg.SRCALPHA)
    for y in range(64):
        for x in range(64):
            d = math.hypot(x - 31.5, y - 31.5) / 31.5
            alpha = int(255 * max(0, 1 - d * d) ** 2.7)
            surface.set_at((x, y), (255, 255, 255, alpha))
    return surface


# endregion


# region 横視点の機体・障害物・噴射エフェクト


class SideDisplay:
    """横視点の飛来物と回収アームを描く。"""

    def __init__(self) -> None:
        """飛来物・炎・雲のシェーダーを起動時に一度だけ用意する。"""
        self.material = shader_program(HULL_VERTEX, FLYBY_FRAGMENT)
        self.roast = Scene.compile(roast_chicken)
        self.fire = shader_program(HULL_VERTEX, BURN_FRAGMENT)
        self.mist = shader_program(HULL_VERTEX, MIST_FRAGMENT)
        self.condensation = shader_program(HULL_VERTEX, CONDENSATION_FRAGMENT)
        self.wake_shader = shader_program(HULL_VERTEX, WAKE_FRAGMENT)
        location = gl_extension("GetUniformLocation", GLint, U, ct.c_char_p)
        self.fly_loc = location(self.material, b"Fly")
        self.jet_loc = location(self.material, b"Jet")
        self.mist_loc = location(self.mist, b"Weather")
        self.swirl = location(self.condensation, b"Swirl")
        self.wake_loc = location(self.wake_shader, b"Age")
        self.fire_loc = {
            k: location(self.fire, k.encode("ascii"))
            for k in ("Centre", "Age", "Size", "Impact", "Seed", "Mesh")
        }

    def draw_cloud_bank(
        self,
        scene: Scene,
        pos: pg.Vector3,
        size: tuple[float, float],
        age: float,
        seed: float,
        lightning: float = -1.0,
    ) -> None:
        """手前の雲は噴射炎も覆い、遠くの雷雲は予告の目印として使う。"""
        scene.finish.use(self.mist)
        gl_bind_texture(GL_TEXTURE, scene.earth.noise)
        scene.finish.vector(self.mist_loc, age, seed, lightning)
        gl_blend_func(1, 0x0303)
        scene.billboard(pos, *size, (1, 1, 1), 1)
        scene.finish.use(0)
        gl_blend_func(0x0302, 0x0303)

    def draw_condensation(self, scene: Scene, w: World, age: float) -> None:
        """雲から抜けた直後だけ、格子翼の先から相対風に沿って短い白い渦を引く。"""
        r = w.rocket
        strength = smooth((age - 0.17) / 0.24) * (1.0 - smooth((age - 0.47) / 0.61))
        strength *= smooth((-r.vy - 65.0) / 183.0)
        if strength <= 0 or not w.show_vehicle:
            return
        origin = scene.vehicle_center(w)
        drift = pg.Vector3(-r.vx, -r.vy, -r.vz).normalize()
        shader = scene.finish
        shader.use(self.condensation)
        gl_bind_texture(GL_TEXTURE, scene.earth.noise)
        gl_enable(GL_BLEND)
        gl_depth_mask(False)
        for angle in FIN_AZIMUTHS:
            tip = pg.Vector3(0, FIN_BASE_Y + FIN_PIVOT_Y, 8.45).rotate_y(angle)
            base = origin + r.orient(tip) * HULL_SCALE
            spread = math.copysign(1.0, tip.x)
            along = drift + pg.Vector3(spread * 0.14, 0, 0)
            head = base + along * (1.08 + 0.85 * strength + 0.24 * tip.z / 6)
            # 近端は細く、後流では渦がほどけて広がる。
            near = scene.right * 0.054
            far = scene.right * 0.43
            shader.vector(self.swirl, w.time, strength, float(angle))
            quad(
                tuple(xyz(p) for p in (base - near, head - far, head + far, base + near)),
                (1, 1, 1),
            )
        shader.use(0)
        gl_depth_mask(True)
        gl_disable(GL_BLEND)

    def foreground(self, scene: Scene, w: World) -> None:
        """雲を通過するときだけ、機体の手前に近景の層を重ねる。計器は常に見える。"""
        age = w.weather.cloud_age
        if age is None:
            return
        self.draw_condensation(scene, w, age)
        # 雲の奥では、逆噴射の先端まで覆う。覆いの中心は機体の横移動に追従させない。
        center_y = Scene.vehicle_y(w) + (BODY_CENTER - 2 + age * 70) * UNIT
        center = pg.Vector3(age * 1.45, center_y, 1.9)
        gl_disable(GL_DEPTH)
        gl_depth_mask(False)
        gl_enable(GL_BLEND)
        self.draw_cloud_bank(scene, center, (30, 14.4), age, w.weather.cloud_seed)
        gl_disable(GL_BLEND)
        gl_depth_mask(True)
        gl_enable(GL_DEPTH)

    @staticmethod
    def arc(points: list[tuple[float, float]], width: float, energy: float) -> None:
        """放電路の周りに紫のコロナと青白い芯を重ねる。"""
        for scale, colour, gain in (
            (10.0, (0.16, 0.21, 1.0), 0.18),
            (3.0, (0.32, 0.53, 1.0), 0.58),
            (1.0, (0.92, 0.98, 1.0), 1.0),
        ):
            gl_begin(GL_QUAD_STRIP)
            for i, (x, y) in enumerate(points):
                radius = width * scale * (1.0 - 0.47 * i / len(points))
                gl_color(*colour, gain * energy)
                gl_vertex(x - radius, y, 0)
                gl_vertex(x + radius, y, 0)
            gl_end()

    def lightning(self, scene: Scene, w: World, flight: Flyby) -> None:
        """狙われた横位置は予告時から固定する。電流が通る区間だけ本放電を描く。"""
        age = w.course.progress - flight.meet
        if not -obstacle_rules.WARNING_TIME <= age <= 0.65:
            return
        x = flight.aim * UNIT
        y = Scene.vehicle_y(w)
        charging = age < 0
        charge = smooth((age + obstacle_rules.WARNING_TIME) / obstacle_rules.WARNING_TIME)
        current = 1 - smooth((age - obstacle_rules.STRIKE_TIME) / 0.27)
        glow = (0.12 + 0.23 * charge) if charging else current
        gl_enable(GL_BLEND)
        gl_depth_mask(False)
        self.draw_cloud_bank(
            scene, pg.Vector3(x, y + 2.99, -0.45), (10.85, 4.43), age, flight.meet, glow
        )
        gl_push()
        gl_translate(x, y, 0.395)
        radius = STRIKE_RADIUS * UNIT
        if charging:
            # 端から端まで当たり判定と同じ幅。左右のどちらにも逃げられる。
            alpha = smooth((age + obstacle_rules.WARNING_TIME) / 0.16)
            quad(
                ((-radius, -12, 0), (radius, -12, 0), (radius, 2, 0), (-radius, 2, 0)),
                (0.45, 0.39, 0.92),
                (0.23 + 0.15 * charge) * alpha,
            )
            for side in (-1, 1):
                edge = side * radius
                quad(
                    (
                        (edge - 0.014, -12, 0),
                        (edge + 0.014, -12, 0),
                        (edge + 0.014, 1.9, 0),
                        (edge - 0.014, 1.9, 0),
                    ),
                    (0.83, 0.86, 1.0),
                    alpha * (0.53 + 0.35 * charge),
                )
        gl_blend_func(0x0302, 1)
        gl_enable(GL_TEXTURE)
        gl_bind_texture(GL_TEXTURE, scene.soft)
        scene.billboard(pg.Vector3(0, 1.76, 0), 4.7, 3.1, (0.53, 0.65, 1.0), glow)
        if not charging:
            scene.billboard(pg.Vector3(0, -2.2, 0), 4.4, 18.0, (0.36, 0.43, 1.0), 0.62 * glow)
        gl_disable(GL_TEXTURE)
        # ゲーム内の時刻で放電路を切り替える。一時停止中は同じ形を保つ。
        seed = round(flight.meet * 100) + int(age * 14)
        rng = random.Random(seed)
        points = [
            (0.19 * math.sin(i * 0.53) + rng.uniform(-0.19, 0.19), 2.03 - 0.267 * i)
            for i in range(51)
        ]
        if charging:
            self.arc(points[: int(4 + 8 * charge)], 0.016, 0.48 + 0.34 * charge)
        else:
            for j in (4, 11, 19, 23, 32, 39):
                start = points[j]
                step = rng.choice((-0.24, 0.24))
                stream = [start] + [
                    (start[0] + step * i + rng.uniform(-0.18, 0.18), start[1] - 0.143 * i)
                    for i in range(1, 10)
                ]
                self.arc(stream, 0.012, 0.69 * current)
            self.arc(points, 0.048, current)
        gl_pop()
        gl_blend_func(0x0302, 0x0303)
        gl_depth_mask(True)
        gl_disable(GL_BLEND)

    @staticmethod
    def repair_pulse(scene: Scene, w: World, c: SkyCourse) -> None:
        """取った場所から緑の小さな十字が立ち上がる。"""
        age = w.time - c.repaired_at
        if not 0 <= age < 0.74:
            return
        center = pg.Vector3(c.repair_x * UNIT, Scene.vehicle_y(w) + c.repair_y * UNIT, 0.57)
        gl_enable(GL_TEXTURE)
        gl_blend_func(0x0302, 1)
        gl_bind_texture(GL_TEXTURE, scene.soft)
        scene.billboard(center, 4.2, 3.1, (0.02, 1.0, 0.51), 0.63 * (1.0 - smooth(age / 0.55)))
        gl_disable(GL_TEXTURE)
        gl_blend_func(0x0302, 0x0303)
        for i in range(7):
            theta = i * 2.4
            x = center.x + math.cos(theta) * (0.26 + age * 1.2)
            y = center.y + age * 1.84 + math.sin(theta) * (0.35 + age * 0.58)
            d = (0.065 + 0.038 * (i % 2)) * (1.0 - smooth(age / 0.74))
            for dx, dy in ((d, 0.32 * d), (0.32 * d, d)):
                quad(
                    (
                        (x - dx, y - dy, 0.62),
                        (x + dx, y - dy, 0.62),
                        (x + dx, y + dy, 0.62),
                        (x - dx, y + dy, 0.62),
                    ),
                    (0.18, 1.0, 0.59),
                    0.96,
                )

    def wake(self, scene: Scene, w: World, flight: Flyby, pose: FlybyPose) -> None:
        """機体と同じ座標で、隕石には炎の尾、観測機には細い飛行機雲を付ける。"""
        point = pg.Vector3(pose.x * UNIT, Scene.vehicle_y(w) + pose.y * UNIT, -0.07)
        previous = flight.pose(w.course.progress - 0.01)
        trail = pg.Vector3(previous.x - pose.x, previous.y - pose.y, 0).normalize()
        edge = pg.Vector3(trail.y, -trail.x, 0)
        gl_depth_mask(False)
        gl_enable(GL_BLEND)
        if flight.kind == "隕石":
            gl_blend_func(1, 1)
            scene.finish.use(self.wake_shader)
            gl_bind_texture(GL_TEXTURE, scene.earth.noise)
            scene.finish.scalar(self.wake_loc, w.time + flight.meet)
            end = point + trail * 5.65
            quad(
                tuple(
                    xyz(v)
                    for v in (
                        point + edge * 1.08,
                        end + edge * 1.39,
                        end - edge * 1.39,
                        point - edge * 1.08,
                    )
                ),
                (1, 1, 1),
            )
            scene.finish.use(0)
            gl_blend_func(0x0302, 1)
            gl_enable(GL_TEXTURE)
            gl_bind_texture(GL_TEXTURE, scene.soft)
            scene.billboard(point, 3.7, 3.4, (1.0, 0.244, 0.034), 0.86)
            gl_disable(GL_TEXTURE)
            for i in range(19):
                t = (0.618 * i + 1.75 * w.time) % 1.0
                a = (
                    point
                    + trail * (0.56 + t * 4.7)
                    + edge * (math.sin(i * 2.399) * (0.41 + t * 0.68))
                )
                b = a + trail * (0.14 + 0.28 * t)
                d = edge * (0.009 + 0.007 * (i % 3))
                quad(
                    tuple(xyz(v) for v in (a + d, b + d * 0.42, b - d * 0.42, a - d)),
                    (1.0, 0.55, 0.12),
                    0.92 * (1.0 - t),
                )
        else:
            # 水平に伸びた短い水蒸気の筋を、左右の翼端から引く。
            gl_blend_func(0x0302, 0x0303)
            for delta in (-0.283, 0.245):
                anchor = point + pg.Vector3(-0.39 * flight.direction, delta, 0)
                gl_begin(GL_QUAD_STRIP)
                for k in range(13):
                    t = k / 12
                    x = anchor.x - t * 4.3 * flight.direction
                    y = anchor.y + 0.041 * math.sin(7 * t + w.time * 4) * t
                    width = 0.018 + 0.056 * t
                    gl_color(0.841, 0.913, 1.0, 0.49 * (1.0 - t) ** 2)
                    gl_vertex(x, y + width, anchor.z)
                    gl_vertex(x, y - width, anchor.z)
                gl_end()
        gl_blend_func(0x0302, 0x0303)
        gl_disable(GL_BLEND)
        gl_depth_mask(True)

    @staticmethod
    def rotors(t: float) -> None:
        """4枚の回転翼は隣り合う軸で逆向きに回転させる。"""
        for s in (-1, 1):
            for z in (-1, 1):
                gl_push()
                gl_translate(s * 0.414, 0.174, z * 0.185)
                gl_rotate(t * s * z * 1440, 0, 1, 0)
                slab(0, 0, 0, 0.415, 0.012, 0.044, (0.176, 0.229, 0.302))
                for tip in (-1, 1):
                    slab(0.19 * tip, 0, 0, 0.032, 0.013, 0.046, (1.0, 0.69, 0.132))
                gl_pop()

    @staticmethod
    def lights(scene: Scene, w: World, kind: str) -> None:
        """ローカル座標で翼端灯、ドローンの前照灯、気球の回復マークを照らす。"""
        gl_enable(GL_TEXTURE)
        gl_bind_texture(GL_TEXTURE, scene.soft)
        gl_enable(GL_BLEND)
        gl_blend_func(0x0302, 1)
        gl_depth_mask(False)
        if kind == "航空機":
            pulse = 0.41 + 0.58 * max(0.0, math.cos(6.8 * w.time)) ** 7
            for side, color in ((1, (1.0, 0.086, 0.032)), (-1, (0.09, 1.0, 0.52))):
                scene.billboard(
                    pg.Vector3(-0.244, 0.117 + 0.242 * side, 0.72 * side),
                    0.275,
                    0.23,
                    color,
                    pulse,
                )
        elif kind == "ドローン":
            # 露光中に翼が通る円盤。胴体と重なる部分には奥行き判定を残す。
            gl_disable(GL_TEXTURE)
            gl_blend_func(0x0302, 0x0303)
            for side in (-1, 1):
                for depth in (-0.185, 0.185):
                    gl_begin(GL_QUAD_STRIP)
                    for j in range(25):
                        angle = j * math.tau / 24
                        for radius, opacity in ((0.055, 0.02), (0.205, 0.38)):
                            gl_color(0.80, 0.92, 1.0, opacity)
                            gl_vertex(
                                0.414 * side + radius * math.cos(angle),
                                0.173,
                                depth + radius * math.sin(angle),
                            )
                    gl_end()
            gl_enable(GL_TEXTURE)
            gl_blend_func(0x0302, 1)
            for s in (-1, 1):
                scene.billboard(
                    pg.Vector3(s * 0.412, 0.112, 0.243),
                    0.288,
                    0.217,
                    (1.0, 0.123, 0.068) if s < 0 else (0.054, 0.94, 1.0),
                    0.88,
                )
        else:
            scene.billboard(
                pg.Vector3(0, 0.116, 0.443),
                1.33,
                1.18,
                (0.084, 1.0, 0.482),
                0.21 + 0.082 * math.sin(6 * w.time),
            )
        gl_depth_mask(True)
        gl_blend_func(0x0302, 0x0303)
        gl_disable(GL_BLEND)
        gl_disable(GL_TEXTURE)

    def draw_roast(self, scene: Scene, w: World, b: BurnBurst) -> None:
        """鳥に炎が当たった位置から、丸焼きを回転させながら放物線で飛ばす。"""
        t = w.time - b.start - 0.18
        if t < 0 or w.time - b.start >= b.lifetime:
            return
        # 炎の中心から横へ抜け、次の編隊が来るまでに画面下へ落とす。
        x = b.pose.x + b.flight.speed * (0.09 + 0.86 * t)
        y = b.pose.y - 1.0 + 13.0 * t - 27.0 * t**2
        size = MODEL_SIZE["鳥"] * (0.62 + 0.51 * smooth(t / 0.17))
        # 画面下の計器まで届く手前で奥へ小さく消す。
        fall = max((t - 0.68) / (b.lifetime - 0.86), (-y - 47.0) / 14.0)
        if fall >= 1.0:
            return
        size *= 1.0 - smooth(fall)
        shader = scene.finish
        shader.use(self.material)
        gl_bind_texture(GL_TEXTURE, scene.earth.noise)
        shader.vector(self.fly_loc, 3.0, 1 - smooth(t / 0.34), 0.0)
        gl_push()
        gl_translate(x * UNIT, Scene.vehicle_y(w) + y * UNIT, 0)
        gl_scale(size * b.flight.direction, size, size)
        gl_rotate(61 - 144 * t, 0, 0, 1)
        gl_rotate(31 + 10 * math.sin(t * 5), 1, 0, 0)
        gl_rotate(-14, 0, 1, 0)
        gl_call(self.roast)
        gl_pop()
        shader.use(0)

    def draw_burst(self, scene: Scene, w: World, b: BurnBurst) -> None:
        """飛来時の勢いを残して崩れ、逆噴射の下流へ火の粉が抜ける。"""
        age = w.time - b.start
        if not 0.0 <= age < BURN_LIFETIME:
            return
        size = MODEL_SIZE[b.flight.kind]
        x = b.pose.x + b.flight.speed * (1 - math.exp(-age * 5)) * 0.15
        y = b.pose.y - 5.6 * age
        pos = pg.Vector3(x * UNIT, Scene.vehicle_y(w) + y * UNIT, 0)
        delta = pos - scene.eye
        shader = scene.finish
        loc = self.fire_loc
        shader.use(self.fire)
        gl_bind_texture(GL_TEXTURE, scene.earth.noise)
        shader.scalar(loc["Size"], size)
        shader.scalar(loc["Age"], age)
        shader.scalar(loc["Seed"], b.start * 4.33)
        shader.scalar(loc["Impact"], b.impact)
        if age < 0.27:
            shader.scalar(loc["Mesh"], 1.0)
            shader.vector(
                loc["Centre"],
                delta.dot(scene.right),
                delta.dot(scene.up),
                -delta.dot(scene.forward),
            )
            self.draw_flyby(scene, w, b.flight, FlybyPose(x, y, b.pose.bank, b.pose.flap))
        shader.scalar(loc["Mesh"], 0.0)
        gl_blend_func(1, 0x0303)
        scene.billboard(pos - scene.forward * size * 0.85, size * 3.45, size * 2.85, (1, 1, 1), 1)
        shader.use(0)
        gl_blend_func(0x0302, 1)
        gl_enable(GL_TEXTURE)
        gl_bind_texture(GL_TEXTURE, scene.soft)
        center = pos - scene.forward * size * 0.90
        center.x += b.impact * size * (1 - smooth(age / 0.15))
        glow = 1 - smooth(age / 0.37)
        scene.billboard(center, 3.4 * size, 2.3 * size, (1.0, 0.29, 0.036), glow * 0.85)
        scene.billboard(
            center, 2.5 * size, 0.41 * size, (1.0, 0.69, 0.21), 1 - smooth(age / 0.15)
        )
        gl_disable(GL_TEXTURE)
        gl_begin(GL_QUADS)
        for i in range(34):
            t = age / (0.36 + 0.30 * math.sin(i * 2.19) ** 2)
            if t >= 1.0:
                continue
            a = i * 2.39996 + b.start
            axis = pg.Vector3(math.cos(a), 0.78 * math.sin(a), 0.32 * math.sin(4.3 * a))
            distance = size * (0.68 + 0.88 * math.cos(8.3 * i) ** 2) * (1 - math.exp(-t * 3.6))
            tip = center + axis * distance + pg.Vector3(0, -3.5 * age * age, 0)
            trail = axis * min(distance * 0.52, 0.32 * (1 - t) ** 2) + pg.Vector3(
                0, -0.15 * age, 0
            )
            edge = pg.Vector3(-axis.y, axis.x, 0) * (0.011 + 0.016 * (1.0 - t))
            gl_color(1.0, 0.55 + 0.13 * (i % 4), 0.15, 1.0 - t * t)
            gl_vertex(*(tip + edge))
            gl_vertex(*(tip - edge))
            gl_color(1.0, 0.15, 0.01, 0.17 * (1 - t))
            gl_vertex(*(tip - trail - edge * 0.25))
            gl_vertex(*(tip - trail + edge * 0.25))
        gl_end()
        gl_blend_func(0x0302, 0x0303)

    def draw(self, scene: Scene, w: World, c: SkyCourse) -> None:
        """衝突判定と同じ航路を時刻から取得。判定後も画面外まで飛び続ける。"""
        gl_disable(GL_TEXTURE)
        if w.phase in (Phase.RETURN, Phase.BREAKUP):
            for group in c.formations:
                for i, flight in enumerate(group.flights):
                    if i in group.burned:
                        continue
                    if flight.kind == "落雷":
                        if w.phase == Phase.RETURN:
                            self.lightning(scene, w, flight)
                    else:
                        self.draw_flyby(scene, w, flight)
                if group.balloon is not None and w.phase == Phase.RETURN:
                    self.draw_flyby(scene, w, group.balloon)
        for burst in c.bursts:
            if burst.flight.kind in ROASTABLE:
                self.draw_roast(scene, w, burst)
        gl_enable(GL_BLEND)
        gl_depth_mask(False)
        for burst in c.bursts:
            self.draw_burst(scene, w, burst)
        self.repair_pulse(scene, w, c)
        if 0.0 <= w.time - c.hit < 0.43:
            self.impact(scene, w, c)
        gl_depth_mask(True)
        gl_disable(GL_BLEND)

    @staticmethod
    def impact(scene: Scene, w: World, c: SkyCourse) -> None:
        """被弾時だけ、接触した位置から小さな火花を散らす。"""
        age = w.time - c.hit
        origin = w.damage.strike_point + pg.Vector3(0, Scene.vehicle_y(w), 0.07)
        gl_blend_func(0x0302, 1)
        gl_enable(GL_TEXTURE)
        gl_bind_texture(GL_TEXTURE, scene.soft)
        scene.billboard(origin, 2.9, 2.32, (1.0, 0.36, 0.07), 0.79 * (1.0 - smooth(age / 0.3)))
        gl_disable(GL_TEXTURE)
        gl_begin(GL_QUADS)
        for i in range(24):
            a = i * 2.39996
            axis = pg.Vector3(math.cos(a), math.sin(a), 0)
            radius = (1 - math.exp(-age * 5)) * (0.84 + 0.89 * math.sin(5.5 * i) ** 2)
            p = origin + axis * radius + pg.Vector3(0, -2.35 * age**2, 0)
            n = pg.Vector3(-axis.y, axis.x, 0) * 0.024
            tail = axis * min(0.20, radius * 0.43)
            gl_color(1.0, 0.42 + 0.18 * (i % 4), 0.16, 1.0 - smooth(age / 0.42))
            for v in (p + n, p - n, p - tail - n * 0.17, p - tail + n * 0.17):
                gl_vertex(*v)
        gl_end()
        gl_blend_func(0x0302, 0x0303)

    def draw_flyby(
        self, scene: Scene, w: World, flight: Flyby, burning: FlybyPose | None = None
    ) -> None:
        """撃破時は最終姿勢で焼けるモデルだけを描き、搭載ライトは消す。"""
        pose = burning or flight.pose(w.course.progress)
        if burning is None and flight.kind in ("隕石", "航空機"):
            self.wake(scene, w, flight, pose)
        size = MODEL_SIZE[flight.kind]
        if burning is None:
            shader = scene.finish
            shader.use(self.material)
            gl_bind_texture(GL_TEXTURE, scene.earth.noise)
            kind = FLYBY_MATERIAL[flight.kind]
            glow = w.throttle * w.weather.exhaust_visibility
            shader.vector(self.fly_loc, kind, smooth(w.rocket.height / 39000.0), glow)
            tip, axis = scene.booster_jet(w)
            delta = tip + axis * 1.2 - scene.eye
            shader.vector(
                self.jet_loc,
                delta.dot(scene.right),
                delta.dot(scene.up),
                -delta.dot(scene.forward),
            )
        gl_push()
        gl_translate(pose.x * UNIT, Scene.vehicle_y(w) + pose.y * UNIT, 0)
        gl_scale(size * flight.direction, size, size)
        gl_rotate(pose.bank, 0, 0, 1)
        if flight.kind == "UFO":
            gl_rotate(12.0, 1, 0, 0)
            gl_push()
            gl_rotate(w.time * 70, 0, 1, 0)
        elif flight.kind == "隕石":
            gl_rotate(w.time * 74, 1, 0, 0)
        elif flight.kind == "宇宙ゴミ":
            gl_rotate(22 * math.sin(w.time * 2.33), 1, 0, 0)
        elif flight.kind == "ドローン":
            gl_rotate(-19, 1, 0, 0)
            self.rotors(w.time)
        gl_uv(0, 0)
        gl_call(scene.obstacle_models[flight.kind])
        if flight.kind == "UFO":
            gl_pop()
        if flight.kind == "鳥":
            for side in (-1, 1):
                gl_push()
                gl_scale(1, 1, side)
                gl_rotate(-pose.flap, 1, 0, 0)
                gl_call(scene.wing)
                gl_pop()
        if burning is None:
            scene.finish.use(0)
        if burning is None and flight.kind in ("気球", "航空機", "ドローン"):
            self.lights(scene, w, flight.kind)
        if flight.kind in ("アザラシ", "UFO") and burning is None:
            gl_enable(GL_TEXTURE)
            gl_bind_texture(GL_TEXTURE, scene.soft)
            gl_enable(GL_BLEND)
            gl_blend_func(0x0302, 1)
            gl_depth_mask(False)
            if flight.kind == "アザラシ":
                for side in (-1, 1):
                    z = 0.173 * side
                    length = 0.38 + 0.077 * math.sin(w.time * 37.0 + side)
                    a = pg.Vector3(-0.391, 0.216, z)
                    b = a - pg.Vector3(length, 0, 0)
                    v = pg.Vector3(0, 0.145, 0)
                    quad(
                        tuple(xyz(pt) for pt in (a + v, a - v, b - v * 0.34, b + v * 0.34)),
                        (1.0, 0.4, 0.078),
                        0.97,
                    )
                    scene.billboard(a, 0.36, 0.22, (0.23, 0.78, 1.0), 0.91)
                    scene.billboard(
                        a + pg.Vector3(-0.04, 0, 0), 0.23, 0.113, (0.71, 0.97, 1.0), 1.0
                    )
            else:
                # 球面に沿って回る光と船底の青い反射。
                for i in range(8):
                    angle = i * math.tau / 8 - math.radians(w.time * 70)
                    p = pg.Vector3(0.803 * math.cos(angle), 0.037, 0.803 * math.sin(angle))
                    tone = (1.0, 0.47, 0.063) if i % 2 else (0.083, 0.927, 1.0)
                    scene.billboard(p, 0.33, 0.261, tone, 0.83)
                scene.billboard(pg.Vector3(0, -0.237, 0), 1.21, 0.535, (0.156, 0.526, 1.0), 0.78)
            gl_depth_mask(True)
            gl_blend_func(0x0302, 0x0303)
            gl_disable(GL_BLEND)
            gl_disable(GL_TEXTURE)
        gl_pop()


# endregion


# region 機体と障害物の立体モデル

GRAPHITE = (0.125, 0.14, 0.157)
NICKEL = (0.78, 0.79, 0.78)
TITANIUM = (0.46, 0.47, 0.48)


class HullFinish:
    """鋼板の反射と霜、上段の耐熱タイルをカメラと飛行段階に合わせる。"""

    def __init__(self) -> None:
        """外板用テクスチャとシェーダー変数の場所を確保する。"""
        self.steel = gl_texture(pg.image.load(FIG_DIR / "steel.jpg"))
        self.program = shader_program(HULL_VERTEX, HULL_FRAGMENT)
        self.send_marks = gl_extension("Uniform4fv", None, GLint, GLint, ct.POINTER(F))
        self.exhaust_program = shader_program(HULL_VERTEX, EXHAUST_FRAGMENT)
        self.cone = shader_program(HULL_VERTEX, CONE_FRAGMENT)
        self.control_gas = shader_program(HULL_VERTEX, CONTROL_GAS_FRAGMENT)
        self.staging = shader_program(HULL_VERTEX, STAGING_FRAGMENT)
        location = gl_extension("GetUniformLocation", GLint, U, ct.c_char_p)
        self.use = gl_extension("UseProgram", None, U)
        self.scalar = gl_extension("Uniform1f", None, GLint, F)
        self.vector = gl_extension("Uniform3f", None, GLint, F, F, F)
        self.loc = {
            key: location(self.program, key.encode("ascii"))
            for key in (
                "Steel",
                "Surroundings",
                "ShadowMap",
                "Eye",
                "Probe",
                "Light",
                "Right",
                "Up",
                "Forward",
                "Space",
                "Frost",
                "Thrust",
                "Hardware",
                "Dawn",
                "Entry",
                "Marks[0]",
                "Damage",
            )
        }
        self.use(self.program)
        sampler = gl_extension("Uniform1i", None, GLint, GLint)
        for unit, name in enumerate(("Steel", "Surroundings", "ShadowMap")):
            sampler(self.loc[name], unit)
        self.use(0)
        self.gas = {
            k: location(self.exhaust_program, k.encode("ascii"))
            for k in (
                "Clock",
                "Power",
                "Rare",
                "Radius",
                "Reach",
                "Flare",
                "Bank",
                "Origin",
                "Observer",
                "Across",
                "Axis",
                "Pixel",
            )
        }
        self.fog = {
            k: location(self.cone, k.encode("ascii")) for k in ("Eye", "Front", "Axis", "Vapor")
        }
        self.pulse = {
            k: location(self.control_gas, k.encode("ascii"))
            for k in ("Eye", "Port", "Axis", "Pulse")
        }
        self.vent = {
            k: location(self.staging, k.encode("ascii"))
            for k in ("Eye", "Centre", "Axis", "Stage")
        }
        self.use(self.exhaust_program)
        self.active = gl_extension("ActiveTexture", None, U)
        sampler = gl_extension("Uniform1i", None, GLint, GLint)
        sampler(location(self.exhaust_program, b"NoiseMap"), 0)
        sampler(location(self.exhaust_program, b"Backdrop"), 1)
        self.use(0)

    def draw(
        self, shell: int, hardware: int, scene: Scene, world: World, *, ship: bool = False
    ) -> None:
        """機体の模型だけに金属用の陰影を適用する。"""
        self.prepare_steel(scene, world, ship)
        self.paint_body(shell, hardware, scene, world, engines=not ship)
        if not ship:
            scene.draw_grid_fins(world)
        self.use(0)

    def prepare_steel(self, scene: Scene, world: World, ship: bool = False) -> None:
        """反射、光源、被弾痕を一度だけ転送し、分解後の全パーツでも共有する。"""
        self.use(self.program)
        landing = world.phase in (
            Phase.RETURN,
            Phase.DESCENT,
            Phase.BREAKUP,
            Phase.CRASH,
            Phase.CAPTURED,
        )
        origin, cube = scene.reflections[int(landing)]
        self.active(0x84C1)
        gl_bind_texture(GL_CUBE, cube)
        self.active(0x84C2)
        gl_bind_texture(GL_TEXTURE, scene.site.depth)
        self.active(0x84C0)
        gl_bind_texture(GL_TEXTURE, self.steel)
        self.vector(self.loc["Eye"], *scene.eye)
        self.vector(self.loc["Probe"], *origin)
        split = scene.separation_time(world)
        ignition = smooth(split / 0.11) * (1 - smooth((split - 0.45) / 1.9))
        self.vector(
            self.loc["Light"],
            float(bool(scene.site.buffer)),
            ignition,
            float(landing) * (1 - smooth((world.rocket.height - 28000) / 24000)),
        )
        for key, vec in (("Right", scene.right), ("Up", scene.up), ("Forward", scene.forward)):
            self.vector(self.loc[key], *vec)
        self.vector(self.loc["Dawn"], *world.sun)
        heat = world.weather.heat if not ship and world.show_vehicle else 0.0
        self.vector(self.loc["Entry"], heat, world.time, world.rocket.roll / 12.0)
        self.scalar(self.loc["Space"], smooth((world.rocket.height - 2500) / 45000))
        cold = world.phase in (Phase.READY, *PRELAUNCH, Phase.ASCENT)
        self.scalar(self.loc["Frost"], (1 - smooth(world.flight_time / 57)) if cold else 0.0)
        self.scalar(
            self.loc["Thrust"],
            float(scene.separation_time(world) > 0) if ship else world.throttle,
        )
        damage = world.damage
        marks = damage.marks
        age = world.time - damage.struck_at
        self.vector(
            self.loc["Damage"],
            1.0 - world.rocket.durability / 100.0,
            len(marks),
            math.exp(-4.6 * max(0.0, age)),
        )
        if marks:
            data = (F * (len(marks) * 4))(*(v for mark in marks for v in mark))
            self.send_marks(self.loc["Marks[0]"], len(marks), data)

    def paint_body(
        self, shell: int, hardware: int, scene: Scene, world: World, *, engines: bool
    ) -> None:
        """スカートの部材だけにノズルを付け、光沢の強い外板と暗い内壁を描き分ける。"""
        self.scalar(self.loc["Hardware"], 0.0)
        gl_call(shell)
        self.scalar(self.loc["Hardware"], 1.0)
        gl_call(hardware)
        if engines:
            # 着陸直前の逆噴射では中央の3基だけを光らせる。
            bell, outer = scene.engines_close if scene.close_up else scene.engines_flight
            tilt = world.instruments.gimbal
            for x, z in BOOSTER_ENGINES[:3]:
                gl_push()
                gl_translate(x, SKIRT_Y, z)
                gl_rotate(tilt.y, 1, 0, 0)
                gl_rotate(-tilt.x, 0, 0, 1)
                nozzle(bell, 0, ENGINE_Y - SKIRT_Y, 0, 0.54, SKIRT_Y - ENGINE_Y)
                gl_pop()
            if world.phase != Phase.ASCENT:
                self.scalar(self.loc["Thrust"], 0.0)
            gl_call(outer)

    def draw_ring(self, model: int) -> None:
        """段間リングは外板と同じ光源のもとで金属部品として描く。"""
        self.use(self.program)
        self.scalar(self.loc["Hardware"], 1.0)
        self.scalar(self.loc["Thrust"], 0.0)
        gl_call(model)
        self.use(0)


def lathe(profile: tuple[tuple[float, float], ...], *, ship: bool = False) -> None:
    """高さと半径を並べた輪郭を回転し、外板の法線と展開座標を作る。"""
    sides = 80
    gl_color(float(ship), 0, 0, 1)
    for j in range(len(profile) - 1):
        gl_begin(GL_QUAD_STRIP)
        for i in range(sides + 1):
            a = math.tau * i / sides
            x, z = math.sin(a), math.cos(a)
            for k in (j, j + 1):
                y, radius = profile[k]
                low, high = profile[max(k - 1, 0)], profile[min(k + 1, len(profile) - 1)]
                slope = (high[1] - low[1]) / (high[0] - low[0])
                norm = math.hypot(1, slope)
                gl_normal(x / norm, -slope / norm, z / norm)
                gl_uv(a * RADIUS_M, y)
                gl_vertex(x * radius, y, z * radius)
        gl_end()


def booster_skin() -> None:
    """下段の円筒と、段間リングの奥に露出するタンク上蓋。"""
    lathe(((SKIRT_Y, RADIUS_M), (RING_Y, RADIUS_M)))
    tank_dome()


def tank_dome() -> None:
    """分解後もフィンの付いた上端に残るタンクの蓋。"""
    lathe(
        tuple(
            (RING_Y + dy, r)
            for dy, r in (
                (0.0, 4.43),
                (0.23, 4.1),
                (0.57, 3.32),
                (0.86, 2.32),
                (1.0, 1.1),
                (1.02, 0.0),
            )
        )
    )


def annulus(y: float, inner: float, outer: float, rgb: RGB, sides: int = 64) -> None:
    """筒の端面をふさぎ、中心が開いた円環を作る。"""
    gl_color(*rgb, 1)
    gl_begin(GL_QUAD_STRIP)
    for i in range(sides + 1):
        a = i * math.tau / sides
        for r in (inner, outer):
            gl_vertex(r * math.sin(a), y, r * math.cos(a))
    gl_end()


def engine_bell() -> None:
    """ノズル内壁、補強帯、噴出口の薄い縁を中空のベル形にする。"""
    profile = (
        (0.0, 1.0),
        (0.22, 0.90),
        (0.52, 0.664),
        (0.72, 0.434),
        (0.84, 0.352),
        (0.94, 0.397),
        (1.0, 0.44),
    )
    # 色の4成分目で外壁と内壁を区別し、燃焼時だけ内側を発光させる。
    for sign, shade, kind in ((1, (0.46, 0.395, 0.335), 0.58), (-1, (0.205, 0.15, 0.128), 0.24)):
        gl_color(*shade, kind)
        for (y0, r0), (y1, r1) in pairwise(profile):
            gl_begin(GL_QUAD_STRIP)
            for i in range(33):
                x, z = math.sin(math.tau * i / 32), math.cos(math.tau * i / 32)
                gl_normal(x * sign, sign * (r0 - r1) / (y1 - y0), z * sign)
                for y, r in ((y0, r0), (y1, r1)):
                    radius = r if sign > 0 else r - 0.045
                    gl_uv(i / 32, y)
                    gl_vertex(x * radius, y, z * radius)
            gl_end()
    annulus(0, 0.955, 1.025, (0.58, 0.49, 0.405), 32)
    annulus(0.73, 0, 0.43, (0.014, 0.012, 0.009), 24)
    for y, r in (
        (0, 1.025),
        (0.053, 0.998),
        (0.22, 0.932),
        (0.512, 0.701),
        (0.71, 0.47),
        (0.815, 0.406),
    ):
        cylinder(0, y, 0, r, r - 0.011, 0.022, TITANIUM, 32, False)


def nozzle(model: int, x: float, y: float, z: float, radius: float, length: float) -> None:
    """同じベル形を上段と下段で共有し、真空用は径を大きくする。"""
    gl_push()
    gl_translate(x, y, z)
    gl_scale(radius, length, radius)
    gl_call(model)
    gl_pop()


def engine_positions() -> tuple[tuple[float, float], ...]:
    """下段の33基を中央3基、内周10基、外周20基の順に配置する。"""
    return tuple(
        (radius * math.sin(a), radius * math.cos(a))
        for count, radius, offset in ((3, 0.86, 0), (10, 2.29, 0), (20, 3.69, 0.5))
        for i in range(count)
        for a in (math.tau * (i + offset) / count,)
    )


BOOSTER_ENGINES = engine_positions()


def distant_bell() -> None:
    """飛行画面で数ピクセルになるノズルは、輪郭と縁だけに絞る。"""
    cylinder(0, 0, 0, 1.0, 0.38, 1.0, (0.48, 0.419, 0.39), 10, False)
    gl_color(0.10, 0.067, 0.045, 0.24)
    gl_normal(0, -1, 0)
    gl_uv(0.5, 0.4)
    gl_begin(6)
    gl_vertex(0, 0, 0)
    for i in range(11):
        angle = math.tau * i / 10
        gl_vertex(0.95 * math.sin(angle), 0, 0.95 * math.cos(angle))
    gl_end()
    annulus(0, 0.94, 1.04, TITANIUM, 10)


def fin_mount() -> None:
    """格子翼が動く間も胴体に固定されている軸受け。"""
    for side in (-1, 1):
        box(side * 0.62, 2.26, 4.53, 0.36, 1.52, 0.53, TITANIUM)
        beam((side * 0.62, 1.64, 4.68), (side * 0.83, 2.31, 5.22), 0.23, GRAPHITE)
    box(0, 2.46, 4.90, 2.55, 0.56, 0.70, GRAPHITE)


def grid_fin() -> None:
    """背景が透けて見える格子翼。外周を斜めに切り落とした枠に縦横の桁を渡す。"""
    for row in range(8):
        z = 5.06 + row * 0.49
        half = 1.66 if 0 < row < 7 else 1.33
        box(0, 2.55, z, 2 * half, 0.63, 0.14 if row in (0, 7) else 0.066, GRAPHITE)
    for col in range(-3, 4):
        span = 2.48 if abs(col) == 3 else 3.43
        box(col * 0.54, 2.55, 6.775, 0.15 if abs(col) == 3 else 0.068, 0.67, span, GRAPHITE)
    for side in (-1, 1):
        for near, far in ((5.06, 5.53), (8.49, 8.02)):
            beam((side * 1.26, 2.55, near), (side * 1.62, 2.55, far), 0.16, GRAPHITE, 0.68)


def chine(height: float) -> None:
    """下部の細長い張り出しを、両端で胴に沿うよう絞る。"""
    stations = (
        (0, 0.26, 0.10),
        (1.0, 1.02, 0.81),
        (height - 4, 1.02, 0.81),
        (height - 1, 0.69, 0.39),
        (height, 0.45, 0.02),
    )
    for (y0, w0, d0), (y1, w1, d1) in pairwise(stations):
        lo, hi = SKIRT_Y + 0.22 + y0, SKIRT_Y + 0.22 + y1
        gl_begin(GL_QUAD_STRIP)
        for i in range(9):
            a = math.pi * i / 8
            gl_color(*tint(NICKEL, 0.51 + 0.31 * math.sin(a + 0.55)), 1)
            gl_vertex(w0 * math.cos(a), lo, 4.37 + d0 * math.sin(a))
            gl_vertex(w1 * math.cos(a), hi, 4.37 + d1 * math.sin(a))
        gl_end()
    for y in (2, 5.75, 9.5, height - 4.35):
        gl_begin(GL_QUAD_STRIP)
        gl_color(*TITANIUM, 1)
        for i in range(9):
            a = math.pi * i / 8
            for dy in (0, 0.05):
                gl_vertex(1.03 * math.cos(a), SKIRT_Y + y + dy, 4.37 + 0.82 * math.sin(a))
        gl_end()


def seam(k: int, a: float) -> float:
    """切り口を両隣の外板で共有し、分裂直前には一つの円筒になるようにする。"""
    if k == 0:
        return SKIRT_Y
    if k == len(FRACTURES) - 1:
        return RING_Y
    return (
        FRACTURES[k]
        + 0.33 * math.sin(7 * a + k)
        + 0.21 * math.cos(19 * a - k)
        + 0.24 * math.sin(37 * a + 2 * k)
    )


def split_shell(index: int) -> None:
    """鋼板のUVと被弾痕を、元の機体と同じ高さに保ったまま切り出す。"""
    gl_color(0, 0, 0, 1)
    gl_begin(GL_QUAD_STRIP)
    for i in range(81):
        a = math.tau * i / 80
        x, z = math.sin(a), math.cos(a)
        for j in (index, index + 1):
            y = seam(j, a)
            gl_normal(x, 0, z)
            gl_uv(a * RADIUS_M, y)
            gl_vertex(x * RADIUS_M, y, z * RADIUS_M)
    gl_end()
    if index == 5:
        tank_dome()


def broken_rim(index: int) -> None:
    """中空の裏板、曲がった切断面と、タンク内側の補強材。"""
    for band in range(3):
        gl_begin(GL_QUAD_STRIP)
        for i in range(81):
            a = math.tau * i / 80
            x, z = math.sin(a), math.cos(a)
            lo, hi = (seam(k, a) for k in (index, index + 1))
            for side in (0, 1):
                if band == 0:
                    y = hi if side == 0 else lo
                    r = RADIUS_M - 0.16
                    color = (0.16, 0.164, 0.18)
                    gl_normal(-x, 0, -z)
                else:
                    y = lo if band == 1 else hi
                    r = RADIUS_M - 0.16 * side
                    gl_normal(0, -1 if band == 1 else 1, 0)
                    color = TITANIUM if i % 3 else NICKEL
                gl_color(*color, 1)
                gl_vertex(r * x, y, r * z)
        gl_end()
    low, high = FRACTURES[index : index + 2]
    for y in (max(SKIRT_Y, low) + 1.28, high - 1.2):
        annulus(y, 3.79, 4.4, TITANIUM)
        cylinder(0, y - 0.15, 0, 3.8, 3.8, 0.16, GRAPHITE, 40, False)
    for a in range(0, 360, 45):
        gl_push()
        gl_rotate(a, 0, 1, 0)
        box(0, (low + high) / 2, 4.15, 0.17, high - low - 1.2, 0.25, NICKEL)
        gl_pop()
    if index in (0, 2, 5):
        annulus(max(SKIRT_Y, low) + 1.17, 0, 4.41, GRAPHITE)


def booster_hardware(index: int = -1) -> None:
    """一体の機体と破断後の各部で、配管、翼、回収ピンを共有する。"""
    whole = index < 0
    low, high = (ENGINE_Y, RING_Y + 1.06) if whole else FRACTURES[index : index + 2]
    if not whole:
        broken_rim(index)
    for y, h, r, color in (
        (SKIRT_Y, 0.55, 4.54, GRAPHITE),
        (SKIRT_Y + 0.56, 0.11, 4.56, TITANIUM),
        (SKIRT_Y + 2, 0.10, 4.53, TITANIUM),
        (-36.56, 0.13, 4.53, TITANIUM),
        (-36.23, 0.08, 4.52, NICKEL),
        (-2.00, 0.14, 4.52, TITANIUM),
        (2.14, 0.11, 4.54, TITANIUM),
        (RING_Y - 0.17, 0.17, 4.54, NICKEL),
    ):
        if low <= y < high:
            cylinder(0, y, 0, r, r, h, color, 72, False)
    for angle in FIN_AZIMUTHS:
        gl_push()
        gl_rotate(angle, 0, 1, 0)
        length = 20.8 if angle in (45, 225) else 15.6
        if whole:
            chine(length)
        elif index == 0:
            chine(high - SKIRT_Y - 0.28)
        elif index == 1:
            gl_push()
            gl_translate(0, low - SKIRT_Y, 0)
            chine(length - (low - SKIRT_Y))
            gl_pop()
        if whole or index == 5:
            gl_translate(0, FIN_BASE_Y, 0)
            fin_mount()
            if not whole:
                # 空中分解後は翼も上部の破片に固定する。
                grid_fin()
        gl_pop()
    for y, _ in GAS_PORTS:
        if low <= y < high:
            for angle in (0, 90, 180, 270):
                gl_push()
                gl_rotate(angle, 0, 1, 0)
                gl_translate(0, y, GAS_RADIUS)
                gl_rotate(90, 1, 0, 0)
                cylinder(0, -0.34, 0, 0.34, 0.23, 0.34, TITANIUM, 12)
                cylinder(0, 0, 0, 0.164, 0.166, 0.01, GRAPHITE, 12)
                gl_pop()
    if whole or index == 5:
        for angle in (0, 180):
            gl_push()
            gl_rotate(angle, 0, 1, 0)
            # 両側のピンの下面を回収アームの上面にそろえる。
            box(0, -0.18, 4.54, 1.33, 2.22, 0.32, TITANIUM)
            box(0, 0.35, 5.52, 1.02, 0.70, 2.20, GRAPHITE)
            box(0, 0.375, 6.49, 1.12, 0.75, 0.44, TITANIUM)
            for x in (-0.41, 0.41):
                box(x, 0.36, 5.56, 0.075, 0.75, 1.73, TITANIUM)
            for dx in (-0.37, 0, 0.37):
                box(dx, 0.42, 6.72, 0.14, 0.25, 0.06, GRAPHITE)
            for side in (-1, 1):
                beam((side * 0.47, -1.03, 4.71), (side * 0.47, 0.18, 5.89), 0.20, MODEL_STEEL)
            gl_pop()
    for angle in (19, 108, 199, 288):
        gl_push()
        gl_rotate(angle, 0, 1, 0)
        for x, r in ((-0.19, 0.12), (0.14, 0.095)):
            start = max(low, SKIRT_Y + 1)
            end = min(high, SKIRT_Y + 60.44)
            cylinder(x, start, 4.53, r, r, end - start, NICKEL, 10)
            if whole or index == 5:
                beam((x, SKIRT_Y + 60.44, 4.53), (x, SKIRT_Y + 60.62, 4.38), r * 1.78, TITANIUM)
        for i in range(17):
            if low <= -57.4 + i * 3.55 < high:
                box(0, -57.4 + i * 3.55, 4.57, 0.72, 0.105, 0.23, TITANIUM)
        if whole or index == 5:
            box(0, -2.2, 4.54, 0.62, 2.15, 0.37, MODEL_STEEL)
            box(0, -2.2, 4.74, 0.41, 1.83, 0.052, TITANIUM)
            for y in (-2.99, -1.39):
                box(0, y, 4.77, 0.48, 0.085, 0.054, GRAPHITE)
        if whole or index == 0:
            box(0, -59.09, 4.5, 0.66, 0.68, 0.42, TITANIUM)
        gl_pop()
    if whole or index == 4:
        for angle in (0, 90, 180, 270):
            gl_push()
            gl_rotate(angle, 0, 1, 0)
            for col in (-2, -1, 0, 1, 2):
                box(col * 0.30, -8.34, 4.5 - 0.011 * col**2, 0.19, 1.35, 0.10, GRAPHITE)
            box(0, -8.35, 4.64, 0.52, 0.38, 0.25, TITANIUM)
            gl_pop()
    if whole or index == 0:
        cylinder(0, SKIRT_Y - 0.14, 0, 4.48, 4.51, 0.14, GRAPHITE, 72)
        annulus(SKIRT_Y - 0.145, 0, 4.5, (0.27, 0.255, 0.255), 80)


def engine_cluster(bell: int, detailed: bool) -> None:
    """外周30基と固定部。中央3基のベルは回収時に個別の支点で向きを変える。"""
    if detailed:
        heat_shield()
    for i, (x, z) in enumerate(BOOSTER_ENGINES):
        if i >= 3:
            y = ENGINE_Y if i < 13 else ENGINE_Y + 0.20
            nozzle(bell, x, y, z, 0.54, SKIRT_Y - y)
        if detailed:
            engine_mount(x, z, i < 13)


def heat_shield() -> None:
    """ノズル群の間を埋める分割式の遮熱板と外周のボルト。"""
    for r in (1.52, 2.94, 3.06, 4.31, 4.46):
        cylinder(0, SKIRT_Y - 0.20, 0, r, r, 0.06, MODEL_STEEL, 80, False)
        annulus(SKIRT_Y - 0.205, r - 0.024, r + 0.022, TITANIUM, 80)
    for i in range(20):
        gl_push()
        gl_rotate(i * 18, 0, 1, 0)
        box(0, SKIRT_Y - 0.20, 3.69, 0.063, 0.084, 1.45, TITANIUM)
        box(0, SKIRT_Y + 0.085, 4.511, 0.24, 0.5, 0.13, TITANIUM)
        for r in (3.20, 4.12):
            cylinder(0, SKIRT_Y - 0.254, r, 0.094, 0.094, 0.123, MODEL_DARK, 8)
            cylinder(0, SKIRT_Y - 0.262, r, 0.052, 0.052, 0.018, NICKEL, 6)
        if i % 2:
            box(0, SKIRT_Y - 0.18, 2.24, 0.076, 0.082, 1.45, MODEL_STEEL)
        gl_pop()


def engine_mount(x: float, z: float, steerable: bool) -> None:
    """エンジンの取付部。内側には推力偏向用の支柱も設ける。"""
    gl_push()
    gl_translate(x, 0, z)
    cylinder(0, SKIRT_Y - 0.65, 0, 0.41, 0.54, 0.51, GRAPHITE, 12, False)
    annulus(SKIRT_Y - 0.65, 0.31, 0.42, TITANIUM, 16)
    cylinder(0, SKIRT_Y - 0.43, 0, 0.47, 0.48, 0.035, TITANIUM, 16, False)
    if steerable:
        for angle in (0, 120, 240):
            gl_push()
            gl_rotate(angle, 0, 1, 0)
            beam((0, SKIRT_Y - 0.18, 0.58), (0, SKIRT_Y - 0.85, 0.37), 0.077, TITANIUM)
            gl_pop()
    gl_pop()


def hot_stage_ring() -> None:
    """分離時に上段の排気を横へ逃がす段間部。窓は実際に開けておく。"""
    for y, h in ((RING_Y, 0.17), (RING_Y + 0.99, 0.10), (JOINT_Y - 0.18, 0.18)):
        cylinder(0, y, 0, 4.53, 4.53, h, NICKEL, 80, False)
        cylinder(0, y, 0, 4.41, 4.41, h, TITANIUM, 80, False)
        for end in (y, y + h):
            annulus(end, 4.41, 4.53, TITANIUM, 80)
    for i in range(72):
        gl_push()
        gl_rotate(i * 360 / 72, 0, 1, 0)
        box(0, (JOINT_Y + RING_Y) / 2, 4.46, 0.098 if i % 9 else 0.39, 1.94, 0.14, NICKEL)
        if not i % 9:
            for y in (7.23, 8.16):
                box(0, y, 4.54, 0.134, 0.24, 0.045, GRAPHITE)
        gl_pop()


# 上段の円錐部には、先端に向かって曲率の増す複数の断面を使う。
SHIP_PROFILE = (
    (0.0, 4.5),
    (29.0, 4.5),
    (32.0, 4.48),
    (34.0, 4.43),
    (36.0, 4.31),
    (38.0, 4.12),
    (40.0, 3.84),
    (42.0, 3.43),
    (44.0, 2.90),
    (46.0, 2.22),
    (47.0, 1.80),
    (48.0, 1.35),
    (49.0, 0.82),
    (49.70, 0.42),
    (49.91, 0.25),
    (SHIP_HEIGHT, 0.0),
)
# フラップは胴に埋まる付け根から始め、外縁と前縁を面取りする。
AFT_FLAP = ((4.25, 0.22), (8.50, 0.22), (9.04, 0.80), (9.04, 6.4), (8.70, 7.71), (4.26, 15.35))
FORWARD_FLAP = (
    (4.13, 33.6),
    (6.82, 33.87),
    (7.1, 34.37),
    (7.1, 36.28),
    (6.73, 37.46),
    (3.02, 43.58),
)


def flap_surface(outline: tuple[tuple[float, float], ...], side: int) -> None:
    """翼の表面と裏面を描き分け、外端を少し薄くする。"""
    for face in (-1, 1):
        gl_color(1, 1, float(face == 1), 1)
        gl_normal(0.055 * face * side, 0, face)
        gl_begin(6)
        for x, y in outline:
            gl_uv(x, y)
            gl_vertex(side * x, y, face * (0.59 - 0.045 * x))
        gl_end()


def ship_skin() -> None:
    """上段のノーズ、胴体、前後2対のフラップに耐熱面とステンレス面を作る。"""
    lathe(SHIP_PROFILE, ship=True)
    for side in (-1, 1):
        flap_surface(AFT_FLAP, side)
        flap_surface(FORWARD_FLAP, side)


def flap_edges(outline: tuple[tuple[float, float], ...], side: int) -> None:
    """翼の表裏の間に炭色の縁を張り、ヒンジと根元の覆いを付ける。"""
    for (x0, y0), (x1, y1) in pairwise(outline + (outline[0],)):
        z0, z1 = 0.59 - 0.045 * x0, 0.59 - 0.045 * x1
        quad(
            (
                (side * x0, y0, -z0),
                (side * x1, y1, -z1),
                (side * x1, y1, z1),
                (side * x0, y0, z0),
            ),
            GRAPHITE,
        )
        beam((side * x0, y0, -z0), (side * x1, y1, -z1), 0.115, GRAPHITE)
    for (y0, x0), (y1, x1) in pairwise(SHIP_PROFILE):
        low = max(y0, outline[0][1])
        high = min(y1, outline[-1][1])
        if high <= low:
            continue
        r0 = x0 + (x1 - x0) * (low - y0) / (y1 - y0)
        r1 = x0 + (x1 - x0) * (high - y0) / (y1 - y0)
        beam((side * r0, low, 0), (side * r1, high, 0), 0.44, TITANIUM, 0.94)
        beam((side * r0, low, -0.47), (side * r1, high, -0.47), 0.16, NICKEL, 0.1)


def ship_hardware(bell: int) -> None:
    """上段のフラップの縁、船尾の配管と3基ずつの海面用・真空用ノズル。"""
    for side in (-1, 1):
        flap_edges(AFT_FLAP, side)
        flap_edges(FORWARD_FLAP, side)
        for y in (1.8, 5.8, 9.8, 13.3):
            box(side * 4.52, y, 0, 0.53, 0.51, 1.06, GRAPHITE)
    cylinder(0, 0, 0, 4.55, 4.55, 0.17, GRAPHITE, 80, False)
    cylinder(0, 2.62, 0, 4.46, 4.46, 0.12, MODEL_DARK, 64)
    for i in range(3):
        angle = math.tau * i / 3
        co, si = math.cos(angle), math.sin(angle)
        nozzle(bell, 2.76 * co, 0.02, 2.76 * si, 1.26, 2.62)
        nozzle(bell, -0.92 * co, 0.10, -0.92 * si, 0.59, 2.54)
    for x in (-0.13, 0.13):
        cylinder(x, 2.6, -4.5, 0.105, 0.105, 28.0, NICKEL, 10, False)
        for y, dy in ((2.6, -0.26), (30.60, 0.26)):
            beam((x, y, -4.5), (x, y + dy, -4.31), 0.19, TITANIUM)
    for y in range(4, 31, 2):
        box(0, y, -4.54, 0.67, 0.105, 0.24, TITANIUM)
    for y in (3.1, 30.32):
        box(0, y, -4.54, 0.57, 0.77, 0.23, TITANIUM)
    for sign in (-1, 1):
        gl_push()
        gl_rotate(sign * 27, 0, 1, 0)
        for i in range(3):
            box(0.36 * (i - 1), 28.65, -4.51, 0.23, 0.55, 0.065, GRAPHITE)
        gl_pop()


GUNMETAL = (0.20, 0.231, 0.26)
FRAME = (0.32, 0.346, 0.368)
SHAFT = (0.435, 0.454, 0.462)
LIGHT_STEEL = (0.66, 0.685, 0.694)
PIPE = (0.74, 0.75, 0.745)
VAPOR_WHITE = (0.89, 0.889, 0.861)
BASALT = (0.138, 0.15, 0.166)
BLAST_PLATE = (0.24, 0.218, 0.196)
CONCRETE = (0.67, 0.641, 0.591)
SAFETY = (0.92, 0.56, 0.12)
RUST = (0.61, 0.276, 0.129)
SIGNAL = (1.0, 0.22, 0.07)

# 頂点のアルファ成分で金属・コンクリート・地面などの材質を指定する。
METAL, PAINT, STONE, LAMP, YARD, SHORE, ROAD = 1.0, 0.85, 0.70, 0.55, 0.40, 0.25, 0.10


def rounded_part(
    center: Point, radii: Point, color: RGB, gloss: float = 0.0, steps: int = 20
) -> None:
    """首、翼、風防などの丸い部品に上からの光と空や海の反射を載せる。"""
    x, y, z = center
    rx, ry, rz = radii
    rings = steps // 2
    for j in range(rings):
        gl_begin(GL_QUAD_STRIP)
        for i in range(steps + 1):
            a = i * math.tau / steps
            for k in (j, j + 1):
                b = math.pi * (k / rings - 0.5)
                nx, ny, nz = math.cos(b) * math.cos(a), math.sin(b), math.cos(b) * math.sin(a)
                light = clamp(0.66 * ny - 0.32 * nx + 0.42 * nz, -0.46, 1.0)
                rim = (1 - abs(nz)) ** 3
                spec = gloss * max(0.0, ny * 0.49 - nx * 0.33 + nz * 0.806) ** 39
                bounce = max(0.0, -ny) * 0.19
                red, green, blue = tint(color, 0.73 + 0.45 * light)
                gl_color(
                    red + spec + rim * 0.14,
                    green + spec + rim * 0.17 + bounce * 0.33,
                    blue + spec + rim * 0.19 + bounce * 0.74,
                    1,
                )
                gl_normal(nx / rx, ny / ry, nz / rz)
                gl_uv(2.0 + gloss, 0.73 + 0.45 * light)
                gl_vertex(x + nx * rx, y + ny * ry, z + nz * rz)
        gl_end()
    gl_uv(0, 0)


def saucer() -> None:
    """ドーム、発光する窓と推進器を持つ円盤。"""
    body = (0.32, 0.38, 0.53)
    edge = (0.083, 0.114, 0.208)
    glow = (0.2, 0.94, 1.0)
    for y, low, high, h, tone in (
        (-0.223, 0.244, 0.301, 0.051, edge),
        (-0.177, 0.32, 0.41, 0.038, glow),
        (-0.141, 0.39, 0.733, 0.093, body),
        (-0.06, 0.723, 0.829, 0.053, edge),
        (-0.008, 0.829, 0.827, 0.022, glow),
        (0.014, 0.807, 0.769, 0.054, edge),
        (0.067, 0.769, 0.472, 0.108, MODEL_SILVER),
        (0.173, 0.469, 0.409, 0.044, body),
        (0.213, 0.409, 0.376, 0.017, glow),
    ):
        cylinder(0, y, 0, low, high, h, tone, 48)
    cylinder(0, 0.183, 0, 0.417, 0.405, 0.044, (0.082, 0.125, 0.189), 64)
    rounded_part((0, 0.191, 0), (0.37, 0.263, 0.37), (0.086, 0.49, 0.8), 0.93, 48)
    for i in range(32):
        gl_push()
        gl_rotate(i * 11.25, 0, 1, 0)
        box(0, 0.192, 0.435, 0.057, 0.027, 0.026, (0.038, 0.078, 0.129))
        box(0, 0.199, 0.449, 0.038, 0.009, 0.006, glow if i % 3 else MODEL_AMBER)
        box(0, -0.043, 0.805, 0.049, 0.024, 0.026, (0.392, 0.421, 0.486))
        gl_pop()
    for i in range(16):
        a = i / 16 * math.tau
        x, z = math.cos(a), math.sin(a)
        rounded_part(
            (0.78 * x, 0.041, 0.78 * z),
            (0.043, 0.026, 0.043),
            (1.0, 0.51, 0.096) if i % 4 == 0 else (0.67, 1.0, 1.0),
            0.46,
            10,
        )
        beam((0.472 * x, 0.18, 0.472 * z), (0.736 * x, 0.085, 0.736 * z), 0.015, edge)
        if i % 4 == 0:
            rounded_part(
                (0.546 * x, 0.164, 0.546 * z), (0.038, 0.022, 0.038), MODEL_WHITE, 0.52, 10
            )


def gull() -> None:
    """翼を除くカモメの胴体、尾羽、目とくちばしを描く。"""
    plumage = (0.993, 0.982, 0.963)
    for side in (-1, 1):
        for j in range(3):
            gl_push()
            gl_translate(-0.414, 0.021, side * 0.041 * j)
            gl_rotate(-8, 0, 0, 1)
            rounded_part((0, 0, 0), (0.183 - 0.025 * j, 0.032, 0.058), (0.76, 0.83, 0.91), 0, 12)
            gl_pop()
        beam(
            (-0.29, -0.012, 0.036 * side),
            (-0.459, -0.076, 0.046 * side),
            0.022,
            (0.97, 0.365, 0.045),
        )
    rounded_part((-0.025, 0, 0), (0.403, 0.145, 0.148), plumage, 0.12, 28)
    rounded_part((0.205, 0.056, 0), (0.175, 0.122, 0.128), plumage, 0.08)
    rounded_part((0.31, 0.107, 0), (0.149, 0.134, 0.139), plumage, 0.14, 28)
    rounded_part((0.493, 0.091, 0), (0.112, 0.032, 0.052), (1.0, 0.605, 0.057), 0.36)
    rounded_part((0.577, 0.076, 0), (0.029, 0.028, 0.028), (0.87, 0.326, 0.052), 0.19, 12)
    rounded_part((0.481, 0.059, 0), (0.085, 0.02, 0.05), (0.92, 0.252, 0.042), 0.19, 12)
    for side in (-1, 1):
        rounded_part(
            (0.354, 0.142, 0.123 * side), (0.032, 0.034, 0.017), (0.96, 0.665, 0.21), 0, 14
        )
        rounded_part(
            (0.354, 0.142, 0.135 * side), (0.024, 0.026, 0.012), (0.02, 0.025, 0.04), 0.05, 14
        )
        rounded_part((0.363, 0.151, 0.146 * side), (0.008, 0.008, 0.006), plumage, 0, 10)


def bird_wing() -> None:
    """肩から先へ細くなるカモメの翼。先端の風切羽を一枚ずつずらす。"""
    border = (
        (0.142, 0.0, 0.071, -0.206),
        (0.116, 0.085, 0.298, -0.227),
        (0.02, 0.148, 0.486, -0.242),
        (-0.057, 0.163, 0.592, -0.266),
        (-0.19, 0.171, 0.69, -0.285),
    )
    for k, (a, b) in enumerate(pairwise(border)):
        for left, right, tone in (
            (0.0, 0.25, (0.986, 0.986, 1.0)),
            (0.25, 0.83, (0.754, 0.819, 0.908)),
            (0.83, 1.0, (0.96, 0.97, 1.0)),
        ):
            strip = []
            for (front, y, z, back), v in ((a, left), (b, left), (b, right), (a, right)):
                strip.append((front + (back - front) * v, y + 0.032 * math.sin(math.pi * v), z))
            quad(tuple(strip), tint(tone, 1.0 - k * 0.052))
    # 重なる次列風切。細い羽軸は横から見える縁にも陰影を付ける。
    for i in range(11):
        gl_push()
        gl_translate(
            -0.141 - 0.046 * (i / 10) ** 2,
            -0.006 + 0.152 * math.sin(i * 0.13 + 0.19),
            0.108 + i * 0.046,
        )
        gl_rotate(-13.0 - 0.84 * i, 0, 1, 0)
        rounded_part(
            (-0.024, 0.0, 0.0),
            (0.109 - 0.0016 * i, 0.011, 0.037),
            (0.751, 0.811, 0.856),
            0.06,
            12,
        )
        rounded_part((-0.106, 0.0, 0.004), (0.031, 0.009, 0.027), (0.948, 0.953, 0.954), 0.0, 10)
        gl_pop()
    for i in range(5):
        gl_push()
        gl_translate(-0.121 - i * 0.035, 0.167, 0.587)
        gl_rotate(-24 - 5 * i, 0, 1, 0)
        col = (0.11, 0.17, 0.255) if i < 4 else (0.31, 0.38, 0.48)
        rounded_part((0, 0, 0.19 - i * 0.013), (0.034, 0.017, 0.229 - 0.015 * i), col, 0, 12)
        rounded_part((0, 0, 0.389 - i * 0.026), (0.015, 0.009, 0.024), MODEL_WHITE, 0, 10)
        gl_pop()


def roast_chicken() -> None:
    """焼き上がった一羽の胴、折り畳んだ手羽、骨付きのももを組み立てる。"""
    honey = (0.97, 0.45, 0.086)
    caramel = (0.82, 0.279, 0.043)
    toasted = (0.59, 0.155, 0.023)
    bone = (1.0, 0.956, 0.831)
    rounded_part((-0.105, 0.016, 0), (0.415, 0.313, 0.306), honey, 0.20, 36)
    rounded_part((-0.338, -0.021, 0), (0.217, 0.217, 0.226), caramel, 0.18, 28)
    for side in (-1, 1):
        gl_push()
        gl_scale(1, 1, side)
        # 手羽を胸の脇に折り込み、もも肉から短い白い骨を出す。
        gl_push()
        gl_translate(-0.319, -0.042, 0.214)
        gl_rotate(32, 0, 0, 1)
        rounded_part((0, 0, 0), (0.168, 0.086, 0.082), caramel, 0.17)
        rounded_part((-0.092, 0.057, 0.008), (0.063, 0.093, 0.061), toasted, 0.13)
        gl_pop()
        gl_translate(0.143, -0.032, 0.232)
        gl_rotate(-9, 0, 1, 0)
        gl_rotate(16, 0, 0, 1)
        rounded_part((0, 0, 0), (0.244, 0.161, 0.157), caramel, 0.20, 30)
        rounded_part((0.148, 0, 0), (0.164, 0.107, 0.103), honey, 0.19, 26)
        rounded_part((0.265, 0, 0), (0.059, 0.087, 0.083), toasted, 0.14)
        rounded_part((0.37, 0, 0), (0.107, 0.035, 0.037), bone, 0.0)
        for y in (-0.034, 0.034):
            rounded_part((0.471, y, 0), (0.052, 0.046, 0.051), bone, 0.0)
        gl_pop()


def seal() -> None:
    """アザラシの丸い口元、斑点、ひれと背中の小型ジェットを描く。"""
    coat = (0.81, 0.872, 0.916)
    white = (1.0, 0.98, 0.926)
    dark = (0.02, 0.028, 0.044)
    fin = (0.358, 0.47, 0.612)
    for side in (-1, 1):
        gl_push()
        gl_rotate(side * 18, 0, 1, 0)
        gl_rotate(-9, 0, 0, 1)
        rounded_part((-0.648, -0.044, 0), (0.209, 0.065, 0.115), fin, 0.15, 16)
        gl_pop()
    rounded_part((-0.077, 0, 0), (0.59, 0.258, 0.255), coat, 0.09, 32)
    rounded_part((-0.004, -0.066, 0), (0.486, 0.202, 0.25), white, 0.04, 24)
    rounded_part((0.403, 0.092, 0), (0.274, 0.248, 0.246), coat, 0.17, 28)
    for side in (-1, 1):
        for x, y, z, r in (
            (-0.44, 0.07, 0.175, 0.029),
            (-0.373, 0.021, 0.209, 0.019),
            (-0.241, 0.065, 0.231, 0.028),
            (0.251, 0.108, 0.198, 0.022),
            (0.316, 0.127, 0.227, 0.016),
        ):
            rounded_part((x, y, z * side), (r * 1.27, r, 0.013), (0.366, 0.46, 0.564), 0, 10)
        gl_push()
        gl_translate(0.099, -0.044, 0.222 * side)
        gl_rotate(35, 0, 0, 1)
        rounded_part((-0.129, 0, 0), (0.18, 0.072, 0.055), fin, 0.21, 18)
        gl_pop()
        rounded_part((0.486, 0.161, 0.219 * side), (0.044, 0.052, 0.029), dark, 0.16, 18)
        rounded_part((0.499, 0.18, 0.247 * side), (0.013, 0.015, 0.009), white, 0.43, 10)
        rounded_part((0.61, 0.068, 0.116 * side), (0.131, 0.094, 0.09), white, 0.08)
        for i in range(3):
            beam(
                (0.621, 0.083 - i * 0.027, side * 0.198),
                (0.476, 0.064 - i * 0.05, side * 0.282),
                0.008,
                (0.173, 0.20, 0.284),
            )
        # 推進器は体の両側に固定し、噴射は飛行中だけ動かす。
        z = 0.173 * side
        gl_push()
        gl_translate(-0.105, 0.216, z)
        gl_rotate(-90, 0, 0, 1)
        cylinder(0, -0.294, 0, 0.085, 0.081, 0.039, MODEL_SILVER, 20)
        cylinder(0, -0.276, 0, 0.083, 0.109, 0.09, MODEL_DARK, 20)
        for y in (-0.266, -0.242, -0.218):
            cylinder(0, y, 0, 0.11, 0.109, 0.009, (0.34, 0.39, 0.44), 20)
        cylinder(0, -0.201, 0, 0.114, 0.111, 0.38, (1.0, 0.257, 0.042), 22)
        cylinder(0, -0.134, 0, 0.116, 0.116, 0.044, MODEL_AMBER, 20)
        for y in (-0.151, -0.071, 0.111, 0.151):
            cylinder(0, y, 0, 0.118, 0.118, 0.011, MODEL_DARK, 20)
        cylinder(0, 0.117, 0, 0.115, 0.115, 0.031, MODEL_SILVER, 20)
        box(0.0, 0.023, 0.11 * side, 0.046, 0.089, 0.013, (0.118, 0.14, 0.158))
        box(0.0, 0.036, 0.118 * side, 0.023, 0.038, 0.006, MODEL_AMBER)
        rounded_part((0, 0.172, 0), (0.112, 0.108, 0.113), (1.0, 0.363, 0.057), 0.31, 16)
        gl_pop()
        for j in range(4):
            t = 0.79 + j * 0.19
            at = (0.607, 0.084 - j * 0.018, 0.196 * side)
            end = (0.535 - 0.056 * t, 0.143 - 0.069 * j, (0.282 + 0.032 * t) * side)
            beam(at, end, 0.0037, (0.856, 0.889, 0.866))
    rounded_part((0.704, 0.114, 0), (0.055, 0.041, 0.082), dark, 0.4, 20)
    rounded_part((0.665, -0.019, 0), (0.044, 0.017, 0.071), dark, 0, 12)


def orbital_wreck() -> None:
    """折れた太陽電池と金色の断熱材を回転させる、姿勢を失った人工衛星。"""
    gold = (0.92, 0.56, 0.12)
    ice = (0.81, 0.89, 0.98)
    for side in (-1, 1):
        gl_push()
        gl_scale(side, 1, 1)
        tube((0.14, 0, 0), (0.58, 0, 0), 0.029, ice)
        gl_rotate(-13 if side > 0 else 7, 1, 0, 0)
        for i in range(4):
            x = 0.244 + i * 0.109
            for row in range(3):
                if side < 0 and i == 3 and row != 0:
                    continue
                y = (row - 1) * 0.101
                slab(x, y, 0, 0.109, 0.101, 0.019, (0.39, 0.58, 0.78))
                slab(x, y, 0, 0.101, 0.092, 0.024, (0.027, 0.128, 0.39 + 0.064 * ((i + row) % 3)))
                for stripe in (-0.024, 0, 0.024):
                    slab(x + stripe, y, 0, 0.0025, 0.09, 0.026, (0.27, 0.50, 0.75))
        tube((0.18, -0.16, 0), (0.52 if side < 0 else 0.644, -0.16, 0), 0.01, ice)
        tube((0.18, 0.16, 0), (0.64, 0.16, 0), 0.01, ice)
        gl_pop()
    gl_push()
    gl_rotate(18, 0, 1, 0)
    slab(0, 0, 0, 0.31, 0.351, 0.292, MODEL_BLUE)
    slab(0, 0.026, 0, 0.329, 0.246, 0.317, gold)
    # 面ごとに傾きを変え、断熱シートのしわを作る。
    for j in range(5):
        for i in range(5):
            gl_push()
            gl_translate((i - 2) * 0.062, (j - 2) * 0.046 + 0.024, 0.16)
            gl_rotate(math.sin(3 * i + 7 * j) * 16, 0, 1, 0)
            gl_rotate(math.cos(5 * i + 2 * j) * 18, 1, 0, 0)
            slab(0, 0, 0, 0.063, 0.051, 0.016, tint(gold, 0.76 + 0.23 * math.cos(i + 5 * j)))
            gl_pop()
    for y in (-0.109, 0.154):
        slab(0, y, 0, 0.359, 0.017, 0.34, ice)
    drum(0, -0.239, 0, 0.087, 0.062, MODEL_STEEL, top=0.056)
    drum(0, 0.165, 0, 0.028, 0.11, ice)
    drum(0, 0.252, 0, 0.047, 0.058, ice, top=0.144)
    drum(0, 0.310, 0, 0.139, 0.008, MODEL_BLUE)
    for s in (-1, 1):
        tube((s * 0.118, 0.31, 0), (0, 0.39, 0), 0.008, ice)
        tube((s * 0.14, -0.12, 0), (s * 0.224, -0.311, 0.022), 0.007, ice)
    rounded_part((0, 0.384, 0), (0.026, 0.021, 0.026), gold)
    gl_pop()


def meteor_rock() -> None:
    """同じ頂点を隣の三角形と共有し、表面に起伏のある岩石を作る。"""

    def corner(i: int, j: int) -> Point:
        """極を閉じた球面を大小のうねりで削る。"""
        a = i % 22 * math.tau / 22
        b = math.pi * (j / 13 - 0.5)
        x, y, z = math.cos(b) * math.cos(a), math.sin(b), math.cos(b) * math.sin(a)
        r = (
            0.353
            + 0.044 * math.sin(x * 5 + y * 4) * math.cos(z * 6 - y)
            + 0.021 * math.sin(14 * x - 9 * z - 7 * y)
        )
        return (x * r * 1.06, y * r * 0.92, z * r)

    gl_begin(4)
    for j in range(13):
        for i in range(22):
            a, b, c, d = corner(i, j), corner(i + 1, j), corner(i + 1, j + 1), corner(i, j + 1)
            for tri in ((a, b, c), (a, c, d)):
                gl_color(0.275, 0.205, 0.174, 1)
                for v in tri:
                    gl_normal(*v)
                    gl_vertex(*v)
    gl_end()


def wing_panel(points: tuple[Point, ...], colour: RGB, thickness: float) -> None:
    """翼の上下の外板と翼端面を閉じる。"""
    a = tuple((x, y + thickness, z) for x, y, z in points)
    b = tuple((x, y - thickness, z) for x, y, z in points)
    quad(a, colour)
    quad(tuple(reversed(b)), tint(colour, 0.76))
    for i in range(len(a)):
        quad((a[i - 1], a[i], b[i], b[i - 1]), tint(colour, 0.7))


def survey_jet() -> None:
    """高翼、双発ターボファンと橙色の垂直尾翼を備えた観測機。"""
    white = (0.92, 0.955, 0.992)
    orange = (1.0, 0.25, 0.038)
    blue = (0.032, 0.112, 0.226)
    glass = (0.018, 0.118, 0.186)
    gl_push()
    gl_rotate(-19, 1, 0, 0)
    body = (
        (-0.73, 0.076, 0.011),
        (-0.62, 0.042, 0.041),
        (-0.41, 0.005, 0.078),
        (-0.24, 0, 0.098),
        (0.34, 0, 0.098),
        (0.435, 0.005, 0.093),
        (0.513, -0.008, 0.072),
        (0.575, -0.019, 0.049),
        (0.626, -0.026, 0.025),
        (0.64, -0.026, 0.004),
    )
    for (x1, y1, r1), (x2, y2, r2) in pairwise(body):
        for j in range(24):
            a, b = j * math.tau / 24, (j + 1) * math.tau / 24
            shade = blue if 13 <= j < 17 else white
            if j in (12, 17):
                shade = orange
            gl_begin(GL_QUADS)
            for angle, x, y, r in (
                (a, x1, y1, r1),
                (b, x1, y1, r1),
                (b, x2, y2, r2),
                (a, x2, y2, r2),
            ):
                gl_color(*shade, 1)
                gl_normal((r1 - r2) / (x2 - x1), math.sin(angle), math.cos(angle))
                gl_uv(2.36, 1)
                gl_vertex(x, y + r * math.sin(angle), r * math.cos(angle))
            gl_end()
    gl_uv(0, 0)
    rounded_part((0.452, 0.044, 0), (0.079, 0.049, 0.091), glass, 0.84)
    slab(0.457, 0.057, 0, 0.01, 0.07, 0.181, white)
    for j in range(6):
        rounded_part((0.343 - j * 0.065, 0.027, 0), (0.018, 0.021, 0.099), blue, 0.45, 10)
    for side in (-1, 1):
        gl_push()
        gl_scale(1, 1, side)
        wing_panel(
            (
                (0.162, 0.045, 0.061),
                (-0.176, 0.124, 0.748),
                (-0.268, 0.124, 0.748),
                (-0.155, 0.04, 0.061),
            ),
            white,
            0.012,
        )
        wing_panel(
            (
                (-0.153, 0.117, 0.70),
                (-0.175, 0.127, 0.76),
                (-0.279, 0.127, 0.76),
                (-0.267, 0.117, 0.70),
            ),
            orange,
            0.016,
        )
        tube((-0.233, 0.134, 0.741), (-0.26, 0.192, 0.758), 0.021, blue, 0.048)
        wing_panel(
            (
                (-0.467, 0.08, 0.02),
                (-0.683, 0.086, 0.309),
                (-0.751, 0.086, 0.309),
                (-0.633, 0.08, 0.017),
            ),
            white,
            0.011,
        )
        slab(0.009, 0.009, 0.269, 0.088, 0.092, 0.022, MODEL_STEEL)
        gl_push()
        gl_translate(0.02, -0.057, 0.271)
        gl_rotate(-90, 0, 0, 1)
        drum(0, -0.132, 0, 0.042, 0.084, MODEL_STEEL, top=0.06)
        drum(0, -0.055, 0, 0.064, 0.166, white, top=0.078)
        drum(0, 0.104, 0, 0.081, 0.023, orange)
        drum(0, 0.128, 0, 0.065, 0.003, blue)
        drum(0, 0.132, 0, 0.022, 0.018, MODEL_SILVER, top=0.004)
        gl_pop()
        gl_pop()
    for side in (-1, 1):
        z = side * 0.011
        quad(
            ((-0.722, 0.07, z), (-0.767, 0.312, z), (-0.682, 0.312, z), (-0.462, 0.063, z)),
            orange,
        )
        quad(
            (
                (-0.761, 0.264, z * 1.2),
                (-0.767, 0.316, z * 1.2),
                (-0.68, 0.316, z * 1.2),
                (-0.63, 0.264, z * 1.2),
            ),
            blue,
        )
        quad(
            (
                (-0.747, 0.18, z * 1.3),
                (-0.752, 0.206, z * 1.3),
                (-0.57, 0.178, z * 1.3),
                (-0.55, 0.152, z * 1.3),
            ),
            white,
        )
    gl_pop()


def drone_body() -> None:
    """防振ジンバル付きのカメラと4本のアーム。ローターだけ毎フレーム回す。"""
    casing = (1.0, 0.385, 0.046)
    shell = (0.078, 0.099, 0.128)
    rounded_part((0, 0.012, 0), (0.259, 0.118, 0.211), shell, 0.51)
    rounded_part((0.015, 0.073, 0), (0.225, 0.088, 0.199), casing, 0.49)
    for s in (-1, 1):
        for z in (-0.185, 0.185):
            a = (0.414 * s, 0.103, z)
            tube((0.112 * s, 0, 0), a, 0.049, MODEL_BLUE, round_tube=True)
            drum(a[0], 0.055, z, 0.059, 0.09, shell)
            drum(a[0], 0.129, z, 0.061, 0.018, casing)
            drum(a[0], 0.145, z, 0.019, 0.033, MODEL_STEEL)
        tube((s * 0.115, -0.046, 0.055), (s * 0.208, -0.243, 0.096), 0.021, MODEL_DARK)
        tube((s * 0.225, -0.242, 0.09), (s * 0.131, -0.242, 0.09), 0.025, MODEL_WHITE)
    tube((0.058, -0.017, 0), (0.071, -0.16, 0), 0.09, MODEL_STEEL)
    rounded_part((0.068, -0.169, 0), (0.092, 0.082, 0.101), shell, 0.62)
    rounded_part((0.084, -0.178, 0.086), (0.062, 0.055, 0.036), (0.031, 0.41, 0.58), 0.97)
    slab(0.166, 0.017, 0.13, 0.11, 0.038, 0.042, MODEL_DARK)
    for i in range(3):
        slab(0.145 + i * 0.023, 0.018, 0.156, 0.009, 0.021, 0.008, (0.042, 0.95, 0.83))


def rescue_balloon() -> None:
    """白と緑のゴアを縫い合わせた気球。回復マークと吊りかごは一緒に揺れる。"""
    green = (0.014, 0.731, 0.409)
    fabric = (0.974, 0.998, 0.926)
    rib = (0.052, 0.33, 0.238)
    rings = (
        (-0.321, 0.089),
        (-0.264, 0.158),
        (-0.14, 0.251),
        (0.01, 0.353),
        (0.133, 0.384),
        (0.27, 0.36),
        (0.374, 0.292),
        (0.439, 0.211),
        (0.481, 0.117),
        (0.49, 0.024),
    )
    for k in range(16):
        color = green if k % 4 in (0, 1, 2) else fabric
        for j in range(5):
            a = math.tau * (k + j / 5) / 16
            b = math.tau * (k + (j + 1) / 5) / 16
            gl_begin(GL_QUAD_STRIP)
            for y, r in rings:
                for angle, num in ((a, j), (b, j + 1)):
                    radius = r * (1 + 0.035 * math.sin(num * math.pi / 5))
                    gl_color(*color, 1)
                    gl_vertex(radius * math.cos(angle), y, radius * math.sin(angle))
            gl_end()
    for s in (-1, 1):
        for z in (-0.065, 0.065):
            tube((s * 0.088, -0.253, z), (s * 0.094, -0.464, z), 0.009, rib)
    drum(0, -0.328, 0, 0.096, 0.027, rib, top=0.116)
    rounded_part((0, -0.34, 0), (0.031, 0.052, 0.036), (1.0, 0.584, 0.064))
    slab(0, -0.506, 0, 0.198, 0.12, 0.151, (0.635, 0.296, 0.092))
    for y in (-0.558, -0.453):
        slab(0, y, 0, 0.209, 0.021, 0.162, MODEL_WARM)
    for x in (-0.075, 0, 0.075):
        slab(x, -0.5, 0.078, 0.012, 0.102, 0.01, MODEL_DARK)
    # 印を曲面から少し浮かせ、逆光でも識別できるようにする。
    rounded_part((0, 0.105, 0.335), (0.226, 0.226, 0.075), (0.01, 0.36, 0.21), 0.04)
    slab(0, 0.105, 0.412, 0.302, 0.095, 0.01, (1, 1, 1))
    slab(0, 0.105, 0.413, 0.098, 0.30, 0.01, (1, 1, 1))


def penguin_pilot() -> None:
    """オリジナルの飛行士。橙色のヘルメットと風になびく赤いスカーフを付ける。"""
    navy = (0.012, 0.065, 0.138)
    foam = (0.98, 0.985, 0.914)
    orange = (1.0, 0.41, 0.024)
    red = (0.99, 0.048, 0.034)
    rounded_part((0, -0.056, 0), (0.279, 0.332, 0.231), navy, 0.42, 28)
    rounded_part((0.069, -0.092, 0.108), (0.234, 0.26, 0.156), foam, 0.14, 28)
    for s in (-1, 1):
        rounded_part((0.091 * s, -0.363, 0.025 * s), (0.119, 0.055, 0.063), orange, 0.21)
        gl_push()
        gl_translate(0.248 * s, -0.077, 0.02)
        gl_rotate(57 * s, 0, 0, 1)
        rounded_part((0, 0.01, 0), (0.074, 0.244, 0.062), navy, 0.4)
        gl_pop()
    rounded_part((0.034, 0.166, 0.035), (0.293, 0.298, 0.225), orange, 0.49, 28)
    rounded_part((0.083, 0.144, 0.107), (0.254, 0.239, 0.196), navy, 0.09, 26)
    for k in (0, 1):
        x = -0.016 + 0.195 * k
        rounded_part((x, 0.112, 0.257), (0.112, 0.128, 0.073), foam, 0.2)
        rounded_part((x + 0.021, 0.123, 0.319), (0.036, 0.058, 0.021), navy, 0.47)
        rounded_part((x + 0.033, 0.145, 0.342), (0.009, 0.014, 0.008), foam)
        rounded_part((x - 0.016, 0.34, 0.222), (0.099, 0.066, 0.046), MODEL_STEEL, 0.7)
        rounded_part((x - 0.01, 0.344, 0.234), (0.082, 0.057, 0.046), (0.018, 0.314, 0.624), 0.8)
    rounded_part((0.125, 0.066, 0.339), (0.078, 0.036, 0.061), orange)
    rounded_part((0.042, -0.054, 0.043), (0.269, 0.048, 0.21), red, 0.13)
    quad(
        (
            (-0.12, -0.063, 0.06),
            (-0.12, 0.013, 0.06),
            (-0.469, 0.142, 0.05),
            (-0.433, 0.061, 0.05),
        ),
        red,
    )
    quad(
        (
            (-0.21, -0.06, 0.01),
            (-0.17, -0.024, 0.01),
            (-0.464, -0.038, 0.02),
            (-0.417, -0.108, 0.02),
        ),
        red,
    )


FLYBY_MATERIAL = {
    "UFO": 0.0,
    "鳥": 1.0,
    "アザラシ": 2.0,
    "宇宙ゴミ": 4.0,
    "航空機": 4.0,
    "ドローン": 4.0,
    "隕石": 5.0,
    "気球": 6.0,
    SPECIAL_BIRD: 7.0,
}


def obstacle_model(kind: str) -> None:
    """立体モデルをディスプレイリストに一度だけ記録する。"""
    models = {
        "UFO": saucer,
        "鳥": gull,
        "アザラシ": seal,
        "宇宙ゴミ": orbital_wreck,
        "隕石": meteor_rock,
        "航空機": survey_jet,
        "ドローン": drone_body,
        "気球": rescue_balloon,
        SPECIAL_BIRD: penguin_pilot,
    }
    models[kind]()


# endregion


# region 発射台・回収タワー・地形


def slab(
    x: float, y: float, z: float, w: float, h: float, d: float, c: RGB, kind: float = METAL
) -> None:
    """発射場用の箱。色と材質を頂点に持たせ、光は描画時に計算する。"""
    x0, x1 = x - w * 0.5, x + w * 0.5
    y0, y1 = y - h * 0.5, y + h * 0.5
    z0, z1 = z - d * 0.5, z + d * 0.5
    gl_color(*c, kind)
    gl_begin(GL_QUADS)
    for nx, ny, nz, corners in (
        (0, 0, 1, ((x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1))),
        (0, 0, -1, ((x1, y0, z0), (x0, y0, z0), (x0, y1, z0), (x1, y1, z0))),
        (1, 0, 0, ((x1, y0, z1), (x1, y0, z0), (x1, y1, z0), (x1, y1, z1))),
        (-1, 0, 0, ((x0, y0, z0), (x0, y0, z1), (x0, y1, z1), (x0, y1, z0))),
        (0, 1, 0, ((x0, y1, z1), (x1, y1, z1), (x1, y1, z0), (x0, y1, z0))),
        (0, -1, 0, ((x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1))),
    ):
        gl_normal(nx, ny, nz)
        for p in corners:
            gl_vertex(*p)
    gl_end()


def drum(
    x: float,
    y: float,
    z: float,
    r: float,
    h: float,
    c: RGB,
    *,
    top: float | None = None,
    sides: int = 24,
    kind: float = METAL,
    cap: bool = True,
) -> None:
    """軸対称の鋼管やタンク。上下の径を変えると円錐台になる。"""
    end = r if top is None else top
    slope = (r - end) / h
    gl_color(*c, kind)
    gl_begin(GL_QUAD_STRIP)
    for i in range(sides + 1):
        a = i * math.tau / sides
        dx, dz = math.sin(a), math.cos(a)
        gl_normal(dx, slope, dz)
        gl_vertex(x + r * dx, y, z + r * dz)
        gl_vertex(x + end * dx, y + h, z + end * dz)
    gl_end()
    if cap:
        for level, radius, sign in ((y, r, -1), (y + h, end, 1)):
            gl_begin(6)
            gl_normal(0, sign, 0)
            gl_vertex(x, level, z)
            for i in range(sides + 1):
                a = i * math.tau / sides
                gl_vertex(x + radius * math.sin(a), level, z + radius * math.cos(a))
            gl_end()


def tube(
    a: Point,
    b: Point,
    size: float,
    c: RGB,
    depth: float | None = None,
    *,
    round_tube: bool = False,
    kind: float = METAL,
) -> None:
    """任意の2点を鋼材か丸管で結ぶ。size は幅または外径。"""
    dx, dy, dz = (b[i] - a[i] for i in range(3))
    length = math.hypot(dx, dy, dz)
    if length < 0.00001:
        return
    gl_push()
    gl_translate(*a)
    gl_rotate(math.degrees(math.atan2(dx, dz)), 0, 1, 0)
    gl_rotate(math.degrees(math.atan2(math.hypot(dx, dz), dy)), 1, 0, 0)
    if round_tube:
        drum(0, 0, 0, size * 0.5, length, c, sides=12, kind=kind)
    else:
        slab(0, length * 0.5, 0, size, length, depth or size, c, kind)
    gl_pop()


def conduit(
    points: tuple[Point, ...], diameter: float, c: RGB = PIPE, *, flanges: bool = False
) -> None:
    """向きが変わる箇所に継手を入れる断熱配管。"""
    for start, end in pairwise(points):
        axis = pg.Vector3(end) - start
        size = axis.length()
        if size < 0.0001:
            continue
        axis.scale_to_length(diameter * 0.29)
        a = pg.Vector3(start)
        b = pg.Vector3(end)
        tube(xyz(a - axis), xyz(b + axis), diameter, c, round_tube=True)
        if flanges and size > diameter * 5:
            for u in (0.14, 0.86):
                p = a.lerp(b, u)
                tube(
                    xyz(p - axis * 0.43),
                    xyz(p + axis * 0.43),
                    diameter * 1.29,
                    FRAME,
                    round_tube=True,
                )


def flange(
    y: float,
    inside: float,
    outside: float,
    h: float,
    c: RGB,
    *,
    sides: int = 64,
    kind: float = METAL,
) -> None:
    """内周と外周に壁がある中空の環。発射台と発射口の段差に使う。"""
    drum(0, y, 0, outside, h, c, sides=sides, kind=kind, cap=False)
    gl_color(*c, kind)
    gl_begin(GL_QUAD_STRIP)
    for i in range(sides + 1):
        a = math.tau * i / sides
        dx, dz = math.sin(a), math.cos(a)
        gl_normal(-dx, 0, -dz)
        gl_vertex(inside * dx, y, inside * dz)
        gl_vertex(inside * dx, y + h, inside * dz)
    gl_end()
    for ny, level in ((1, y + h), (-1, y)):
        gl_begin(GL_QUAD_STRIP)
        gl_normal(0, ny, 0)
        for i in range(sides + 1):
            a = math.tau * i / sides
            for radius in (outside, inside):
                gl_vertex(radius * math.sin(a), level, radius * math.cos(a))
        gl_end()


def rail(
    a: Point, b: Point, *, height: float = 0.07, colour: RGB = SAFETY, posts: int = 5
) -> None:
    """作業デッキの支柱、腰桟と手すり。"""
    for i in range(posts + 1):
        x, y, z = (a[j] + (b[j] - a[j]) * i / posts for j in range(3))
        slab(x, y + height * 0.5, z, 0.009, height, 0.009, colour, PAINT)
    for rise in (0.52 * height, height):
        tube((a[0], a[1] + rise, a[2]), (b[0], b[1] + rise, b[2]), 0.008, colour, kind=PAINT)


def mount_base() -> None:
    """耐熱鋼板、アンカーと土台はコンクリートの地盤に残す。"""
    gl_push()
    gl_translate(PAD_X, DECK, PAD_Z)
    drum(0, 0.002, 0, 1.27, 0.055, CONCRETE, top=1.20, sides=48, kind=STONE)
    drum(0, 0.058, 0, 0.90, 0.042, BLAST_PLATE, sides=48)
    flange(0.103, 0.205, 0.268, 0.013, SHAFT)
    flange(0.103, 0.50, 0.53, 0.009, FRAME)
    flange(0.103, 0.75, 0.81, 0.01, FRAME)
    for j in range(12):
        gl_push()
        gl_rotate(30 * j, 0, 1, 0)
        slab(0, 0.102, 0.398, 0.009, 0.005, 0.77, BASALT)
        slab(0, 0.111, 0.688, 0.095, 0.017, 0.045, GRAPHITE)
        for r in (0.22, 0.391, 0.469, 0.609):
            for x in (-0.039, 0.039):
                drum(x, 0.102, r, 0.014, 0.015, BASALT, sides=8)
        gl_pop()
    for j in range(6):
        gl_push()
        gl_rotate(60 * j + 30, 0, 1, 0)
        slab(0, 0.126, 0.879, 0.41, 0.14, 0.41, CONCRETE, STONE)
        slab(0, 0.209, 0.879, 0.30, 0.048, 0.31, FRAME)
        for x in (-0.174, 0.174):
            for z in (0.732, 0.876, 1.02):
                drum(x, 0.197, z, 0.014, 0.022, GRAPHITE, sides=6)
                drum(x, 0.219, z, 0.009, 0.005, PIPE, sides=6)
        gl_pop()
    gl_pop()


def mount_support(index: int) -> None:
    """連結配管を含む六本の支持脚のうち一本を描く。"""
    gl_push()
    gl_translate(PAD_X, DECK, PAD_Z)
    top = PAD_TOP - DECK
    gl_rotate(60 * index + 30, 0, 1, 0)
    tube((0, 0.20, 0.90), (0, top - 0.228, 0.53), 0.219, (0.64, 0.613, 0.568), 0.27, kind=STONE)
    for u in (0.16, 0.50, 0.84):
        y = 0.20 + u * (top - 0.428)
        z = 0.90 - 0.37 * u
        tube((0, y - 0.021, z + 0.014), (0, y + 0.021, z - 0.014), 0.232, FRAME, 0.28)
    tube((0, top - 0.394, 0.642), (0, top - 0.208, 0.508), 0.246, SHAFT, 0.294)
    for x in (-0.133, 0.133):
        tube((x, 0.266, 0.861), (x, top - 0.244, 0.537), 0.023, GUNMETAL)
        slab(x, 0.235, 0.93, 0.035, 0.022, 0.07, LIGHT_STEEL)
    # 排気口の脇までの二本の給水管に、脚に固定する支持金具と継手を設ける。
    for x in (-0.074, 0.074):
        conduit(
            (
                (x, 0.046, 1.153),
                (x, 0.125, 1.153),
                (x, 0.21, 1.076),
                (x, top - 0.29, 0.781),
                (x, top - 0.229, 0.704),
                (x, top - 0.167, 0.62),
            ),
            0.048,
            (0.60, 0.622, 0.62),
            flanges=True,
        )
        drum(x, 0.064, 1.153, 0.046, 0.034, FRAME, sides=12)
        drum(x, 0.096, 1.153, 0.048, 0.012, LIGHT_STEEL, sides=12)
    for u in (0.18, 0.57, 0.86):
        y = 0.21 + u * 0.50
        z = 1.076 - u * 0.295
        slab(0, y - 0.018, z - 0.072, 0.256, 0.029, 0.145, GUNMETAL)
        for x in (-0.074, 0.074):
            tube(
                (x, y - 0.014, z + 0.008),
                (x, y + 0.014, z - 0.008),
                0.061,
                FRAME,
                round_tube=True,
            )
    for sign in (-1, 1):
        x = sign * 0.149
        conduit(
            ((x, 0.243, 0.97), (x, 0.356, 0.897), (x, 0.685, 0.713), (x, 0.78, 0.572)),
            0.021,
            GUNMETAL,
        )
        for j in range(6):
            tube(
                (x * 0.89, 0.29 + j * 0.076, 0.855 - j * 0.049),
                (x, 0.29 + j * 0.076, 0.855 - j * 0.049),
                0.017,
                LIGHT_STEEL,
                round_tube=True,
            )
    gl_pop()


def mount_table() -> None:
    """機体固定リング、点検床、接続部は脚と独立した一つの剛体。"""
    gl_push()
    gl_translate(PAD_X, DECK, PAD_Z)
    top = PAD_TOP - DECK
    flange(top - 0.246, 0.295, 0.614, 0.055, BASALT)
    flange(top - 0.208, 0.286, 0.64, 0.185, (0.399, 0.394, 0.373))
    flange(top - 0.036, 0.247, 0.66, 0.035, GUNMETAL)
    flange(top - 0.008, 0.24, 0.327, 0.008, BLAST_PLATE)
    flange(top - 0.226, 0.626, 0.663, 0.021, LIGHT_STEEL)
    flange(top - 0.157, 0.635, 0.66, 0.017, BASALT)
    flange(top - 0.076, 0.639, 0.653, 0.013, SHAFT)
    flange(top - 0.218, 0.61, 0.635, 0.009, PIPE)
    for i in range(40):
        gl_push()
        gl_rotate(9 * i, 0, 1, 0)
        slab(0, top - 0.125, 0.645, 0.014, 0.18, 0.023, GUNMETAL)
        slab(0, top - 0.006, 0.469, 0.011, 0.012, 0.29, BASALT)
        for y in (top - 0.051, top - 0.189):
            slab(0, y, 0.659, 0.009, 0.009, 0.005, LIGHT_STEEL)
        tube(
            (0.038, top - 0.012, 0.591),
            (0.038, top + 0.012, 0.591),
            0.017,
            BASALT,
            round_tube=True,
        )
        if i % 2 == 0:
            slab(0.041, top - 0.096, 0.650, 0.061, 0.069, 0.014, BASALT)
            slab(0.041, top - 0.095, 0.660, 0.030, 0.034, 0.011, FRAME)
            slab(0, top + 0.008, 0.351, 0.059, 0.02, 0.151, SHAFT)
            slab(0, top + 0.023, 0.292, 0.051, 0.038, 0.056, BASALT)
            slab(0, top + 0.052, 0.279, 0.042, 0.028, 0.058, LIGHT_STEEL)
            slab(0, top + 0.015, 0.434, 0.042, 0.028, 0.047, RUST, PAINT)
            tube(
                (0, top + 0.032, 0.32),
                (0, top + 0.031, 0.422),
                0.022,
                LIGHT_STEEL,
                round_tube=True,
            )
            for dx in (-0.023, 0.023):
                slab(dx, top + 0.026, 0.356, 0.01, 0.024, 0.139, GUNMETAL)
            tube((0, top - 0.128, 0.672), (0, top - 0.077, 0.67), 0.034, FRAME, round_tube=True)
        else:
            slab(0.043, top - 0.112, 0.646, 0.049, 0.092, 0.019, SHAFT)
            for j in range(3):
                slab(0.043, top - 0.092 - j * 0.019, 0.656, 0.043, 0.008, 0.008, GUNMETAL)
        gl_pop()
    # 整備用の張り出しは脚の間に設け、排気の通り道を確保する。
    for a in (56, 122, 180, 240, 310):
        gl_push()
        gl_rotate(a, 0, 1, 0)
        slab(0, top - 0.258, 0.714, 0.35, 0.028, 0.168, FRAME)
        rail((-0.17, top - 0.24, 0.787), (0.17, top - 0.24, 0.787), posts=3)
        for x in (-0.13, 0.13):
            tube((x, top - 0.198, 0.586), (x, top - 0.268, 0.752), 0.022, FRAME)
        for j in range(10):
            slab(-0.154 + j * 0.034, top - 0.242, 0.716, 0.010, 0.007, 0.136, SHAFT)
        slab(0.168, top - 0.205, 0.725, 0.012, 0.069, 0.127, GUNMETAL)
        slab(-0.116, top - 0.226, 0.795, 0.077, 0.031, 0.009, SAFETY, PAINT)
        gl_pop()
    for x in (-0.09, 0.09):
        conduit(
            ((x, 0.205, -1.76), (x, 0.205, -1.17), (x, 0.47, -0.918), (x, top - 0.176, -0.61)),
            0.112,
            PIPE,
            flanges=True,
        )
    # 下段の接続箱を後退位置まで支えるレール。
    for x in (-0.081, 0.081):
        slab(x, top + 0.006, -0.596, 0.048, 0.024, 0.402, SHAFT)
        slab(x, top + 0.024, -0.794, 0.056, 0.061, 0.035, GUNMETAL)
        tube((x, top - 0.131, -0.603), (x, top - 0.013, -0.775), 0.046, FRAME)
    gl_pop()


def tower_base() -> None:
    """荷重を受ける基礎。上のトラスと分けて描く。"""
    gl_push()
    gl_translate(BASE_X, 0, 0)
    a = TOWER_HALF
    bottom = TOWER_START
    slab(0, DECK + 0.106, 0, 1.86, 0.212, 1.86, CONCRETE, STONE)
    slab(0, DECK + 0.268, 0, 1.55, 0.114, 1.55, (0.48, 0.45, 0.414), STONE)
    slab(0, DECK + 0.374, 0, 1.35, 0.11, 1.35, GUNMETAL)
    for x in (-a, a):
        for z in (-a, a):
            slab(x, bottom + 0.015, z, 0.269, 0.204, 0.269, SHAFT)
            slab(x, bottom + 0.129, z, 0.209, 0.035, 0.209, BASALT)
    gl_pop()


def tower_bay(first: int, stop: int) -> None:
    """一続きの鉄骨区間を組み立てる。柱と長い配管も継ぎ目で分割する。"""
    gl_push()
    gl_translate(BASE_X, 0, 0)
    a = TOWER_HALF
    bottom = TOWER_START + first * TOWER_STEP
    roof = TOWER_START + stop * TOWER_STEP
    for x in (-a, a):
        for z in (-a, a):
            slab(x, (roof + bottom) / 2, z, 0.10, roof - bottom, 0.10, FRAME)
            for j in (-1, 1):
                slab(
                    x + j * 0.044, (roof + bottom) / 2, z, 0.017, roof - bottom, 0.13, LIGHT_STEEL
                )
            for i in range(max(first, 1), stop):
                y = TOWER_START + i * TOWER_STEP
                slab(x, y, z, 0.123, 0.132, 0.123, GUNMETAL)
                slab(x, y + 0.034, z, 0.132, 0.017, 0.132, SHAFT)
    # 四面に斜材を入れ、背面の保守エレベーターは床を貫通させる。
    for face in range(4):
        gl_push()
        gl_rotate(face * 90, 0, 1, 0)
        for level in range(first, stop):
            y = TOWER_START + level * TOWER_STEP
            hi = y + TOWER_STEP
            slab(0, hi, a, 2 * a, 0.048, 0.055, FRAME)
            slab(0, hi + 0.022, a, 2 * a, 0.012, 0.076, LIGHT_STEEL)
            for sign in (-1, 1):
                start = (sign * (a - 0.036), y + 0.042, a + sign * 0.024)
                end = (-sign * (a - 0.036), hi - 0.038, a + sign * 0.024)
                tube(start, end, 0.043, FRAME, 0.05)
                for origin in (start, end):
                    slab(*origin, 0.099, 0.106, 0.065, SHAFT)
            slab(0, (hi + y) / 2, a, 0.101, 0.09, 0.096, GUNMETAL)
            if level in (0, 3, 6, 8):
                slab(0, hi - 0.027, a + 0.073, 1.205, 0.024, 0.159, FRAME)
                rail(
                    (-0.60, hi - 0.015, a + 0.147),
                    (0.60, hi - 0.015, a + 0.147),
                    height=0.074,
                    colour=LIGHT_STEEL,
                    posts=7,
                )
        gl_pop()
    for x in (-0.055, 0.145):
        slab(x, (bottom + roof) / 2, -0.258, 0.035, roof - bottom, 0.039, LIGHT_STEEL)
    slab(0.045, (bottom + roof) / 2, -0.258, 0.169, roof - bottom, 0.216, GUNMETAL)
    for i in range(first, stop):
        y = TOWER_START + i * TOWER_STEP
        slab(0.045, y + 0.346, -0.139, 0.168, 0.684, 0.022, SHAFT)
        slab(0, y + 0.026, 0, 1.045, 0.028, 0.93, GUNMETAL)
        for z in (0.05, 0.205):
            tube((-0.33, y + 0.045, z), (0.33, y + 0.84, z), 0.017, LIGHT_STEEL)
        for j in range(11):
            f = j / 11
            slab(-0.33 + 0.66 * f, y + 0.049 + f * 0.79, 0.125, 0.073, 0.018, 0.18, SHAFT)
        for x in (-0.34, 0.34):
            slab(x, y + 0.198, 0.19, 0.023, 0.31, 0.022, LIGHT_STEEL)
    for z in (-a + 0.078, a - 0.078):
        slab(a + 0.088, (roof + bottom) / 2, z, 0.093, roof - bottom, 0.115, BASALT)
        slab(a + 0.145, (roof + bottom) / 2, z, 0.048, roof - bottom, 0.063, PIPE)
        tube(
            (a + 0.037, bottom + (0.06 if first == 0 else 0.0), z + 0.013),
            (a + 0.037, roof + (0.13 if stop == 9 else 0.0), z + 0.013),
            0.016,
            LIGHT_STEEL,
        )
        for k in range(15):
            h = TOWER_START + 0.211 + 0.492 * k
            if not bottom <= h < roof:
                continue
            slab(a + 0.064, h, z, 0.16, 0.047, 0.146, FRAME)
    for j, r in enumerate((0.037, 0.043, 0.031, 0.035, 0.023, 0.027)):
        x = -0.437 + j * 0.102
        drum(x, bottom, -a - 0.049, r, roof - bottom, PIPE if j % 3 else SHAFT, sides=12)
        for i in range(first, stop):
            drum(
                x,
                TOWER_START + 0.176 + i * TOWER_STEP,
                -a - 0.049,
                r + 0.007,
                0.034,
                GUNMETAL,
                sides=10,
            )
    for j in range(4):
        x = -0.49 + 0.058 * j
        drum(x, bottom, a + 0.088, 0.021, roof - bottom, PIPE if j == 0 else SHAFT, sides=10)
    for i in range(2 * first, 2 * stop):
        slab(
            -0.401,
            TOWER_START + 0.156 + i * TOWER_STEP * 0.5,
            a + 0.086,
            0.304,
            0.024,
            0.098,
            GUNMETAL,
        )
    # 保守床のケーブルは固定点の間だけ自重でたわむ。昇降台のレールは空ける。
    for j in (1, 3, 5, 7):
        if not first <= j < stop:
            continue
        y = TOWER_START + j * TOWER_STEP
        for run in range(3):
            z = a + 0.116 + run * 0.019
            last = (-a + 0.041, y + 0.033, z)
            for k in range(1, 13):
                u = k / 12
                slack = (0.137 + 0.068 * run + 0.051 * math.sin(j * 1.31)) * 4 * u * (1 - u)
                current = (
                    (2 * u - 1) * (a - 0.041),
                    y + 0.033 - slack + 0.07 * u,
                    z + 0.084 * slack,
                )
                tube(last, current, 0.012 + run * 0.003, BASALT if run != 1 else SHAFT)
                last = current
        for sign in (-1, 1):
            slab(sign * (a - 0.046), y + 0.041, a + 0.12, 0.094, 0.183, 0.092, GUNMETAL)
            slab(sign * (a - 0.046), y + 0.069, a + 0.176, 0.081, 0.051, 0.012, SAFETY, PAINT)
    for j in range(first, stop):
        y = TOWER_START + j * TOWER_STEP
        slab(0.165, y + 0.065, a + 0.027, 0.237, 0.118, 0.022, BASALT)
        for k in range(3):
            slab(0.11 + k * 0.048, y + 0.062, a + 0.042, 0.022, 0.077, 0.009, SAFETY, PAINT)
        if j in (2, 5, 8):
            slab(-0.272, y + 0.059, a + 0.091, 0.151, 0.079, 0.098, FRAME)
            slab(-0.272, y + 0.057, a + 0.146, 0.103, 0.033, 0.011, (1.0, 0.863, 0.586), LAMP)
    if stop == 9:
        # 塔頂の巻上機と手すり。屋根の上には細い避雷針を通す。
        slab(0, roof + 0.066, 0, 1.239, 0.132, 1.235, FRAME)
        slab(0, roof + 0.142, 0, 1.30, 0.022, 1.29, BASALT)
        for j in range(4):
            gl_push()
            gl_rotate(j * 90, 0, 1, 0)
            rail(
                (-0.628, roof + 0.155, 0.63),
                (0.628, roof + 0.155, 0.63),
                colour=LIGHT_STEEL,
                posts=9,
            )
            gl_pop()
        slab(-0.12, roof + 0.26, -0.115, 0.51, 0.22, 0.586, SHAFT)
        slab(-0.12, roof + 0.382, -0.115, 0.548, 0.038, 0.62, GUNMETAL)
        for z in (-0.395, 0.395):
            drum(0.266, roof + 0.155, z, 0.121, 0.061, FRAME, sides=16)
            tube(
                (0.376, roof + 0.255, z - 0.08),
                (0.376, roof + 0.255, z + 0.08),
                0.19,
                GUNMETAL,
                round_tube=True,
            )
            for dz in (-0.073, 0.073):
                tube(
                    (0.376, roof + 0.255, z + dz),
                    (0.376, roof + 0.255, z + dz + 0.018),
                    0.211,
                    SAFETY,
                    round_tube=True,
                    kind=PAINT,
                )
        for x, z, height in ((-0.43, -0.43, 0.84), (0.465, 0.455, 0.403)):
            drum(x, roof + 0.173, z, 0.020, height, PIPE, top=0.008, sides=8)
            drum(x, roof + 0.166 + height, z, 0.024, 0.046, SIGNAL, kind=LAMP, sides=8)
    if bottom <= SUPPLY_Y < roof:
        # 給油アーム用のヒンジと、その荷重を受ける斜材。
        slab(-0.584, SUPPLY_Y - 0.103, 0, 0.31, 0.464, 0.531, GUNMETAL)
        for z in (-0.21, 0.21):
            tube((-0.54, SUPPLY_Y - 0.89, z), (-0.779, SUPPLY_Y - 0.164, z), 0.073, FRAME)
        drum(-0.718, SUPPLY_Y - 0.318, 0, 0.13, 0.584, SHAFT, sides=20)
    gl_pop()


def carriage() -> None:
    """鉄塔を挟む昇降台。両側に滑車とアームの回転軸を取り付ける。"""
    for side in (-1, 1):
        z = side * 0.567
        slab(0.152, -0.47, z, 1.48, 0.112, 0.163, FRAME)
        slab(0.294, -0.097, z, 1.24, 0.102, 0.177, GUNMETAL)
        tube((-0.45, -0.446, z), (0.58, -0.99, z), 0.087, FRAME)
        tube((0.65, -0.14, z), (0.65, -1.04, z), 0.09, SHAFT)
        tube((0.65, -1.04, z), (0.846, -0.314, z + side * 0.083), 0.078, FRAME)
        tube((0.808, -0.46, z + side * 0.088), (0.619, -0.53, z), 0.095, SHAFT)
        for y in (-0.889, -0.49, -0.176):
            slab(0.61, y, z, 0.186, 0.167, 0.217, GUNMETAL)
            tube((0.616, y, z), (0.616, y, z + side * 0.127), 0.118, SHAFT, round_tube=True)
            tube(
                (0.616, y, z + side * 0.124),
                (0.616, y, z + side * 0.144),
                0.069,
                BASALT,
                round_tube=True,
            )
            tube(
                (0.616, y, z + side * 0.142),
                (0.616, y, z + side * 0.153),
                0.037,
                LIGHT_STEEL,
                round_tube=True,
            )
        drum(PIVOT, -0.43, side * 0.655, 0.124, 0.406, GUNMETAL, sides=16)
        for y in (-0.399, -0.114):
            drum(PIVOT, y, side * 0.655, 0.13, 0.036, LIGHT_STEEL, sides=16)
        slab(0.422, -0.38, z + side * 0.085, 0.21, 0.169, 0.109, FRAME)
        slab(0.424, -0.369, z + side * 0.142, 0.167, 0.108, 0.013, GUNMETAL)
        slab(0.431, -0.359, z + side * 0.152, 0.093, 0.031, 0.014, SAFETY, PAINT)
    slab(0.711, -0.464, 0, 0.229, 0.113, 1.136, GUNMETAL)
    slab(0.783, -0.206, 0, 0.07, 0.08, 1.29, SHAFT)
    for z in (-0.39, 0.39):
        slab(0.89, -0.352, z, 0.167, 0.26, 0.25, FRAME)
        slab(0.986, -0.344, z, 0.036, 0.147, 0.196, BASALT)


def catch_arm() -> None:
    """上端を高さゼロに合わせた先細りの回収アーム。根元側を深いトラスにする。"""
    span = ARM_LENGTH
    for side in (-1, 1):
        z = side * 0.119
        tube((0, -0.375, z), (0.638, -0.301, z), 0.047, FRAME)
        tube((0, -0.357, z), (0.507, -0.116, z), 0.049, SHAFT)
        for i in range(3):
            slab(0.076 + 0.078 * i, -0.229, z, 0.041, 0.242, 0.039, GUNMETAL)
    slab(span / 2, -0.038, 0, span, 0.055, 0.282, FRAME)
    slab(span / 2, -0.011, 0, span, 0.014, 0.264, (0.397, 0.391, 0.37))
    slab(span / 2, -0.003, 0, span, 0.006, 0.135, (0.316, 0.305, 0.298))
    for sign in (-1, 1):
        slab(span / 2, -0.003, sign * 0.109, span, 0.006, 0.041, SHAFT)
        slab(span / 2, -0.003, sign * 0.078, span, 0.006, 0.012, GRAPHITE)
        for i in range(17):
            x = 0.148 + i * 0.224
            slab(x, -0.002, sign * 0.11, 0.024, 0.006, 0.026, BASALT)
            slab(x, 0.002, sign * 0.11, 0.016, 0.003, 0.016, LIGHT_STEEL)
    slab(span / 2, -0.026, 0, span, 0.018, 0.305, BASALT)
    for side in (-1, 1):
        z = side * 0.127
        slab(span * 0.52, -0.082, z, span * 0.96, 0.06, 0.053, GUNMETAL)
        for i in range(11):
            lo, hi = span * i / 11, span * (i + 1) / 11
            h0 = 0.39 - 0.185 * i / 11
            h1 = 0.39 - 0.185 * (i + 1) / 11
            tube((lo, -h0, z), (hi, -h1, z), 0.046, FRAME)
            tube((lo, -0.10, z), (lo, -h0, z), 0.029, SHAFT)
            tube((lo, -h0, z), (hi, -0.089, z), 0.031, SHAFT)
            if i % 2 == 0:
                slab(lo, -0.08, z + side * 0.028, 0.064, 0.077, 0.021, FRAME)
            if side == 1:
                slab(lo, -h0, 0, 0.04, 0.032, 0.28, GUNMETAL)
        for j in range(3):
            tube(
                (0.66, -0.102 - j * 0.021, z),
                (3.73, -0.102 - j * 0.021, z),
                0.014,
                PIPE if j == 1 else GUNMETAL,
                round_tube=True,
            )
        for j in range(9):
            slab(
                0.58 + j * 0.386,
                -0.043,
                side * 0.149,
                0.125,
                0.026,
                0.012,
                SAFETY if j % 2 else FRAME,
                PAINT,
            )
    slab(span - 0.068, -0.135, 0, 0.145, 0.159, 0.302, GUNMETAL)
    slab(span + 0.014, -0.085, 0, 0.033, 0.142, 0.287, SAFETY, PAINT)
    for z in (-0.105, 0, 0.105):
        slab(span + 0.036, -0.061, z, 0.014, 0.072, 0.041, BASALT)
        slab(span + 0.045, -0.061, z, 0.009, 0.047, 0.024, SHAFT)
    for i in range(8):
        slab(0.35 + i * 0.488, -0.002, 0, 0.017, 0.005, 0.255, GRAPHITE)
    slab(span - 0.08, 0.001, 0, 0.099, 0.003, 0.191, SAFETY, PAINT)
    for i in range(3):
        slab(span - 0.08, 0.003, (i - 1) * 0.061, 0.103, 0.002, 0.029, BASALT, PAINT)


def supply_arm() -> None:
    """横向きの給油アーム。回転軸から上段後部の接続口に延びる。"""
    length = math.hypot(PAD_X - BASE_X + 0.718, PAD_Z) - RADIUS_M * HULL_SCALE
    for side in (-1, 1):
        z = side * 0.118
        for y in (-0.136, 0.103):
            tube((0, y, z), (length - 0.07, y, z), 0.041, FRAME)
        for j in range(5):
            x = (length - 0.08) * j / 5
            dx = (length - 0.08) / 5
            tube((x, -0.136, z), (x, 0.103, z), 0.026, SHAFT)
            tube((x, -0.136, z), (x + dx, 0.103, z), 0.026, LIGHT_STEEL)
        rail((0.083, 0.123, z), (length - 0.14, 0.123, z), height=0.062, posts=6)
        tube((0.113, -0.13, z), (length * 0.54, -0.42, z), 0.042, GUNMETAL)
        tube((length * 0.54, -0.42, z), (length - 0.05, -0.136, z), 0.06, FRAME)
        conduit(
            (
                (0, -0.026, z * 0.62),
                (length * 0.66, -0.026, z * 0.62),
                (length - 0.088, 0.022, z * 0.62),
            ),
            0.063,
            PIPE,
            flanges=True,
        )
        tube((0.02, 0.48, side * 0.18), (length - 0.164, 0.09, z), 0.018, SHAFT)
    drum(0, -0.12, 0, 0.053, 0.634, GUNMETAL, sides=12)
    tube((0.02, 0.48, -0.199), (0.02, 0.48, 0.199), 0.048, SHAFT)
    for side in (-1, 1):
        tube((0.02, 0.48, side * 0.18), (0.02, 0.082, side * 0.092), 0.033, FRAME)
        slab(0.02, 0.484, side * 0.18, 0.067, 0.069, 0.063, LIGHT_STEEL)
    slab(length - 0.115, -0.025, 0, 0.19, 0.33, 0.326, GUNMETAL)
    slab(length - 0.022, 0.023, 0, 0.044, 0.191, 0.192, LIGHT_STEEL)
    for side in (-1, 1):
        slab(length - 0.126, 0.027, side * 0.169, 0.131, 0.046, 0.021, SAFETY, PAINT)


def rear_coupler() -> None:
    """発射台側の下段接続部。直線レール上を半径方向へ引き抜く。"""
    slab(0, 0.15, 0, 0.236, 0.308, 0.18, GUNMETAL)
    for x in (-0.063, 0.063):
        slab(x, 0.245, 0.116, 0.071, 0.127, 0.103, LIGHT_STEEL)
        tube((x, 0.084, -0.082), (x, 0.236, 0.091), 0.064, PIPE, round_tube=True)
    slab(0, 0.218, 0.178, 0.174, 0.15, 0.03, FRAME)


def shadow_stack() -> None:
    """影に必要な機体の輪郭を、ノズルや配管を除いて軽量に描く。"""
    drum(0, SKIRT_Y, 0, RADIUS_M, JOINT_Y - SKIRT_Y, FRAME, sides=24)
    gl_translate(0, JOINT_Y, 0)
    gl_rotate(SHIP_ROTATION, 0, 1, 0)
    ship_skin()


# region 沿岸の地形と貯蔵設備


def lowland(belt: bytes) -> None:
    """発射場の周囲約1.6 kmを格子化。近景の頂点を増やし、遠くの海域は粗く取る。"""
    stride = 1024 * 4

    def level(i: int, j: int) -> float:
        """海抜 -8 ～ 94 m の値をモデル座標へ変換する。"""
        return SEA_LEVEL + UNIT * (belt[stride * j + i * 4] * (102.0 / 255) - 8.0)

    # 海岸の輪郭と道路は細かく、周辺の丘は段階を付けてサンプリングする。
    def divisions() -> list[int]:
        """中央 380 m ほどを 1.6 m、外側を 3.2 ～ 6.4 m ピッチにする。"""
        return [
            *range(2, 214, 4),
            *range(214, 398, 2),
            *range(398, 626),
            *range(626, 810, 2),
            *range(810, 1022, 4),
        ]

    ix = divisions()
    width = len(ix)
    vertices = array("f")
    for j in ix:
        z = (j - 511.5) * 0.2
        for i in ix:
            h = level(i, j)
            dx = level(i - 2, j) - level(i + 2, j)
            dz = level(i, j - 2) - level(i, j + 2)
            vertices.extend((dx / 0.8, 1.0, dz / 0.8, (i - 511.5) * 0.2, h, z))
    # 一列ずつ折り返すストリップ。表示リストへ転送し、毎フレームの Python 呼び出しを避ける。
    indices = array("I")
    for j in range(width - 1):
        start = j * width
        if j:
            indices.extend((indices[-1], start))
        for i in range(width):
            indices.extend((start + i, start + width + i))
    interleave = bind("InterleavedArrays", None, U, GLint, P)
    draw = bind("DrawElements", None, U, GLint, U, P)
    client_push = bind("PushClientAttrib", None, U)
    client_pop = bind("PopClientAttrib", None)
    client_push(0x00000002)
    gl_color(0.54, 0.51, 0.36, SHORE)
    interleave(0x2A25, 0, vertices.buffer_info()[0])
    draw(5, len(indices), 0x1405, indices.buffer_info()[0])
    # 常緑樹の丸い樹冠と砂浜の岩を、地表と独立した小さな立体で描く。
    rng = random.Random(5071)
    tips = array("f")
    faces = array("I")
    rim = ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
    for j in range(24, 1000, 4):
        for i in range(24, 1000, 4):
            u, v = i + rng.randrange(4), j + rng.randrange(4)
            k = stride * v + u * 4
            leaf = belt[k + 1] / 255.0
            h = level(u, v)
            rock = leaf < 0.29 and -0.07 < h - SEA_LEVEL < 0.31
            if rock:
                if rng.random() > 0.22:
                    continue
            elif leaf < 0.44 or rng.random() > (leaf - 0.36) * 1.43:
                continue
            x, z = (u - 511.5) * 0.2, (v - 511.5) * 0.2
            if abs(x) > 93.0 or abs(z) > 93.0:
                continue
            sun = 0.824 + 0.176 * belt[k + 3] / 255.0
            tone = rng.random()
            if rock:
                size = rng.uniform(0.118, 0.548)
                color = (0.241 + 0.118 * tone, 0.231 + 0.113 * tone, 0.201 + 0.109 * tone, 0.284)
                height = size * rng.uniform(0.32, 0.77)
                base = h - 0.056 * size
            else:
                size = rng.uniform(0.223, 0.567) * leaf
                color = (0.083 + 0.149 * tone, 0.177 + 0.149 * tone, 0.082 + 0.061 * tone, 0.306)
                height = size * rng.uniform(0.72, 1.13)
                base = h + 0.072 * height
            radius = size * rng.uniform(0.91, 1.37)
            start = len(tips) // 10
            for dx, dz in rim:
                tips.extend(
                    (
                        color[0] * sun,
                        color[1] * sun,
                        color[2] * sun,
                        color[3],
                        dx * radius,
                        dz * height,
                        0.0,
                        x,
                        base,
                        z,
                    )
                )
            faces.extend((start, start + 1, start + 2, start, start + 2, start + 3))
    if tips:
        interleave(0x2A26, 0, tips.buffer_info()[0])
        draw(4, len(faces), 0x1405, faces.buffer_info()[0])
    client_pop()


def dewar(x: float, z: float, r: float, h: float, index: int) -> None:
    """断熱タンクの両端を丸くし、周囲に補強帯、点検はしご、上部配管を付ける。"""
    gl_push()
    gl_translate(x, DECK, z)
    colour = VAPOR_WHITE if index % 3 else (0.81, 0.815, 0.801)
    drum(0, 0, 0, r + 0.135, 0.09, CONCRETE, sides=32, kind=STONE)
    drum(0, 0.09, 0, r * 0.91, 0.16, SHAFT, kind=PAINT)
    drum(0, 0.21, 0, r, h, colour, sides=36, kind=PAINT)
    lid = h + 0.21
    for y0, y1, r0, r1 in (
        (0, 0.13, 1, 0.962),
        (0.13, 0.24, 0.962, 0.831),
        (0.24, 0.34, 0.831, 0.57),
        (0.34, 0.393, 0.57, 0.14),
    ):
        drum(
            0,
            lid + y0 * r,
            0,
            r * r0,
            (y1 - y0) * r,
            colour,
            top=r * r1,
            cap=False,
            sides=36,
            kind=PAINT,
        )
    for f in (0.0, 0.25, 0.50, 0.75, 1.0):
        drum(0, 0.204 + h * f, 0, r + 0.009, 0.016, (0.646, 0.655, 0.629), sides=36, cap=False)
    top = lid + 0.389 * r
    drum(0, top, 0, 0.098, 0.052, SHAFT, sides=12)
    conduit(((0, top + 0.026, 0), (0, top + 0.156, 0), (0.39, top + 0.156, 0)), 0.047, PIPE)
    gl_rotate(-7 - index * 14, 0, 1, 0)
    for side in (-1, 1):
        tube(
            (side * 0.089, 0.127, r + 0.035),
            (side * 0.089, lid + 0.183, r + 0.035),
            0.015,
            GUNMETAL,
        )
    for i in range(int(h / 0.097) + 2):
        slab(0, 0.153 + i * 0.097, r + 0.04, 0.186, 0.012, 0.015, FRAME)
    slab(0, lid + 0.054, r - 0.058, 0.61, 0.031, 0.328, SHAFT)
    rail((-0.29, lid + 0.069, r + 0.088), (0.29, lid + 0.069, r + 0.088), posts=4)
    for u in (-0.45, 0.38):
        z0 = math.sqrt(r * r - (r * u) ** 2)
        conduit(
            (
                (r * u, lid + 0.142, z0 - 0.194),
                (r * u, lid + 0.142, z0 + 0.049),
                (r * u, 0.323, z0 + 0.049),
                (r * u, 0.172, z0 + 0.256),
                (r * u, 0.172, r + 0.404),
            ),
            0.056,
            PIPE,
            flanges=True,
        )
    gl_pop()


def service_building(x: float, z: float, w: float, d: float, h: float) -> None:
    """整備庫の折板外壁、扉、軒、屋上の空調機器。"""
    gl_push()
    gl_translate(x, DECK, z)
    slab(0, 0.07, 0, w + 0.187, 0.14, d + 0.174, CONCRETE, STONE)
    slab(0, h * 0.5, 0, w, h, d, (0.63, 0.63, 0.586), PAINT)
    slab(0, h, 0, w + 0.083, 0.067, d + 0.061, LIGHT_STEEL)
    for j in range(5):
        slab(-w * 0.405 + w * 0.204 * j, h + 0.047, 0, 0.018, 0.032, d, SHAFT)
    for sign in (-1, 1):
        for j in range(19):
            slab(w * (j / 19 - 0.472), h * 0.49, sign * d * 0.502, 0.018, h * 0.893, 0.022, SHAFT)
        slab(w * 0.184, 0.433 * h, sign * (d * 0.5 + 0.025), w * 0.34, h * 0.78, 0.054, GUNMETAL)
        for j in range(7):
            slab(
                w * 0.184,
                h * (0.15 + 0.098 * j),
                sign * (d * 0.5 + 0.063),
                w * 0.313,
                h * 0.081,
                0.027,
                SHAFT,
            )
        slab(w * 0.184, h * 0.832, sign * (d * 0.5 + 0.078), w * 0.381, 0.041, 0.149, FRAME)
        for j in range(3):
            slab(
                w * (-0.405 + 0.127 * j),
                h * 0.64,
                sign * (d * 0.5 + 0.028),
                w * 0.104,
                h * 0.164,
                0.051,
                GRAPHITE,
            )
        slab(-w * 0.31, h + 0.093, sign * d * 0.255, 0.48, 0.145, 0.295, FRAME)
        slab(-w * 0.31, h + 0.176, sign * d * 0.255, 0.5, 0.03, 0.31, PIPE)
    gl_pop()


def pipe_rack(x0: float, x1: float, z: float) -> None:
    """貯蔵設備から台座まで、四本の管をラック上に並べる。"""
    count = max(2, math.ceil(abs(x1 - x0) / 1.06))
    for i in range(count + 1):
        x = x0 + (x1 - x0) * i / count
        for sign in (-1, 1):
            slab(x, DECK + 0.126, z + sign * 0.199, 0.046, 0.256, 0.046, GUNMETAL)
        slab(x, DECK + 0.264, z, 0.062, 0.035, 0.493, FRAME)
    for i in range(4):
        zp = z + (i - 1.5) * 0.105
        conduit(
            ((x0, DECK + 0.337, zp), (x1, DECK + 0.337, zp)),
            0.082,
            PIPE if i != 1 else SHAFT,
            flanges=True,
        )
        for j in range(1, count):
            x = x0 + (x1 - x0) * j / count
            slab(x, DECK + 0.331, zp, 0.028, 0.099, 0.088, FRAME)


def light_mast(x: float, z: float, h: float) -> None:
    """照明柱のテーパーと架台、傾斜した四灯を作る。"""
    gl_push()
    gl_translate(x, DECK, z)
    drum(0, 0, 0, 0.113, 0.193, CONCRETE, sides=8, kind=STONE)
    drum(0, 0.19, 0, 0.047, h - 0.19, SHAFT, top=0.021, sides=10)
    slab(0, h, 0, 0.556, 0.044, 0.044, FRAME)
    for u in (-0.201, -0.067, 0.067, 0.201):
        gl_push()
        gl_translate(u, h + 0.041, 0)
        gl_rotate(26, 1, 0, 0)
        slab(0, 0, 0, 0.114, 0.094, 0.045, BASALT)
        slab(0, 0, 0.026, 0.097, 0.075, 0.009, (1.0, 0.875, 0.636), LAMP)
        gl_pop()
    gl_pop()


def reservoir_bank() -> None:
    """貯蔵タンク、低温配管の分岐、ポンプ室を敷地の端に配置する。"""
    for j in range(5):
        x = -16.35 + j * 1.61
        dewar(x, -5.08, 0.647, 2.48 if j in (1, 2, 3) else 1.98, j)
    for j in range(3):
        dewar(-15.6 + j * 1.92, -7.09, 0.714, 2.26, j + 3)
    pipe_rack(-17.06, PAD_X, -3.49)
    pipe_rack(-16.84, -8.28, -6.137)
    for j in range(5):
        x = -16.35 + j * 1.61
        conduit(
            ((x, DECK + 0.239, -4.55), (x, DECK + 0.239, -3.948), (x, DECK + 0.338, -3.53)),
            0.088,
            PIPE,
        )
        slab(x, DECK + 0.18, -3.96, 0.224, 0.325, 0.223, SHAFT)
        drum(x, DECK + 0.321, -3.96, 0.077, 0.099, SAFETY, kind=PAINT, sides=12)
    for sign in (-1, 1):
        x = PAD_X + sign * 0.09
        conduit(
            (
                (x - 0.399, DECK + 0.347, -3.49 + sign * 0.07),
                (x, DECK + 0.347, -3.49 + sign * 0.07),
                (x, DECK + 0.205, PAD_Z - 1.76),
            ),
            0.112,
            PIPE,
            flanges=True,
        )
    service_building(-18.56, -5.563, 1.95, 2.16, 0.935)
    service_building(-10.38, -7.336, 3.34, 1.19, 0.893)
    service_building(8.44, -5.53, 3.23, 1.79, 1.21)
    service_building(11.68, -6.42, 2.67, 1.57, 0.82)
    for j in range(4):
        x = 4.91 + j * 0.51
        for z in (-6.86, -5.48):
            slab(x, DECK + 0.098, z, 0.375, 0.196, 0.242, FRAME)
        tube(
            (x, DECK + 0.36, -7.16),
            (x, DECK + 0.36, -5.12),
            0.408,
            VAPOR_WHITE,
            round_tube=True,
            kind=PAINT,
        )
        for z in (-6.86, -5.48):
            tube(
                (x, DECK + 0.36, z - 0.016),
                (x, DECK + 0.36, z + 0.016),
                0.424,
                SHAFT,
                round_tube=True,
            )


def maintenance_truck(x: float, z: float, yaw: float, *, flatbed: bool = False) -> None:
    """周囲の縮尺が読み取れるよう、守衛所と作業区画に整備車を置く。"""
    gl_push()
    gl_translate(x, DECK, z)
    gl_rotate(yaw, 0, 1, 0)
    glass = (0.085, 0.138, 0.173)
    paint = VAPOR_WHITE if not flatbed else (0.87, 0.526, 0.159)
    length = 0.483 if flatbed else 0.316
    rear = -length + 0.183
    slab(0.165 - length * 0.5, 0.044, 0, length, 0.027, 0.119, BASALT)
    slab(0.092, 0.068, 0, 0.151, 0.055, 0.123, paint, PAINT)
    slab(0.081, 0.109, 0, 0.096, 0.052, 0.112, glass, PAINT)
    slab(0.079, 0.139, 0, 0.104, 0.012, 0.124, paint, PAINT)
    for side in (-1, 1):
        for px in (0.039, 0.092, 0.127):
            slab(px, 0.112, side * 0.056, 0.009, 0.053, 0.008, paint, PAINT)
        slab(0.12, 0.092, side * 0.073, 0.019, 0.019, 0.011, FRAME)
        slab(0.167, 0.074, side * 0.044, 0.012, 0.018, 0.027, PIPE)
        slab(rear - 0.016, 0.058, side * 0.047, 0.012, 0.015, 0.022, RUST, PAINT)
        for px in (0.113, rear + 0.053, rear + 0.121) if flatbed else (0.113, rear + 0.048):
            tube(
                (px, 0.032, 0.048 * side),
                (px, 0.032, 0.074 * side),
                0.064,
                BASALT,
                round_tube=True,
            )
            tube(
                (px, 0.032, 0.074 * side),
                (px, 0.032, 0.077 * side),
                0.032,
                LIGHT_STEEL,
                round_tube=True,
            )
    slab(0.169, 0.069, 0, 0.012, 0.023, 0.059, BASALT)
    slab(0.169, 0.048, 0, 0.018, 0.018, 0.139, SHAFT)
    slab(0.066, 0.148, 0, 0.033, 0.014, 0.071, SAFETY, PAINT)
    slab((rear + 0.017) * 0.5, 0.063, 0, 0.017 - rear, 0.018, 0.129, SHAFT)
    if flatbed:
        for j in range(3):
            slab(rear + 0.061 + j * 0.088, 0.093, 0, 0.079, 0.05, 0.105, FRAME)
            slab(rear + 0.061 + j * 0.088, 0.121, 0, 0.068, 0.008, 0.095, PIPE)
    else:
        for side in (-1, 1):
            slab(-0.055, 0.078, 0.061 * side, 0.163, 0.055, 0.011, paint, PAINT)
        slab(rear, 0.078, 0, 0.016, 0.055, 0.123, paint, PAINT)
    gl_pop()


def equipment_yard() -> None:
    """資材の保管場所、係留中のケーブルドラム、整備車と進入止め。"""
    for i in range(8):
        x = -18.59 + i * 0.879
        c = (0.374, 0.417, 0.424) if i % 3 else (0.526, 0.248, 0.142)
        slab(x, DECK + 0.106, 1.08, 0.714, 0.212, 0.189, c, PAINT)
        for side in (-1, 1):
            for j in range(14):
                slab(
                    x - 0.328 + j * 0.05,
                    DECK + 0.106,
                    1.08 + side * 0.096,
                    0.012,
                    0.19,
                    0.008,
                    c,
                    PAINT,
                )
            for z in (-0.091, 0, 0.091):
                slab(x + side * 0.359, DECK + 0.105, 1.08 + z, 0.008, 0.195, 0.012, LIGHT_STEEL)
        slab(x, DECK + 0.218, 1.08, 0.719, 0.014, 0.198, SHAFT)
        slab(x + 0.211, DECK + 0.17, 1.184, 0.109, 0.048, 0.009, VAPOR_WHITE, PAINT)
    for i in range(4):
        x = -12.92 + i * 0.306
        tube((x, DECK + 0.13, 1.61), (x, DECK + 0.13, 1.78), 0.194, GRAPHITE, round_tube=True)
        for z in (1.604, 1.78):
            tube(
                (x, DECK + 0.13, z),
                (x, DECK + 0.13, z + 0.016),
                0.26,
                (0.618, 0.437, 0.251),
                round_tube=True,
            )
            tube(
                (x, DECK + 0.13, z - 0.009),
                (x, DECK + 0.13, z + 0.024),
                0.069,
                GUNMETAL,
                round_tube=True,
            )
    for x, z, yaw in (
        (-12.0, 2.15, 0.0),
        (-11.48, 2.15, 0.0),
        (6.89, -3.62, 87.0),
        (7.24, -3.62, 88.0),
    ):
        maintenance_truck(x, z, yaw)
    maintenance_truck(-9.1, 1.73, -17.0, flatbed=True)
    maintenance_truck(8.14, -2.32, 178.0, flatbed=True)
    for k in range(10):
        x = -11.05 + k * 0.33
        drum(x, DECK + 0.013, 2.57, 0.021, 0.125, SAFETY, top=0.016, kind=PAINT, sides=8)
        drum(x, DECK + 0.078, 2.57, 0.021, 0.026, BASALT, kind=PAINT, sides=8)
    for x, z in ((-10.04, -0.19), (-9.029, -0.29), (7.86, -3.749)):
        slab(x, DECK + 0.112, z, 0.776, 0.216, 0.271, FRAME)
        for j in range(5):
            slab(x - 0.304 + j * 0.152, DECK + 0.118, z + 0.136, 0.13, 0.183, 0.019, LIGHT_STEEL)
            for dy in (0, 0.026, 0.052):
                slab(
                    x - 0.304 + j * 0.152,
                    DECK + 0.153 + dy,
                    z + 0.15,
                    0.107,
                    0.01,
                    0.009,
                    GUNMETAL,
                )
        slab(x, DECK + 0.235, z, 0.816, 0.022, 0.315, PIPE)
    for x in (-9.461, -9.251, -9.041):
        drum(x, DECK + 0.01, -1.073, 0.071, 0.189, SHAFT, sides=12)
        drum(x, DECK + 0.188, -1.073, 0.075, 0.023, SAFETY, sides=12, kind=PAINT)
    # 構内道路の分岐と区画線。道路へ出る手前に横断帯を置く。
    for x in (-11.77, 8.21):
        for sign in (-1, 1):
            slab(x + sign * 0.98, DECK + 0.006, 1.51, 0.026, 0.008, 5.99, VAPOR_WHITE, PAINT)
        for i in range(8):
            slab(
                x - 0.886 + i * 0.246, DECK + 0.008, 4.25, 0.102, 0.009, 0.396, VAPOR_WHITE, PAINT
            )


# 変形や移動する設備は静的な影の地図から分け、影と本画面の両方で同じ位置に描く。
MARKERS = tuple(
    (x + (j - 1.5) * 0.219, z)
    for x, z in ((-7.83, -2.01), (-3.65, 1.642), (2.04, 2.22))
    for j in range(4)
)
MASTS = (
    (-18.0, 3.5, 2.1),
    (-8.9, -7.91, 2.3),
    (3.38, -7.72, 2.41),
    (12.0, 3.92, 2.15),
    (-16.94, 7.93, 1.95),
    (7.76, 7.31, 1.7),
)


def safety_cone() -> None:
    """底面の中央を原点にして区画用のコーンを作る。"""
    slab(0, 0.009, 0, 0.053, 0.018, 0.053, BASALT)
    drum(0, 0.016, 0, 0.026, 0.057, (0.923, 0.26, 0.104), top=0.005, sides=8, kind=PAINT)
    drum(0, 0.042, 0, 0.017, 0.012, PIPE, top=0.014, sides=8, kind=PAINT)


def integration_yard() -> None:
    """搬入路の西端に組立棟、機体の外筒、資材置場と運搬車線を設ける。"""
    gl_push()
    gl_translate(0, -0.067, 0)
    slab(-67.6, DECK - 0.099, 0.93, 26.8, 0.198, 18.8, CONCRETE, YARD)
    slab(-62.2, DECK - 0.096, 10.56, 14.53, 0.192, 4.2, CONCRETE, YARD)
    slab(-72.96, DECK + 0.006, -1.65, 1.68, 0.012, 12.55, (0.33, 0.346, 0.353), ROAD)
    for i in range(15):
        slab(-72.96, DECK + 0.018, -7.43 + i * 0.818, 0.026, 0.008, 0.456, SAFETY, PAINT)

    # 遠方は高解像度の影の範囲外。組立棟の角を日射方向に投影する。
    def cast(x: float, z: float, w: float, d: float, h: float) -> None:
        """建物から傾いた影の輪郭を床面に落とす。"""
        w, d = w * 0.5, d * 0.5
        dx, dz = -0.90 * h, 1.44 * h
        gl_normal(0.0, 1.0, 0.0)
        gl_color(0.289, 0.302, 0.308, PAINT)
        gl_begin(6)
        for u, v in (
            (-w, -d),
            (-w + dx, -d + dz),
            (-w + dx, d + dz),
            (w + dx, d + dz),
            (w, d),
            (w, -d),
        ):
            gl_vertex(x + u, DECK + 0.012, z + v)
        gl_end()

    for x, z, w, d, h in (
        (-76.66, -4.72, 4.49, 4.68, 3.23),
        (-67.94, -4.57, 5.35, 5.91, 4.01),
        (-62.16, -5.14, 4.55, 4.78, 1.92),
        (-57.27, -5.14, 3.44, 4.78, 0.83),
        (-65.52, 10.14, 5.38, 3.16, 0.96),
        (-59.79, 10.14, 4.78, 3.16, 0.96),
    ):
        cast(x, z, w, d, h)
        service_building(x, z, w, d, h)
        if h > 1.5:
            for i in range(9):
                slab(x + w * (i - 4) * 0.107, DECK + h + 0.062, z, 0.046, 0.044, d * 0.923, PIPE)
            slab(x, DECK + 0.47 * h, z + d * 0.5 + 0.049, w * 0.72, 0.873 * h, 0.071, BASALT)
            for i in range(6):
                slab(
                    x + w * (i - 2.5) * 0.12,
                    DECK + 0.47 * h,
                    z + d * 0.5 + 0.089,
                    w * 0.113,
                    0.845 * h,
                    0.039,
                    SHAFT,
                )
            slab(x, DECK + 0.927 * h, z + d * 0.5 + 0.061, w * 0.78, 0.051, 0.128, SAFETY, PAINT)
    for i in range(5):
        x = -60.78 + i * 1.18
        z = 1.41 + 0.28 * (i % 2)
        h = 1.04 + 0.57 * (i % 3)
        cast(x, z, 0.7, 0.7, h)
        drum(x, DECK, z, 0.38, 0.115, FRAME, sides=20)
        drum(x, DECK + 0.114, z, 0.335, h, PIPE, sides=24, cap=False)
        drum(x, DECK + 0.126, z, 0.314, h, BASALT, sides=24)
        for k in range(1, int(h / 0.235) + 1):
            drum(x, DECK + 0.11 + 0.235 * k, z, 0.342, 0.017, LIGHT_STEEL, sides=24)
    for i in range(36):
        x = -79.92 + (i % 7) * 0.772
        z = 1.92 + (i // 7) * 0.364
        colour = (SHAFT, (0.696, 0.365, 0.201), LIGHT_STEEL, (0.136, 0.283, 0.339))[
            (i * 7 + i // 8) % 4
        ]
        slab(x, DECK + 0.119, z, 0.689, 0.24, 0.247, colour, PAINT)
    for i in range(13):
        slab(-70.62 + i * 0.575, DECK + 0.014, 2.39, 0.028, 0.01, 1.88, VAPOR_WHITE, PAINT)
    for i in (0, 1, 4, 5, 7, 8, 10):
        x = -70.33 + i * 0.575
        slab(x, DECK + 0.093, 2.33, 0.241, 0.186, 0.79, FRAME)
        slab(x, DECK + 0.158, 2.33, 0.247, 0.14, 0.63, VAPOR_WHITE if i % 3 else SAFETY, PAINT)
    # 高架の供給管。道路をふさがないよう路肩まで下げておく。
    for i in range(3):
        z = 3.92 + i * 0.167
        tube((-54.46, DECK + 0.13, z), (-19.77, DECK + 0.13, z), 0.122, PIPE if i else FRAME)
    for i in range(34):
        slab(-54.1 + i * 1.025, DECK - 0.011, 4.088, 0.105, 0.178, 0.648, SHAFT)
    gl_pop()


def launch_complex() -> None:
    """沿岸のコンクリート敷地、車両動線、貯蔵設備と発射台をまとめる。"""
    integration_yard()
    slab(-3, DECK - 0.139, 0, 34, 0.278, 16.8, CONCRETE, YARD)
    slab(-50, DECK - 0.119, 5.8, 60, 0.122, 2.24, (0.35, 0.347, 0.33), ROAD)
    slab(-3, DECK + 0.013, 5.8, 34, 0.026, 2.24, (0.37, 0.371, 0.37), ROAD)
    for z in (4.81, 6.79):
        slab(-3, DECK + 0.031, z, 34, 0.008, 0.041, VAPOR_WHITE, PAINT)
        slab(-50, DECK - 0.052, z, 60, 0.009, 0.041, VAPOR_WHITE, PAINT)
    for i in range(57):
        slab(-79.45 + i * 1.05, DECK - 0.051, 5.8, 0.535, 0.009, 0.030, SAFETY, PAINT)
    slab(-19.939, DECK - 0.016, 5.8, 0.135, 0.085, 2.24, SHAFT)
    for i in range(32):
        slab(-19.58 + i * 1.05, DECK + 0.032, 5.8, 0.535, 0.009, 0.030, SAFETY, PAINT)
    for x in (-19.70, 13.7):
        for z in (-5.9, -1.6, 2.5):
            slab(x, DECK + 0.079, z, 0.113, 0.159, 4.0, CONCRETE, STONE)
    for i in range(22):
        slab(-19.18 + i * 1.51, DECK + 0.078, -8.125, 1.42, 0.146, 0.111, CONCRETE, STONE)
    reservoir_bank()
    mount_base()
    tower_base()
    # 低い防護壁と点検通路。手動回収時の中央には高い設備を置かない。
    for side in (-1, 1):
        z = PAD_Z + side * 1.68
        for i in range(8):
            slab(PAD_X - 1.78 + i * 0.413, DECK + 0.068, z, 0.387, 0.123, 0.081, CONCRETE, STONE)
            slab(
                PAD_X - 1.78 + i * 0.413,
                DECK + 0.134,
                z,
                0.167,
                0.014,
                0.085,
                SAFETY if i % 2 else BASALT,
                PAINT,
            )
        for j in range(3):
            x = BASE_X - 0.54 + j * 0.39
            slab(x, DECK + 0.174, side * 1.05, 0.32, 0.33, 0.225, SHAFT)
            slab(x, DECK + 0.194, side * 1.17, 0.272, 0.235, 0.022, LIGHT_STEEL)
    # 海沿いの防護柵と避雷用の接地配線。回収位置の周囲は作業空間として残す。
    for side in (-1, 1):
        z = side * 8.224
        for i in range(59):
            x = -19.85 + 0.578 * i
            slab(x, DECK + 0.112, z, 0.012, 0.253, 0.012, FRAME)
            if i % 9 == 0:
                tube((x, DECK + 0.231, z), (x + 0.19, DECK + 0.016, z), 0.011, PIPE)
        for h in (0.055, 0.11, 0.165, 0.222):
            tube((-19.85, DECK + h, z), (13.71, DECK + h, z), 0.007, SHAFT)
    for j in range(3):
        z = -6.38 + j * 0.16
        tube((-7.53, DECK + 0.232, z), (5.87, DECK + 0.232, z), 0.097, PIPE if j != 2 else FRAME)
        for x in (-7.53, 5.87):
            tube((x, DECK, z), (x, DECK + 0.252, z), 0.098, PIPE)
    for i in range(16):
        slab(-7.41 + i * 0.878, DECK + 0.092, -6.23, 0.068, 0.183, 0.536, FRAME)
    equipment_yard()


# endregion


# region 衝突後の外板と地面


def broken_face(points: tuple[Point, ...], color: RGB, material: float = METAL) -> None:
    """ちぎれた面の法線を頂点から計算する。"""
    a, b, c = (pg.Vector3(p) for p in points[:3])
    n = (b - a).cross(c - a)
    if n.length_squared() < 1e-12:
        return
    gl_normal(*n.normalize())
    gl_color(*color, material)
    gl_begin(GL_QUADS if len(points) == 4 else 4)
    for vertex in points:
        gl_vertex(*vertex)
    gl_end()


def broken_ring(model: str) -> None:
    """薄い内壁、めくれた切り口、溶接帯を持つ中空のタンク断片。"""
    n = 36
    endcap = model == "cap"
    motor = model == "motor"
    seed = 2 if endcap else 3 if motor else 1

    def rim(i: int, j: int) -> Point:
        """円周方向の番号と軸方向の段から、変形した外板の頂点を求める。"""
        a = math.tau * (i % n) / n
        fold = math.sin(4 * a + seed) + 0.51 * math.cos(7 * a - 0.4)
        edge = 1.0 if abs(j) == 2 else 0.09
        crush = 0.16 if motor else 0.079
        r = (0.97 + crush * fold + edge * 0.103 * math.sin(9 * a + j)) * (
            0.922 if j == -2 else 1.0
        )
        return (
            r * math.cos(a),
            j * 0.25 + edge * (0.063 * math.cos(12 * a + seed) + 0.056 * math.sin(5 * a - j)),
            r * 0.914 * math.sin(a),
        )

    for i in range(n):
        if not motor and (i + 7 * seed) % n in (0, 1, 2):
            continue
        for j in range(-2, 2):
            if (i + 3 * seed) % 12 == 0 and j == 1:
                continue
            face = (rim(i, j), rim(i, j + 1), rim(i + 1, j + 1), rim(i + 1, j))
            broken_face(
                face, tint(LIGHT_STEEL, 0.72 + 0.16 * math.cos(i * 4.15 + seed) + j * 0.061)
            )
            inside = tuple((x * 0.954, y, z * 0.954) for x, y, z in reversed(face))
            broken_face(inside, BASALT)
            if j == 1:
                broken_face((face[1], inside[2], inside[1], face[2]), PIPE)
    for y in (-0.267, 0.21):
        drum(0, y, 0, 0.966, 0.024, FRAME, cap=False, top=0.975, sides=26)
    if endcap:
        drum(0, 0.266, 0, 0.93, 0.13, SHAFT, top=0.74)
        drum(0, 0.384, 0, 0.74, 0.054, GUNMETAL, top=0.33)
        for angle in (12, 102, 192):
            gl_push()
            gl_rotate(angle, 0, 1, 0)
            slab(1.17, 0.12, 0, 0.52, 0.12, 0.093, FRAME)
            for j in range(6):
                slab(1.52, 0.115, j * 0.095 - 0.238, 0.57, 0.23, 0.032, GRAPHITE)
            for offset in (-0.22, 0, 0.22):
                slab(1.52 + offset, 0.119, 0, 0.031, 0.24, 0.594, FRAME)
            gl_pop()
    if motor:
        drum(0, -0.21, 0, 0.9, 0.18, BASALT)
        for i in range(12):
            a = math.tau * i / 12
            x, z = 0.68 * math.cos(a), 0.68 * math.sin(a)
            drum(x, -0.52, z, 0.15, 0.34, GUNMETAL, top=0.066, sides=8, cap=False)
            drum(x, -0.53, z, 0.154, 0.025, SHAFT, cap=False, sides=8)


def debris_mesh(model: str) -> None:
    """衝撃で裂けたパネル、曲がった金属の梁、砕石の三種類を作る。"""
    if model == "panel":
        p = ((-0.5, 0.0, -0.39), (-0.47, 0.22, 0.49), (0.07, 0.1, 0.35), (0.11, -0.16, -0.51))
        q = (p[3], p[2], (0.49, 2.9, 0.23), (0.36, 2.37, -0.49))
        for face in (p, q):
            broken_face(face, LIGHT_STEEL)
            broken_face(tuple((x, y - 0.43, z) for x, y, z in reversed(face)), SHAFT)
    elif model == "beam":
        slab(-0.13, 0, 0, 0.76, 0.7, 0.77, FRAME)
        tube((0.22, 0.0, 0.0), (0.50, 1.61, -0.12), 0.66, GUNMETAL)
        slab(-0.17, 0.42, 0, 0.48, 0.17, 1.0, RUST, PAINT)
    elif model == "stone":
        edge = (
            (-0.48, -0.3, -0.47),
            (-0.44, -0.3, 0.34),
            (0.11, -0.3, 0.49),
            (0.51, -0.3, 0.05),
            (0.27, -0.3, -0.5),
        )
        top = (0.04, 0.51, -0.13)
        for a, b in pairwise(edge + edge[:1]):
            broken_face((a, b, top), (0.393, 0.367, 0.331), STONE)
            broken_face((a, (0.0, -0.33, 0.0), b), BASALT, STONE)
    else:
        broken_ring(model)


def broken_deck() -> None:
    """陥没した舗装と、衝撃でめくれ上がる不規則な縁を三角形でつなぐ。"""
    rng = random.Random(1138)
    n = 71
    rows = []
    for k, (r, h) in enumerate(
        (
            (0.018, -0.081),
            (0.46, -0.056),
            (0.75, 0.019),
            (0.86, 0.092),
            (1.11, 0.021),
            (1.33, -0.048),
        )
    ):
        ring = []
        for i in range(n):
            a = math.tau * i / n
            radius = r * (
                1.0
                + 0.088 * math.cos(5 * a)
                + 0.051 * math.sin(11 * a)
                + rng.uniform(-0.047, 0.047)
            )
            y = h + rng.uniform(-0.016, 0.015) + (rng.uniform(-0.04, 0.09) if k == 3 else 0.0)
            ring.append((radius * math.cos(a), y, radius * math.sin(a)))
        rows.append(ring)
    for k, (inside, outside) in enumerate(pairwise(rows)):
        for i in range(n):
            j = (i + 1) % n
            dark = (0.115, 0.13, 0.19, 0.31, 0.35)[k] * rng.uniform(0.67, 1.36)
            tone = (dark, dark * 0.948, dark * 0.88)
            broken_face((inside[i], inside[j], outside[i]), tone, STONE)
            broken_face((inside[j], outside[j], outside[i]), tint(tone, 0.78), STONE)


# endregion

# endregion


# region 照明・地球・煙・カメラ効果


class SiteLighting:
    """地上設備の照明と、太陽の方向から見た奥行きに基づく投影影。"""

    def __init__(self) -> None:
        """発射場と可動設備を共通の照明で描く。"""
        self.program = shader_program(SITE_VERTEX, SITE_FRAGMENT)
        self.water = shader_program(WATER_VERTEX, WATER_FRAGMENT)
        self.vector = gl_extension("Uniform3f", None, GLint, F, F, F)
        self.scalar = gl_extension("Uniform1f", None, GLint, F)
        self.use = gl_extension("UseProgram", None, U)
        self.active = gl_extension("ActiveTexture", None, U)
        lookup = gl_extension("GetUniformLocation", GLint, U, ct.c_char_p)
        self.sea_eye = lookup(self.water, b"Eye")
        self.sea_time = lookup(self.water, b"Clock")
        self.loc = {
            k: lookup(self.program, k.encode("ascii"))
            for k in (
                "Eye",
                "Forward",
                "Right",
                "Up",
                "Clock",
                "Pad",
                "Flame",
                "Impact",
                "Shock",
                "ImpactAge",
                "SmokeGridOn",
                "Power",
                "Steel",
                "Concrete",
                "Shade",
                "HasShadows",
                "Wet",
                "LiftTime",
            )
        }
        self.use(self.program)
        sampler = gl_extension("Uniform1i", None, GLint, GLint)
        for index, key in enumerate(("Concrete", "Steel", "Shade")):
            sampler(self.loc[key], index)
        sampler(lookup(self.program, b"NoiseMap"), 3)
        sampler(lookup(self.program, b"SmokeField"), 4)
        sampler(lookup(self.program, b"Habitat"), 5)
        self.vector(self.loc["Pad"], PAD_X, DECK, PAD_Z)
        self.buffer = self.static_buffer = 0
        self.depth = 0
        self.static_ready = False
        self.resolution = 2048
        self.key: tuple = ()
        self.prepare_shadow()
        self.scalar(self.loc["HasShadows"], float(bool(self.buffer)))
        self.use(self.water)
        sampler(lookup(self.water, b"NoiseMap"), 3)
        sampler(lookup(self.water, b"Swell"), 1)
        sampler(lookup(self.water, b"Chart"), 2)
        sampler(lookup(self.water, b"Sea"), 0)
        self.use(0)

    def draw_water(self, scene: Scene, world: World) -> None:
        """空気遠近法で近海と球面の海をつなぐ。"""
        self.use(self.water)
        self.active(0x84C1)
        gl_bind_texture(GL_TEXTURE, scene.earth.swell)
        self.active(0x84C2)
        gl_bind_texture(GL_TEXTURE, scene.chart)
        self.active(0x84C0 + 3)
        gl_bind_texture(GL_TEXTURE, scene.earth.noise)
        self.active(0x84C0)
        self.vector(self.sea_eye, *scene.eye)
        self.scalar(self.sea_time, world.time)
        gl_enable(GL_BLEND)
        gl_blend_func(0x0302, 0x0303)
        gl_call(scene.water_model)
        # 汀線を描く前に球面を描き終えておき、観測範囲の端を背景へ溶け込ませる。
        self.begin(scene, world)
        gl_call(scene.shore_model)
        gl_disable(GL_BLEND)
        self.use(0)

    def prepare_shadow(self) -> None:
        """深度テクスチャを用意する。未対応の環境では照明のみを使う。"""
        try:
            generate = gl_extension("GenFramebuffers", None, GLint, P)
            self.bind = gl_extension("BindFramebuffer", None, U, U)
            attach = gl_extension("FramebufferTexture2D", None, U, U, U, U, GLint)
            status = gl_extension("CheckFramebufferStatus", U, U)
        except (RuntimeError, AttributeError):
            return
        t = U()
        gl_gen_texture(1, ct.byref(t))
        self.depth = t.value
        gl_bind_texture(GL_TEXTURE, self.depth)
        gl_upload(
            GL_TEXTURE, 0, 0x81A6, self.resolution, self.resolution, 0, 0x1902, 0x1405, None
        )
        for flag, value in (
            (0x2800, 0x2601),
            (0x2801, 0x2601),
            (0x2802, 0x812F),
            (0x2803, 0x812F),
            (0x884C, 0x884E),
            (0x884D, 0x0203),
        ):
            gl_parameter(GL_TEXTURE, flag, value)
        f = U()
        generate(1, ct.byref(f))
        self.bind(0x8D40, f.value)
        attach(0x8D40, 0x8D00, GL_TEXTURE, self.depth, 0)
        bind("DrawBuffer", None, U)(0)
        bind("ReadBuffer", None, U)(0)
        if status(0x8D40) == 0x8CD5:
            self.buffer = f.value
        self.bind(0x8D40, 0)
        if not self.buffer:
            return
        # 動かない地面・タンク・基礎の深度を保存し、次のフレームでは転送だけ行う。
        try:
            self.blit = gl_extension("BlitFramebuffer", None, *([GLint] * 8), U, U)
        except (RuntimeError, AttributeError):
            return
        cache = U()
        gl_gen_texture(1, ct.byref(cache))
        gl_bind_texture(GL_TEXTURE, cache.value)
        gl_upload(
            GL_TEXTURE, 0, 0x81A6, self.resolution, self.resolution, 0, 0x1902, 0x1405, None
        )
        gl_parameter(GL_TEXTURE, 0x2801, 0x2600)
        gl_parameter(GL_TEXTURE, 0x2800, 0x2600)
        generate(1, ct.byref(f))
        self.bind(0x8D40, f.value)
        attach(0x8D40, 0x8D00, GL_TEXTURE, cache.value, 0)
        bind("DrawBuffer", None, U)(0)
        bind("ReadBuffer", None, U)(0)
        if status(0x8D40) == 0x8CD5:
            self.static_buffer = f.value
        self.bind(0x8D40, 0)

    def update_shadow(
        self, scene: Scene, world: World, pose: tuple[float, float, float, float]
    ) -> None:
        """カメラの移動時は使い回し、物体が動いたときだけ影を再計算する。"""
        if not self.buffer:
            return
        launch = world.phase in (Phase.READY, *PRELAUNCH, Phase.ASCENT)
        p = scene.vehicle_center(world)
        stack = world.show_vehicle and p.y < 10.0
        key = tuple(round(v, 2) for v in pose) + (stack, launch)
        if world.phase == Phase.CRASH:
            key += (id(world.damage), min(720, int(world.elapsed * 36)))
        if world.damage.air and world.rocket.height < 245:
            a = world.damage.air
            key += (id(a), int(a.time * 36), a.stopped)
        if stack:
            key += tuple(round(x, 2) for x in p)
            key += (round(world.rocket.roll, 1), round(world.rocket.pitch, 1))
        if self.key == key:
            return
        self.key = key
        self.bind(0x8D40, self.buffer)
        gl_viewport(0, 0, self.resolution, self.resolution)
        gl_matrix(GL_PROJECTION)
        gl_push()
        # 太陽方向に沿って x,z をせん断し、地上の48×48の範囲を深度画像へ収める。
        s = 1 / 24
        gl_load_matrix(
            (F * 16)(
                s,
                0,
                0,
                0,
                -0.90 * s,
                1.44 * s,
                -0.125,
                0,
                0,
                s,
                0,
                0,
                (3 + 0.90 * DECK) * s,
                -1.44 * DECK * s,
                0.50 + DECK / 8,
                1,
            )
        )
        gl_matrix(GL_MODELVIEW)
        gl_push()
        gl_identity()
        if self.static_buffer:
            if not self.static_ready:
                self.bind(0x8D40, self.static_buffer)
                gl_clear(0x0100)
                gl_call(scene.harbor_model)
                self.static_ready = True
                self.bind(0x8D40, self.buffer)
            self.bind(0x8CA8, self.static_buffer)
            rect = (0, 0, self.resolution, self.resolution)
            self.blit(*rect, *rect, 0x0100, 0x2600)
            self.bind(0x8CA8, self.buffer)
        else:
            gl_clear(0x0100)
            gl_call(scene.harbor_model)
        scene.draw_tower(pose, world)
        if world.damage.air and world.rocket.height < 245:
            scene.draw_fragments(world, True)
        if stack:
            gl_push()
            gl_translate(*p)
            world.rocket.rotate_model()
            gl_scale(HULL_SCALE, HULL_SCALE, HULL_SCALE)
            scene.draw_grid_fins(world)
            if launch:
                gl_call(scene.silhouette)
            else:
                drum(0, SKIRT_Y, 0, RADIUS_M, RING_Y - SKIRT_Y, FRAME, sides=18)
            gl_pop()
        gl_pop()
        gl_matrix(GL_PROJECTION)
        gl_pop()
        gl_matrix(GL_MODELVIEW)
        self.bind(0x8D40, 0)
        gl_viewport(0, 0, *scene.size)

    def begin(self, scene: Scene, world: World) -> None:
        """視点、地面の材質、エンジンの照り返しを設定する。"""
        self.use(self.program)
        self.active(0x84C5)
        gl_bind_texture(GL_TEXTURE, scene.habitat)
        for i, tex in enumerate(
            (scene.concrete, scene.finish.steel, self.depth, scene.earth.noise)
        ):
            self.active(0x84C0 + i)
            gl_bind_texture(GL_TEXTURE, tex)
        self.active(0x84C0)
        for k, v in (
            ("Eye", scene.eye),
            ("Right", scene.right),
            ("Up", scene.up),
            ("Forward", scene.forward),
        ):
            self.vector(self.loc[k], *v)
        self.scalar(self.loc["Clock"], world.time)
        wet = 0.0
        self.scalar(
            self.loc["LiftTime"],
            world.time - world.liftoff_time if world.phase == Phase.ASCENT else -1.0,
        )
        if world.phase in PRELAUNCH:
            wet = smooth((world.elapsed - 1.20) / 1.32)
        elif world.phase != Phase.READY:
            wet = 1.0 - 0.58 * smooth((world.time - world.liftoff_time) / 37.0)
        self.scalar(self.loc["Wet"], wet)
        if world.phase == Phase.CRASH:
            damage = world.damage
            t = world.elapsed
            strength = damage.intensity(t)
            plume = damage.plume_at(t)
            self.scalar(self.loc["ImpactAge"], t)
            self.scalar(self.loc["SmokeGridOn"], float(bool(scene.fumes)))
            if scene.fumes:
                self.active(0x84C4)
                gl_bind_texture(SmokeGrid.VOLUME, scene.fumes)
                self.active(0x84C0)
            self.vector(
                self.loc["Impact"],
                damage.center.x,
                damage.center.z,
                damage.crater * smooth(t / 0.21),
            )
            self.vector(
                self.loc["Shock"], damage.fire, damage.severity * math.exp(-t * 0.32), strength
            )
            self.vector(
                self.loc["Flame"],
                damage.center.x,
                DECK + 0.72 + max(0.0, plume.height - 0.72) * (1.0 - smooth((t - 1.41) / 1.52)),
                damage.center.z,
            )
            self.scalar(self.loc["Power"], strength * (5.3 + 8.85 * plume.heat))
            return
        self.vector(self.loc["Impact"], 0, 0, 0)
        self.vector(self.loc["Shock"], 0, 0, 0)
        tip, axis = scene.booster_jet(world)
        nozzle = tip + axis * 0.27
        self.vector(self.loc["Flame"], *nozzle)
        self.scalar(
            self.loc["Power"], world.throttle * (1.0 - smooth((nozzle.y - DECK - 1.0) / 5.0))
        )


class SmokeGrid:
    """衝突地点を囲む三次元格子。温度・煤・砂塵を流速で運び、圧力と渦を解く。"""

    SIZE = 80
    HZ = SMOKE_HZ
    VOLUME = 0x806F  # GL_TEXTURE_3D
    FLOAT_RGBA = 0x881A

    def __init__(self) -> None:
        """計算シェーダーを準備し、最初の試運転で格子を確保できるようにする。"""
        source = SMOKE_SOLVER.replace("HOT_FRAGMENTS", str(HOT_FRAGMENTS))
        self.program = link_shaders(((0x91B9, source),))
        self.use = gl_extension("UseProgram", None, U)
        self.active = gl_extension("ActiveTexture", None, U)
        self.volume = gl_extension(
            "TexImage3D", None, U, GLint, GLint, GLint, GLint, GLint, GLint, U, U, P
        )
        self.image = gl_extension("BindImageTexture", None, U, U, GLint, ct.c_ubyte, GLint, U, U)
        self.dispatch = gl_extension("DispatchCompute", None, U, U, U)
        self.sync = gl_extension("MemoryBarrier", None, U)
        self.vector = gl_extension("Uniform3f", None, GLint, F, F, F)
        self.integer = gl_extension("Uniform1i", None, GLint, GLint)
        lookup = gl_extension("GetUniformLocation", GLint, U, ct.c_char_p)
        self.loc = {
            k: lookup(self.program, k.encode())
            for k in (
                "Pass",
                "Clock",
                "Event",
                "Ball",
                "Debris",
                "TrailOn",
                "Flakes[0]",
                "TouchCount",
                "TouchPoints[0]",
            )
        }
        self.sources = gl_extension("Uniform4fv", None, GLint, GLint, ct.POINTER(F))
        self.volumes: list[int] = []
        self.last: DamageEffects | None = None
        self.frame = 0

    @classmethod
    def create(cls) -> SmokeGrid | None:
        """計算シェーダーのない環境では同じ衝突モデルを直接描画する。"""
        version = bind("GetString", ct.c_char_p, U)(0x1F02)
        try:
            if tuple(map(int, version.split()[0].split(b".")[:2])) < (4, 3):
                return None
            return cls()
        except (ValueError, AttributeError, RuntimeError) as exc:
            print("煙の格子計算を簡易描画に切り替えます", exc, file=sys.stderr)
            return None

    def allocate(self) -> None:
        """速度・煙・圧力それぞれに読み書きを分けた半精度バッファを用意する。"""
        for _ in range(6):
            tex = U()
            gl_gen_texture(1, ct.byref(tex))
            gl_bind_texture(self.VOLUME, tex.value)
            for axis in (0x2802, 0x2803, 0x8072):
                gl_parameter(self.VOLUME, axis, 0x812F)
            for param in (0x2801, 0x2800):
                gl_parameter(self.VOLUME, param, 0x2601)
            self.volume(
                self.VOLUME,
                0,
                self.FLOAT_RGBA,
                self.SIZE,
                self.SIZE,
                self.SIZE,
                0,
                GL_RGBA,
                0x1406,
                None,
            )
            self.volumes.append(tex.value)
        gl_bind_texture(self.VOLUME, 0)

    def read(self, channel: int, texture: int) -> None:
        """入力格子をシェーダーの読み取り専用スロットに設定する。"""
        self.active(0x84C0 + channel)
        gl_bind_texture(self.VOLUME, texture)

    def output(self, channel: int, texture: int) -> None:
        """書き込み先は一度に全ての層を扱う。"""
        self.image(channel, texture, 0, 1, 0, 0x88B9, self.FLOAT_RGBA)

    def solve(self, mode: int) -> None:
        """後続のステップから計算結果が見えるまで同期する。"""
        self.integer(self.loc["Pass"], mode)
        self.dispatch(*([self.SIZE // 4] * 3))
        self.sync(0x28)  # image writes, texture fetches

    def update(self, hit: DamageEffects, age: float, noise: int) -> int:
        """描画の間に進んだ分だけ、一定刻みで積分する。一時停止中は格子を保持する。"""
        if not self.volumes:
            self.allocate()
        flow, gas, next_flow, next_gas, pressure, tmp = self.volumes
        target = int(age * self.HZ + 1.0e-6)
        if hit is self.last and target == self.frame:
            return gas
        self.use(self.program)
        self.active(0x84C6)
        gl_bind_texture(GL_TEXTURE, noise)
        if hit is not self.last or target < self.frame:
            self.last = hit
            self.frame = 0
            self.output(0, flow)
            self.output(1, gas)
            self.solve(-1)
        dt = 1.0 / self.HZ
        while self.frame < target:
            self.frame += 1
            t = self.frame * dt
            cur = hit.plume_at(t)
            prev = hit.plume_at(t - dt)
            self.vector(self.loc["Clock"], t, dt, self.SIZE)
            self.vector(self.loc["Event"], hit.severity, hit.fire, cur.pool)
            self.vector(self.loc["Ball"], cur.radius, cur.height, cur.heat)
            self.vector(
                self.loc["Debris"],
                cur.front,
                (cur.front - prev.front) / dt,
                (cur.radius - prev.radius) / dt,
            )
            active = self.frame <= len(hit.trails)
            self.integer(self.loc["TrailOn"], int(active))
            if active:
                trails = (F * (4 * HOT_FRAGMENTS))(*hit.trails[self.frame - 1])
                self.sources(self.loc["Flakes[0]"], HOT_FRAGMENTS, trails)
            contacts = hit.frame.recent_contacts(t) if hit.frame else []
            self.integer(self.loc["TouchCount"], len(contacts))
            if contacts:
                info = (F * (4 * len(contacts)))(*(k for contact in contacts for k in contact))
                self.sources(self.loc["TouchPoints[0]"], len(contacts), info)
            self.read(3, flow)
            self.read(4, gas)
            self.output(0, next_flow)
            self.output(1, next_gas)
            self.solve(0)
            self.read(3, next_flow)
            self.read(4, next_gas)
            self.output(2, pressure)
            self.solve(1)
            for _ in range(4):
                self.read(5, pressure)
                self.output(2, tmp)
                self.solve(2)
                pressure, tmp = tmp, pressure
            self.read(5, pressure)
            self.output(0, flow)
            self.output(1, gas)
            self.solve(3)
        self.active(0x84C0)
        self.use(0)
        return gas


def full_frame() -> None:
    """フラグメントシェーダーを画面全体に適用する。"""
    gl_begin(GL_QUADS)
    gl_vertex(-1, -1, 0)
    gl_vertex(1, -1, 0)
    gl_vertex(1, 1, 0)
    gl_vertex(-1, 1, 0)
    gl_end()


class CameraFinish:
    """描画済みの深度と光量を使い、計器を重ねる前に大気とレンズの見え方を整える。"""

    def __init__(self, size: tuple[int, int]) -> None:
        """全画面用の色と深度、蒸気用の縮小バッファをGPUに確保する。"""
        self.image, self.depth, self.vapour = [
            gl_texture(pg.Surface((1, 1)), repeat=False, mipmaps=False) for _ in range(3)
        ]
        self.copy = bind(
            "CopyTexSubImage2D", None, U, GLint, GLint, GLint, GLint, GLint, GLint, GLint
        )
        self.program = shader_program(EARTH_VERTEX, CAMERA_FRAGMENT)
        self.gas = shader_program(EARTH_VERTEX, PAD_CLOUD_FRAGMENT)
        self.use = gl_extension("UseProgram", None, U)
        self.vector = gl_extension("Uniform3f", None, GLint, F, F, F)
        self.active = gl_extension("ActiveTexture", None, U)
        location = gl_extension("GetUniformLocation", GLint, U, ct.c_char_p)
        sampler = gl_extension("Uniform1i", None, GLint, GLint)
        self.loc = {}
        for program, textures, keys in (
            (
                self.program,
                ("Frame", "Depth", "Mist"),
                (
                    "Sampling",
                    "Exposure",
                    "Optics",
                    "Sun",
                    "Ripple",
                    "Wet",
                    "AirStart",
                    "AirEnd",
                    "AirJet",
                ),
            ),
            (
                self.gas,
                ("NoiseMap", "Depth", "SmokeField"),
                (
                    "Eye",
                    "Right",
                    "Up",
                    "Forward",
                    "Centre",
                    "Span",
                    "Plume",
                    "Jet",
                    "JetAxis",
                    "JetOffset",
                    "Ball",
                    "Ground",
                ),
            ),
        ):
            self.use(program)
            for index, name in enumerate(textures):
                sampler(location(program, name.encode()), index)
            for key in keys:
                self.loc[key] = location(program, key.encode())
        self.use(0)
        self.buffer = U()
        try:
            self.bind = gl_extension("BindFramebuffer", None, U, U)
            self.attach = gl_extension("FramebufferTexture2D", None, U, U, U, U, GLint)
            self.status = gl_extension("CheckFramebufferStatus", U, U)
            gl_extension("GenFramebuffers", None, GLint, P)(1, ct.byref(self.buffer))
        except (RuntimeError, AttributeError):
            self.buffer.value = 0
        self.resize(size)

    def resize(self, size: tuple[int, int]) -> None:
        """屈折と露出は等倍に保ち、蒸気だけ計算量を抑える。"""
        self.width, self.height = size
        ratio = min(0.64, 912 / self.width)
        self.low = max(1, round(self.width * ratio)), max(1, round(self.height * ratio))
        gl_bind_texture(GL_TEXTURE, self.image)
        gl_upload(GL_TEXTURE, 0, GL_RGBA, *size, 0, GL_RGBA, GL_UNSIGNED_BYTE, None)
        gl_bind_texture(GL_TEXTURE, self.depth)
        gl_upload(GL_TEXTURE, 0, 0x81A6, *size, 0, 0x1902, 0x1405, None)
        gl_parameter(GL_TEXTURE, 0x2801, 0x2600)
        gl_parameter(GL_TEXTURE, 0x2800, 0x2600)
        gl_bind_texture(GL_TEXTURE, self.vapour)
        gl_upload(GL_TEXTURE, 0, GL_RGBA, *self.low, 0, GL_RGBA, GL_UNSIGNED_BYTE, None)
        self.available = False
        if self.buffer.value:
            self.bind(0x8D40, self.buffer.value)
            self.attach(0x8D40, 0x8CE0, GL_TEXTURE, self.vapour, 0)
            self.available = self.status(0x8D40) == 0x8CD5
            self.bind(0x8D40, 0)

    def spray(self, scene: Scene, w: World) -> float:
        """発射時の水蒸気、逆噴射時の砂塵、衝突時の爆煙を描画する。"""
        if w.phase == Phase.CRASH:
            d = w.damage
            age = w.elapsed
            if age >= d.duration:
                return 0.0
            centre = tuple(d.center)
            plume = (age, d.severity, d.fire)
            span = (d.strike, float(bool(d.frame and d.frame.parts and age > 1.0)), 2.0)
        elif w.phase in (*PRELAUNCH, Phase.ASCENT):
            age = w.launch_age
            if age < -DELUGE_LEAD or age > 6.15 or w is scene.home_flight:
                return 0.0
            centre = (PAD_X, DECK, PAD_Z)
            flood = smooth((age + DELUGE_LEAD) / 0.84)
            t = max(0.0, age)
            power = smooth(t / 0.21)
            drift = 1.0 - smooth((t - 3.44) / 2.71)
            plume = (
                age,
                (flood * 0.93 + 2.21 * power) * drift,
                3.33 * power * (1.0 - smooth((t - 0.63) / 2.52)),
            )
            span = (
                0.34 + 1.79 * flood + 10.50 * t**0.763,
                0.11 + 0.46 * flood + 4.06 * t**0.797,
                0.0,
            )
        elif w.phase in (Phase.DESCENT, Phase.CAPTURED):
            dust = w.dust
            if dust.density < 0.002:
                return 0.0
            age = min(4.5, dust.age)
            centre = tuple(dust.center)
            plume = (age, 1.86 * dust.density, 1.21 * dust.flow)
            span = (1.02 + 2.8 * age, 0.21 + 1.42 * (1 - math.exp(-age * 0.93)), 1.0)
        else:
            return 0.0
        self.bind(0x8D40, self.buffer.value)
        gl_viewport(0, 0, *self.low)
        self.use(self.gas)
        if w.phase == Phase.CRASH:
            state = d.plume_at(age)
            self.vector(self.loc["Ball"], state.radius, state.height, state.heat)
            self.vector(self.loc["Ground"], state.front, state.pool, float(bool(scene.fumes)))
            if scene.fumes:
                self.active(0x84C2)
                gl_bind_texture(SmokeGrid.VOLUME, scene.fumes)
                self.active(0x84C0)
        gl_bind_texture(GL_TEXTURE, scene.earth.noise)
        top = math.tan(FOV * 0.5)
        nozzle, axis = scene.booster_jet(w)
        plume_height = (nozzle.y - DECK) / max(0.08, -axis.y)
        # 新しい噴流と、移動前に巻き上げた砂の位置を区別する。
        offset = nozzle + axis * plume_height - pg.Vector3(centre)
        self.vector(self.loc["JetOffset"], *offset)
        jet_width = (0.238 if w.phase == Phase.ASCENT else RETRO_RADIUS) if w.thrusting else 0.0
        for key, value in (
            ("JetAxis", axis),
            ("Jet", (plume_height, max(0.05, engine_plume(w).length), jet_width)),
            ("Centre", centre),
            ("Span", span),
            ("Plume", plume),
            ("Eye", scene.eye),
            ("Forward", scene.forward - scene.up * (scene.framing * top)),
            ("Up", scene.up * top),
            ("Right", scene.right * (top * self.width / self.height)),
        ):
            self.vector(self.loc[key], *value)
        full_frame()
        self.bind(0x8D40, 0)
        gl_viewport(0, 0, self.width, self.height)
        return 1.0

    def jet_refraction(self, scene: Scene, w: World) -> None:
        """噴流の両端を画面へ投影し、熱を持つ区間とその手前の奥行きを渡す。"""
        weather = w.weather
        heat = weather.jet_heat
        if w.obstacles.side_view:
            heat *= weather.exhaust_visibility
        self.vector(self.loc["AirJet"], 0.0, 0.0, 0.0)
        if heat < 0.005:
            return
        focal = 0.5 / math.tan(FOV * 0.5)
        ends = []
        for point in (weather.jet_start, weather.jet_end):
            delta = point - scene.eye
            depth = delta.dot(scene.forward)
            if depth <= 0.13:
                return
            u = delta.dot(scene.right) * focal / depth
            v = delta.dot(scene.up) * focal / depth
            ends.append(
                (0.5 + u * self.height / self.width, 0.5 * (1 + scene.framing) + v, depth)
            )
        start, end = ends
        width = (0.26 if w.phase == Phase.ASCENT else 0.14) * focal / start[2]
        self.vector(self.loc["AirStart"], *start)
        self.vector(self.loc["AirEnd"], *end)
        self.vector(self.loc["AirJet"], width, w.time, heat)

    def develop(self, scene: Scene, w: World, height: float) -> None:
        """遠近関係を保った蒸気と接地影を重ね、点火時の光に合わせて露出を絞る。"""
        gl_disable(GL_DEPTH)
        gl_disable(GL_BLEND)
        near = (1 - smooth((height - 173) / 105)) if self.available else 0.0
        mist = 0.0
        self.active(0x84C1)
        gl_bind_texture(GL_TEXTURE, self.depth)
        if near > 0:
            self.copy(GL_TEXTURE, 0, 0, 0, 0, 0, self.width, self.height)
            self.active(0x84C0)
            mist = self.spray(scene, w)
        self.active(0x84C2)
        gl_bind_texture(GL_TEXTURE, self.vapour)
        self.active(0x84C0)
        gl_bind_texture(GL_TEXTURE, self.image)
        self.copy(GL_TEXTURE, 0, 0, 0, 0, 0, self.width, self.height)
        self.use(self.program)
        t = w.time - w.liftoff_time
        pulse = 0.0
        if w.phase == Phase.ASCENT and w is not scene.home_flight:
            pulse = smooth(t / 0.43) * (1 - smooth((t - 1.35) / 2.7))
        elif w.phase == Phase.SEPARATION:
            pulse = 0.51 * smooth(w.elapsed / 0.26) * (1 - smooth((w.elapsed - 0.34) / 1.28))
        elif w.phase == Phase.DESCENT:
            pulse = w.throttle * (1 - smooth(w.rocket.height / 48.0)) * 0.63
        elif w.phase == Phase.CRASH:
            pulse = min(1.0, w.damage.intensity(w.elapsed) * 0.57)
        self.vector(self.loc["Sampling"], 1 / self.width, 1 / self.height, smooth(height / 34000))
        self.vector(self.loc["Exposure"], near, mist, pulse)
        pulse_x = pulse_y = wave = 0.0
        if w.phase == Phase.CRASH and w.elapsed < 1.43:
            t = w.elapsed
            plume = w.damage.plume_at(t)
            offset = w.damage.center - scene.eye
            depth = offset.dot(scene.forward)
            if depth > 0.5:
                proj = 0.5 / (depth * math.tan(FOV * 0.5))
                pulse_x = 0.5 + offset.dot(scene.right) * proj * self.height / self.width
                pulse_y = 0.5 * (1.0 + scene.framing) + offset.dot(scene.up) * proj
                wave = proj * (plume.front * 0.88 + t * (11.3 + 9.6 * w.damage.fire))
        # 水滴だけを屈折させる。計器を重ねるのはカメラの描画後。
        age = w.weather.cloud_age
        wet = (
            0.0
            if age is None
            else smooth((age + 0.09) / 0.37) * (1 - smooth((age - 0.61) / 0.53))
        )
        # 水滴と雲の模様は速度が変わっても、同じ層を抜けるまで固定する。
        seed = w.weather.cloud_seed
        self.vector(self.loc["Wet"], age or 0.0, seed, wet)
        self.vector(self.loc["Ripple"], pulse_x, pulse_y, wave)
        self.vector(self.loc["Optics"], 1 / self.low[0], 1 / self.low[1], w.time)
        sun = pg.Vector3(0.90, 1.0, -1.44).normalize()
        forward = sun.dot(scene.forward)
        sx = sy = amount = 0.0
        if forward > 0.68 and w.phase == Phase.ASCENT and w is not scene.home_flight:
            scale = 0.5 / (forward * math.tan(FOV * 0.5))
            sx = 0.5 + sun.dot(scene.right) * scale * self.height / self.width
            sy = 0.5 * (1.0 + scene.framing) + sun.dot(scene.up) * scale
            amount = 1.0 - smooth((max(abs(sx - 0.5), abs(sy - 0.5)) - 0.456) / 0.115)
        self.jet_refraction(scene, w)
        self.vector(self.loc["Sun"], sx, sy, amount)
        # 画面全体に拡大してから、等倍の文字を最後に重ねる。
        gl_viewport(0, 0, *scene.output_size)
        full_frame()
        self.use(0)


class EarthRenderer:
    """球面の地表・海・雲・大気を、物理高度とカメラの向きから描画する。"""

    def __init__(self, layers: tuple[float, float]) -> None:
        """衛星データと雲の密度場をGPUに一度だけ転送する。"""
        self.layers = layers
        self.program = shader_program(EARTH_VERTEX, EARTH_FRAGMENT)
        location = gl_extension("GetUniformLocation", GLint, U, ct.c_char_p)
        self.use = gl_extension("UseProgram", None, U)
        self.scalar = gl_extension("Uniform1f", None, GLint, F)
        self.vector = gl_extension("Uniform3f", None, GLint, F, F, F)
        self.active = gl_extension("ActiveTexture", None, U)
        sampler = gl_extension("Uniform1i", None, GLint, GLint)
        self.locations = {
            name: location(self.program, name.encode("ascii"))
            for name in (
                "Forward",
                "Right",
                "Up",
                "Eye",
                "Aspect",
                "HalfFov",
                "Time",
                "Site",
                "Dawn",
                "Layers",
                "BankMode",
                "CloudPass",
            )
        }
        self.use(self.program)
        self.vector(self.locations["Site"], SITE_LONGITUDE, SITE_LATITUDE, EARTH_RADIUS_M / 1000)
        self.textures: list[int] = []
        for name, filename, repeat in (
            ("Surface", "earth.jpg", True),
            ("Japan", "japan.jpg", False),
            ("Clouds", "clouds.jpg", True),
            ("Kyushu", "kyushu.jpg", False),
            ("Islands", "islands.jpg", False),
            ("Shore", "shore.jpg", False),
        ):
            image = pg.image.load(FIG_DIR / filename)
            sampler(location(self.program, name.encode("ascii")), len(self.textures))
            self.textures.append(gl_texture(image, repeat))
        # NOAA ETOPO 2022 の標高格子。北緯35→30°、東経128→135°、海抜8 m刻み。
        sampler(location(self.program, b"Relief"), len(self.textures))
        heights = zlib.decompress((FIG_DIR / "kyushu_heights.zlib").read_bytes())
        dem = pg.image.frombytes(heights, (1680, 1200), "P")
        dem.set_palette([(n, n, n) for n in range(256)])
        self.textures.append(gl_texture(dem.convert(24), False))
        sampler(location(self.program, b"Swell"), len(self.textures))
        spectrum = pg.image.load(FIG_DIR / "waves.png")
        self.swell = gl_texture(spectrum)
        self.textures.append(self.swell)
        # 国土地理院の標高タイルと ESA WorldCover を加工した種子島の10 m格子。
        # 10.24 km 四方の標高、植生、反射率、汀線からの距離を格納。
        sampler(location(self.program, b"Hills"), len(self.textures))
        survey = zlib.decompress((FIG_DIR / "site_hills.zlib").read_bytes())
        self.textures.append(gl_texture(pg.image.frombytes(survey, (1024, 1024), "RGBA"), False))
        # 海面の微細な凹凸と雲の輪郭用。ゲーム進行の乱数には影響させない。
        field = bytearray(random.Random(34617).randbytes(512 * 512 * 4))
        # 隣接する高さのノイズを赤と緑に並べ、1回の参照で立体的に補間する。
        for row in range(512):
            start = (row + 17) % 512 * 2048
            band = field[start : start + 2048 : 4]
            field[row * 2048 + 1 : (row + 1) * 2048 : 4] = band[37:] + band[:37]
        sampler(location(self.program, b"NoiseMap"), len(self.textures))
        self.noise = gl_texture(pg.image.frombytes(bytes(field), (512, 512), "RGBA"))
        self.textures.append(self.noise)
        self.buffer = U()
        self.cloud_size = (0, 0)
        self.cloud_ready = False
        for slot, uniform in enumerate(
            (b"Banks", b"ShadowField", b"CloudImage"), len(self.textures)
        ):
            sampler(location(self.program, uniform), slot)
        self.prepare_clouds()
        self.use(0)

    def prepare_clouds(self) -> None:
        """初期化時に遠方の雲と影を一度だけ積分する。未対応のGPUでは毎回直接描く。"""
        try:
            self.bind = gl_extension("BindFramebuffer", None, U, U)
            self.attach = gl_extension("FramebufferTexture2D", None, U, U, U, U, GLint)
            self.status = gl_extension("CheckFramebufferStatus", U, U)
            gl_extension("GenFramebuffers", None, GLint, P)(1, ct.byref(self.buffer))
        except (RuntimeError, AttributeError):
            return
        if not self.buffer.value:
            return

        loc = self.locations
        self.vector(loc["Eye"], 0.0, 0.0, 0.0)
        self.vector(loc["Layers"], *self.layers, 0.0)
        gl_disable(GL_DEPTH)
        gl_disable(GL_BLEND)
        # 照明と地上から見た積雲にはノイズだけを使い、出力先は入力に結び付けない。
        self.active(0x84C0 + len(self.textures) - 1)
        gl_bind_texture(GL_TEXTURE, self.noise)
        self.active(0x84C0)
        cache = []
        self.bind(0x8D40, self.buffer.value)
        try:
            for mode, size in ((-1.0, (3584, 640)), (-2.0, (1792, 1568))):
                layer = gl_texture(pg.Surface((1, 1)), repeat=False, mipmaps=False)
                if not self.cloud_target(layer, size):
                    return
                self.scalar(loc["BankMode"], mode)
                gl_viewport(0, 0, *size)
                full_frame()
                cache.append(layer)
            self.textures.extend(cache)
            self.cloud_image = gl_texture(pg.Surface((1, 1)), repeat=False, mipmaps=False)
            self.cloud_ready = True
        finally:
            self.bind(0x8D40, 0)
            self.scalar(loc["BankMode"], float(self.cloud_ready))

    def cloud_target(self, layer: int, size: tuple[int, int]) -> bool:
        """雲の散乱光と不透明度の格納先を確保し、描画可能か確認する。"""
        gl_bind_texture(GL_TEXTURE, layer)
        gl_upload(GL_TEXTURE, 0, GL_RGBA, *size, 0, GL_RGBA, GL_UNSIGNED_BYTE, None)
        gl_bind_texture(GL_TEXTURE, 0)
        self.attach(0x8D40, 0x8CE0, GL_TEXTURE, layer, 0)
        return self.status(0x8D40) == 0x8CD5

    def cloud_view(self, viewport: tuple[int, int]) -> None:
        """滑らかな立体雲だけ別に積分し、地球・機体・計器の解像度は維持する。"""
        w, h = viewport
        scale = min(0.67, 1152 / w)
        size = max(1, round(w * scale)), max(1, round(h * scale))
        mode = self.locations["CloudPass"]
        self.active(0x84C0 + len(self.textures))
        gl_bind_texture(GL_TEXTURE, 0)
        self.bind(0x8D40, self.buffer.value)
        try:
            if self.cloud_size != size:
                if not self.cloud_target(self.cloud_image, size):
                    self.cloud_ready = False
                    return
                self.cloud_size = size
            gl_viewport(0, 0, *size)
            self.scalar(mode, 1.0)
            full_frame()
        finally:
            self.bind(0x8D40, 0)
            gl_viewport(0, 0, *viewport)
        gl_bind_texture(GL_TEXTURE, self.cloud_image)
        self.scalar(mode, -1.0)

    def draw(
        self,
        eye: Point,
        forward: pg.Vector3,
        right: pg.Vector3,
        up: pg.Vector3,
        aspect: float,
        fov: float,
        time: float,
        cloud_time: float = 0.0,
        viewport: tuple[int, int] | None = None,
        dawn: Point = (0.0, 0.0, 0.0),
    ) -> None:
        """地表までの距離や雲との視差を求めるため、視点をkm単位で渡す。"""
        self.use(self.program)
        loc = self.locations
        x, y, z = eye
        self.vector(loc["Eye"], x / 1000, max(1.5, y) / 1000, z / 1000)
        for name, vec in (("Forward", forward), ("Right", right), ("Up", up)):
            self.vector(loc[name], *vec)
        self.scalar(loc["Aspect"], aspect)
        self.scalar(loc["HalfFov"], math.tan(fov / 2))
        self.vector(loc["Dawn"], *dawn)
        self.vector(loc["Layers"], *self.layers, cloud_time)
        self.scalar(loc["Time"], time)
        for slot, texture in enumerate(self.textures):
            self.active(0x84C0 + slot)
            gl_bind_texture(GL_TEXTURE, texture)
        self.scalar(loc["CloudPass"], 0.0)
        if self.cloud_ready and viewport:
            self.cloud_view(viewport)
        full_frame()
        self.use(0)
        self.active(0x84C0)


# endregion


# region 効果音の再生と音量調整


class Audio:
    """機体内の音、エンジン、気流、単発音を別々に制御する。"""

    # Sound で制作した環境音と効果音。名前は sound 内の Ogg Vorbis ファイルに対応する。
    clips: ClassVar[tuple[str, ...]] = (
        "alert",
        "beam",
        "bolt",
        "burn",
        "cabin",
        "capture",
        "cursor",
        "cutoff",
        "engine",
        "explosion",
        "hit",
        "ignition",
        "impact",
        "liftoff",
        "rivet",
        "rush",
        "shear",
        "skim",
        "spray",
        "sweep",
        "switch",
        "vent",
        "wind",
    )

    # メニューと計器は機内で聞く。機体の外で鳴る音は高度に合わせて減衰する。
    panel_cues: ClassVar[frozenset[str]] = frozenset(("cursor", "switch", "alert", "repair"))
    levels: ClassVar[dict[str, tuple[str, float]]] = {
        "cursor": ("cursor", 0.38),
        "switch": ("switch", 0.56),
        "vent": ("vent", 0.68),
        "spray": ("spray", 0.59),
        "hit": ("hit", 0.76),
        "repair": ("switch", 0.51),
        "thunder": ("impact", 0.86),
        "burn": ("burn", 0.68),
        "alert": ("alert", 0.36),
        "pin": ("beam", 0.62),
        "capture": ("capture", 0.78),
        "lock": ("rivet", 0.45),
        "impact": ("impact", 0.89),
        "metal": ("beam", 0.43),
        "explosion": ("explosion", 0.94),
        "pass_l": ("skim", 0.54),
        "pass_r": ("skim", 0.54),
    }
    # 同じ鉄骨の衝突音を連打しないよう、ボルトや梁の短い音を使い分ける。
    debris: ClassVar[tuple[str, ...]] = ("beam", "bolt", "rivet", "hit", "bolt", "beam", "rivet")

    def __init__(self, muted: bool = False) -> None:
        """全ての録音をメモリに展開する。音声機器がなくても起動できる。"""
        self.muted = muted
        self.sounds: dict[str, pg.mixer.Sound] = {}
        self.world: World | None = None
        self.paused = False
        self.burning = False
        self.last_start = -1.0
        self.last_gain = 0.0
        self.last_metal = self.last_cursor = -1.0
        self.debris_index = 0
        self.outside: dict[int, tuple[float, float, float]] = {}
        if not pg.mixer.get_init():
            return
        try:
            self.sounds = {
                name: pg.mixer.Sound(file=str(SOUND_DIR / f"{name}.ogg")) for name in self.clips
            }
            pg.mixer.set_num_channels(16)
            pg.mixer.set_reserved(4)
            self.engine = pg.mixer.Channel(0)
            self.valve = pg.mixer.Channel(1)
            self.wind = pg.mixer.Channel(2)
            self.cabin = pg.mixer.Channel(3)
            self.effects = tuple(pg.mixer.Channel(i) for i in range(4, 16))
        except (OSError, pg.error) as err:
            self.sounds.clear()
            print(f"効果音を再生できません　{err}", file=sys.stderr)

    @staticmethod
    def exterior_gain(w: World) -> float:
        """外部カメラで聞く音量。密度を目安に減衰させ、40～65kmで無音へ滑らかに絞る。"""
        altitude = w.rocket.height - GROUND_HEIGHT
        # 65 km は演出上の境界。実際の大気はこの高さで途切れるわけではない。
        fade = 1.0 - smooth((altitude - 40_000) / 25_000)
        return math.sqrt(air_density(w.rocket.height) / 1.225) * fade

    @staticmethod
    def engine_gain(w: World) -> float:
        """噴射中の音量に推力と空気密度を反映する。"""
        if not w.thrusting or w.throttle <= 0 or w.rocket.fuel <= 0:
            return 0.0
        level = 0.83 if w.phase == Phase.ASCENT else 0.73
        return level * Audio.exterior_gain(w) * math.sqrt(w.throttle)

    def set_engine(self, w: World) -> None:
        """一度きりの離床音と、繰り返し点火できる逆噴射音を切り替える。"""
        firing = w.thrusting and w.throttle > 0 and w.rocket.fuel > 0
        gain = self.engine_gain(w)
        launching = w.phase == Phase.ASCENT
        if self.exterior_gain(w) <= 0:
            if self.engine.get_busy():
                self.engine.stop()
            if self.valve.get_busy():
                self.valve.stop()
        elif firing:
            # 高空から戻った時や消音を解除した時に点火の衝撃を繰り返さない。
            if not self.burning or not self.engine.get_busy():
                if launching and w.time - w.liftoff_time < 0.30:
                    self.engine.play(self.sounds["liftoff"])
                else:
                    if not launching and not self.burning and w.time - self.last_start >= 0.24:
                        self.valve.set_volume(gain * 0.92)
                        self.valve.play(self.sounds["ignition"])
                    self.engine.play(self.sounds["engine"], loops=-1, fade_ms=155)
            self.engine.set_volume(gain)
        elif self.burning:
            self.engine.fadeout(135)
            self.valve.fadeout(60)
            if w.phase not in (Phase.CRASH, Phase.BREAKUP) and w.time - self.last_start > 0.26:
                self.valve.set_volume(self.last_gain * 0.73)
                self.valve.play(self.sounds["cutoff"])
        if firing and not self.burning:
            self.last_start = w.time
        self.burning = firing
        self.last_gain = gain

    def set_ambience(self, w: World) -> None:
        """ホームでは機内の振動、飛行中は対気速度に応じた風切り音を鳴らす。"""
        if w.phase == Phase.PAD:
            # 点火するまでは発射場の低い機械音だけを残す。
            self.cabin.set_volume(0.72 - 0.46 * smooth(w.elapsed / 0.85))
            if not self.cabin.get_busy():
                self.cabin.play(self.sounds["cabin"], loops=-1, fade_ms=240)
            return
        if w.phase == Phase.READY:
            if not self.cabin.get_busy():
                self.cabin.set_volume(0.72)
                self.cabin.play(self.sounds["cabin"], loops=-1, fade_ms=520)
            return
        if self.cabin.get_busy():
            # ホームからカウントダウンに入ると、放水が始まる前に機内音が消える。
            age = w.elapsed if w.phase == Phase.COUNTDOWN else 1.0
            if age < 0.85:
                self.cabin.set_volume(0.72 * (1.0 - smooth(age / 0.85)))
            else:
                self.cabin.stop()
        r = w.rocket
        speed = math.hypot(r.vy, r.vx, r.vz) * self.exterior_gain(w)
        gain = 0.53 * smooth(speed / 264)
        if w.phase in (Phase.COUNTDOWN, *RESULTS) or gain < 0.008:
            if self.wind.get_busy():
                self.wind.stop()
        else:
            self.wind.set_volume(gain)
            if not self.wind.get_busy():
                self.wind.play(self.sounds["wind"], loops=-1, fade_ms=170)

    def effect(self, event: str, w: World) -> tuple[str, float, float]:
        """接触した物体や衝突速度、残燃料から録音・音量・通過方向を決める。"""
        name, gain = self.levels[event]
        damage = w.damage
        direction = 0.0
        if event == "hit":
            name = {"鳥": "rivet", "アザラシ": "hit", "UFO": "beam"}.get(damage.cause, "hit")
            gain *= 0.54 + 0.46 * min(1.0, damage.lost / 15)
        elif event in ("pin", "lock"):
            gain *= 0.58 + 0.42 * w.recovery.load
        elif event == "impact":
            gain *= (0.22 + 0.78 * min(1.0, damage.severity)) * (1.0 - 0.67 * damage.fire)
        elif event == "explosion":
            gain *= damage.fire
        elif event == "metal":
            if w.phase == Phase.BREAKUP and w.elapsed < 0.2:
                return "shear", 0.93, 0.0
            if w.time - self.last_metal < 0.16:
                return name, 0.0, 0.0
            self.last_metal = w.time
            name = self.debris[self.debris_index % len(self.debris)]
            self.debris_index += 1
            gain *= 0.82 if name in ("beam", "hit") else 0.55
        elif event in ("pass_l", "pass_r"):
            direction = 1.0 if event == "pass_r" else -1.0
            c = w.obstacles
            if c.side_view and w.course.formations:
                c = w.course
                group = min(c.formations, key=lambda g: abs(g.flights[0].meet - c.progress))
                lead = group.flights[0]
                name = {
                    "鳥": "skim",
                    SPECIAL_BIRD: "skim",
                    "アザラシ": "rush",
                    "航空機": "rush",
                    "ドローン": "sweep",
                    "隕石": "rush",
                }.get(lead.kind, "sweep")
                gain *= 1.0 - 0.65 * smooth(abs(lead.aim - w.rocket.x) / 42.0)
        return name, gain, direction

    def set_effects(self, events: list[str], w: World) -> None:
        """障害物は飛んでいく方向に音像を移動し、機外音は再生中も高度に従う。"""
        exterior = self.exterior_gain(w)
        for slot in tuple(self.outside):
            if not self.effects[slot].get_busy() or exterior <= 0:
                self.effects[slot].stop()
                del self.outside[slot]
        for event in events:
            if event not in self.levels:
                continue
            if event == "cursor":
                if w.time - self.last_cursor < 0.055:
                    continue
                self.last_cursor = w.time
            internal = event in self.panel_cues
            if not internal and exterior <= 0:
                continue
            name, gain, direction = self.effect(event, w)
            if gain <= 0:
                continue
            for slot, channel in enumerate(self.effects):
                if channel.get_busy():
                    continue
                channel.set_volume(gain if internal else gain * exterior)
                channel.play(self.sounds[name])
                if not internal:
                    self.outside[slot] = (w.time, gain, direction)
                break
        for slot, (start, gain, direction) in self.outside.items():
            volume = gain * exterior
            pan = direction * (2.0 * smooth((w.time - start) / 0.38) - 1.0)
            self.effects[slot].set_volume(
                volume * (1.0 - 0.78 * max(0.0, pan)), volume * (1.0 + 0.78 * min(0.0, pan))
            )

    def update(self, w: World) -> None:
        """消音・一時停止とゲームのやり直しを扱い、イベントを一度だけ消費する。"""
        events = w.sound_events[:]
        w.sound_events.clear()
        if not self.sounds:
            return
        if w is not self.world or self.muted:
            if self.world is not None:
                pg.mixer.stop()
            self.world = None if self.muted else w
            self.burning = w.thrusting
            self.paused = False
            self.last_start = self.last_metal = self.last_cursor = -1.0
            self.last_gain = 0.0
            self.debris_index = 0
            self.outside.clear()
            if self.muted:
                return
        if w.paused != self.paused:
            self.paused = w.paused
            if self.paused:
                pg.mixer.pause()
            else:
                pg.mixer.unpause()
        if w.paused:
            return
        self.set_engine(w)
        self.set_ambience(w)
        self.set_effects(events, w)


# endregion


# region ホーム・メニュー・計器・結果画面


def ui_layout(size: tuple[int, int]) -> tuple[float, int, int]:
    """画面比率が違っても文字と円を変形させない倍率と、中央配置の原点を返す。"""
    width, height = size
    w, h = BASE_SIZE
    scale = min(width / w, height / h)
    return scale, round((width - w * scale) / 2), round((height - h * scale) / 2)


class Hud:
    """ゲーム画面に必要な情報を重ねる。"""

    def __init__(self, size: tuple[int, int] = BASE_SIZE) -> None:
        """共通の描画面と日本語フォントを用意する。"""
        self.font_dir = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        self.fonts: dict[int, pg.font.Font] = {}
        self.cache: dict[tuple[str, int, tuple], pg.Surface] = {}
        self.resize(size)

    def resize(self, size: tuple[int, int]) -> None:
        """表示倍率を変更したら、同じ文字でも新しい大きさで描き直す。"""
        self.scale, self.left, self.top = ui_layout(size)
        self.surface = pg.Surface(size, pg.SRCALPHA)
        self.fonts.clear()
        self.cache.clear()

    def px(self, length: float) -> int:
        """基準画面での長さを実ピクセルに換算する。"""
        return round(length * self.scale)

    def point(self, x: float, y: float) -> tuple[int, int]:
        """基準画面の座標を描画先に移す。"""
        return self.left + self.px(x), self.top + self.px(y)

    def box(self, bounds: tuple | pg.Rect) -> pg.Rect:
        """隣接する部品の辺が一致するよう、両端をそれぞれ丸める。"""
        x, y, w, h = bounds
        return pg.Rect(
            self.point(x, y), (self.px(x + w) - self.px(x), self.px(y + h) - self.px(y))
        )

    def rect(
        self, color: tuple, bounds: tuple | pg.Rect, width: float = 0, border_radius: int = 0
    ) -> None:
        """パネルやゲージを実解像度で描く。"""
        pg.draw.rect(
            self.surface, color, self.box(bounds), self.px(width), self.px(border_radius)
        )

    def line(self, color: tuple, start: tuple, end: tuple, width: float = 1) -> None:
        """線の太さも画面に合わせる。"""
        pg.draw.line(
            self.surface, color, self.point(*start), self.point(*end), max(1, self.px(width))
        )

    def blit(self, image: pg.Surface, pos: tuple[int, int]) -> None:
        """準備済みの部品を指定位置に表示する。"""
        self.surface.blit(image, self.point(*pos))

    def text_width(self, text: str, size: int) -> int:
        """文字幅をパネルのレイアウトに使う基準単位で返す。"""
        return math.ceil(self.font(size).size(text)[0] / self.scale)

    def font(self, size: int) -> pg.font.Font:
        """各担当が指定した文字サイズのフォントを初回だけ読み込む。"""
        if size not in self.fonts:
            choices = self.font_dir / ("meiryob.ttc" if size >= 19 else "meiryo.ttc")
            self.fonts[size] = (
                pg.font.Font(str(choices), self.px(size))
                if choices.is_file()
                else pg.font.SysFont(
                    ["Noto Sans CJK JP", "Yu Gothic", "MS Gothic", "Arial"],
                    self.px(size),
                    bold=size >= 19,
                )
            )
        return self.fonts[size]

    def write(
        self,
        value: str,
        x: int,
        y: int,
        size: int = 16,
        color: tuple = INK,
        anchor: str = "topleft",
    ) -> None:
        """文字を指定した基準位置へ置く。"""
        key = (value, size, color)
        image = self.cache.get(key)
        if image is None:
            if len(self.cache) > 600:
                self.cache.clear()
            image = self.font(size).render(value, True, color)
            self.cache[key] = image
        self.surface.blit(image, image.get_rect(**{anchor: self.point(x, y)}))

    def glass(self, size: tuple, opacity: int) -> None:
        """暗い半透明の背景を描く。"""
        self.rect((2, 4, 7, opacity), size)

    def panel(self, rect: tuple[int, int, int, int], opacity: int = 211) -> None:
        """昼の海面と暗い宇宙の両方で文字が読める背景を描く。"""
        self.glass(rect, opacity)
        self.rect((202, 208, 216, 132), rect, 1)

    def number(self, value: str, unit: str, x: int, y: int, color: tuple) -> None:
        """可変桁の数値に小さい単位を添える。"""
        self.write(value, x, y, 22, color)
        self.write(unit, x + self.text_width(value, 22) + 5, y + 9, 12, SOFT)

    def meter(self, label: str, value: float, x: int, y: int, width: int, color: tuple) -> None:
        """残量をパーセントと連続したバーで示す。"""
        self.write(label, x, y - 11, 13, SOFT)
        text = f"{value:.1f}%" if value >= 0.05 or value == 0 else "<0.1%"
        self.write(text, x + width, y - 11, 13, INK, "topright")
        self.rect((62, 82, 94, 245), (x, y + 13, width, 5), border_radius=2)
        filled = round(width * clamp(value / 100, 0, 1))
        if filled:
            self.rect(color, (x, y + 13, filled, 5), border_radius=2)

    def alert(self, label: str, color: tuple) -> None:
        """被弾時の損傷を上部中央に表示する。"""
        width = self.text_width(label, 17) + 42
        x = 540 - width // 2
        self.panel((x, 24, width, 44), 218)
        self.write(label, 540, 46, 17, color, "center")


@dataclass(frozen=True)
class MenuItem:
    """各ボタンの表示名と範囲。描画とクリック判定で座標を共有する。"""

    action: str
    label: str
    bounds: tuple[int, int, int, int]


HOME_ITEMS = (
    MenuItem("launch", "ゲーム開始", (55, 357, 196, 49)),
    MenuItem("guide", "遊び方", (55, 406, 196, 49)),
    MenuItem("quit", "終了", (55, 455, 196, 49)),
)
GUIDE_ITEMS = (
    MenuItem("launch", "ゲーム開始", (61, 483, 201, 46)),
    MenuItem("back", "戻る", (274, 483, 136, 46)),
)
IGNITE = MenuItem("ignite", "発射", (460, 544, 160, 60))
PAD_PAUSE_ITEMS = (
    MenuItem("resume", "再開", (436, 270, 213, 48)),
    MenuItem("home", "ホームに戻る", (436, 324, 213, 48)),
)
PAUSE_ITEMS = (
    MenuItem("resume", "再開", (436, 270, 213, 48)),
    MenuItem("retry", "降下から再挑戦", (436, 324, 213, 48)),
    MenuItem("home", "ホームに戻る", (436, 378, 213, 48)),
)
RESULT_ITEMS = (
    MenuItem("launch", "打ち上げから", (824, 481, 214, 40)),
    MenuItem("retry", "降下から再挑戦", (824, 528, 214, 40)),
    MenuItem("home", "ホームに戻る", (824, 575, 214, 40)),
)
FAILED_RETRY = MenuItem("retry", "降下から再挑戦", (868, 552, 188, 52))


def result_visible(w: World) -> bool:
    """回収後の動きと衝突直後の様子を見せてから、表示と入力を同時に切り替える。"""
    return w.phase in RESULTS and w.elapsed > (1.19 if w.phase == Phase.CAPTURED else 1.78)


@dataclass
class HomeMenu:
    """ホーム、遊び方、一時停止、結果画面の選択状態を管理する。"""

    focus: int = 0
    guide: bool = False
    pointing: bool = False
    aim: tuple[float, float] = (0.0, 0.0)
    fade_until: float = 0.0

    def items(self, w: World) -> tuple[MenuItem, ...]:
        """入力を受け付ける画面のボタンだけを返す。"""
        if w.phase == Phase.READY:
            return GUIDE_ITEMS if self.guide else HOME_ITEMS
        if w.paused:
            return PAD_PAUSE_ITEMS if w.phase == Phase.PAD else PAUSE_ITEMS
        if w.phase == Phase.PAD:
            return (IGNITE,)
        if w.phase == Phase.BREAKUP or (
            w.phase in (Phase.RETURN, Phase.DESCENT) and w.rocket.broken
        ):
            return (FAILED_RETRY,)
        if result_visible(w):
            return RESULT_ITEMS
        return ()

    def activate(self, action: str, game: SideGame) -> None:
        """マウス、ショートカット、決定キーを同じ処理に集約する。"""
        self.focus = 0
        self.pointing = False
        self.guide = action == "guide"
        self.fade_until = 0.0
        if action == "home":
            self.aim = (0.0, 0.0)
            game.reset()
            self.fade_until = game.world.time + 0.27
        elif action == "back":
            self.focus = 1
        elif action == "pause":
            game.world.paused = True
        elif action == "resume":
            game.world.paused = False
        elif action == "retry":
            game.retry()
            self.fade_until = game.world.time + 0.24
        elif action == "ignite":
            game.ignite()
        elif action == "launch":
            if game.world.phase != Phase.READY:
                game.reset()
            game.begin_launch()
            self.fade_until = game.world.time + 0.27

    def key_action(self, key: int, w: World) -> str:
        """上下で選択し、決定と戻るの行き先を現在の画面に合わせる。"""
        if w.phase == Phase.PAD and not w.paused:
            # 「ゲーム開始」を決めた Enter の連打では離床させない。
            if key == pg.K_SPACE:
                return "ignite"
            if key in (pg.K_ESCAPE, pg.K_BACKSPACE):
                return "home"
            return "pause" if key == pg.K_p else ""
        items = self.items(w)
        if items:
            if key in (pg.K_UP, pg.K_w, pg.K_LEFT, pg.K_DOWN, pg.K_s, pg.K_RIGHT, pg.K_TAB):
                step = -1 if key in (pg.K_UP, pg.K_w, pg.K_LEFT) else 1
                self.focus = (self.focus + step) % len(items)
                self.pointing = False
                return ""
            if key in (pg.K_RETURN, pg.K_KP_ENTER):
                return items[self.focus % len(items)].action
        if w.phase == Phase.READY:
            if self.guide:
                if key in (pg.K_ESCAPE, pg.K_BACKSPACE, pg.K_F1, pg.K_h):
                    return "back"
            elif key == pg.K_ESCAPE:
                return "quit"
            return "guide" if key == pg.K_F1 else ""
        if key == pg.K_r and w.phase != Phase.PAD:
            return "retry"
        if w.phase == Phase.BREAKUP and not w.paused and key in (pg.K_h, pg.K_BACKSPACE):
            return "home"
        if w.phase in RESULTS:
            if key in (pg.K_h, pg.K_ESCAPE, pg.K_BACKSPACE):
                return "home"
            if key in (pg.K_RETURN, pg.K_KP_ENTER):
                return "launch"
        elif key in (pg.K_p, pg.K_ESCAPE):
            return "resume" if w.paused else "pause"
        elif w.paused and key in (pg.K_h, pg.K_BACKSPACE):
            return "home"
        return ""

    def handle(self, event: pg.event.Event, game: SideGame, size: tuple[int, int]) -> bool:
        """画面の倍率に合わせて座標を戻す。終了が選ばれたときだけ False を返す。"""
        w = game.world
        previous_focus = self.focus
        action = ""
        if event.type == pg.KEYDOWN:
            if event.key == pg.K_SPACE and getattr(event, "repeat", False):
                return True
            action = self.key_action(event.key, w)
        elif event.type == pg.WINDOWFOCUSLOST:
            self.aim = (0.0, 0.0)
            self.pointing = False
            if not w.paused and w.phase not in (Phase.READY, *RESULTS):
                action = "pause"
        elif event.type in (pg.MOUSEMOTION, pg.MOUSEBUTTONDOWN):
            scale, left, top = ui_layout(size)
            pos = ((event.pos[0] - left + 0.5) / scale, (event.pos[1] - top + 0.5) / scale)
            if w.phase == Phase.READY:
                self.aim = (2 * pos[0] / BASE_SIZE[0] - 1, 2 * pos[1] / BASE_SIZE[1] - 1)
            self.pointing = False
            for i, item in enumerate(self.items(w)):
                x, y, width, height = item.bounds
                if x <= pos[0] < x + width and y <= pos[1] < y + height:
                    self.focus = i
                    self.pointing = True
                    if event.type == pg.MOUSEBUTTONDOWN and event.button == 1:
                        action = item.action
                    break
        elif event.type == pg.WINDOWLEAVE:
            self.aim = (0.0, 0.0)
            self.pointing = False
        if action == "quit":
            return False
        if action:
            self.activate(action, game)
            if action in ("guide", "back", "home"):
                game.world.sound_events.append("switch")
        elif w.phase == Phase.READY and self.focus != previous_focus:
            w.sound_events.append("cursor")
        return True


class FlightHUD(Hud):
    """飛行映像の中心を空け、文字と計器を実ピクセルで描く。"""

    TOOLS = ((Quality.HIGH, 844), (Quality.LIGHT, 888), (pg.K_m, 949), (pg.K_F11, 1002))

    def __init__(self, size: tuple[int, int] = BASE_SIZE) -> None:
        """マウス、キーボード、効果音の状態を保持する。"""
        self.quality = Quality.HIGH
        self.nav = HomeMenu()
        self.sound_message = ""
        self.sound_until = 0
        self.silent = False
        self.fullscreen = False
        self.hover: int | Quality = 0
        super().__init__(size)

    def resize(self, size: tuple[int, int]) -> None:
        """同じ論理座標で文字・機器を再生成し、表示とクリック判定を一致させる。"""
        super().resize(size)
        self.panels: list[pg.Rect] = []
        self.faces: dict[tuple, pg.font.Font] = {}
        self.glyph: dict[tuple, pg.Surface] = {}
        self.cover = self.gradient(
            ((0, 170), (154, 147), (298, 122), (515, 30), (640, 0)), vertical=False
        )
        self.manual = self.gradient(
            ((0, 248), (420, 235), (665, 200), (858, 71), (1080, 30)), vertical=False
        )
        self.horizon = self.gradient(((477, 0), (522, 43), (555, 146), (605, 188), (640, 224)))
        self.ceiling = self.gradient(((0, 199), (38, 169), (78, 135), (126, 0)))
        self.results = self.gradient(((346, 0), (406, 39), (475, 199), (528, 226), (640, 248)))
        self.missed_band = self.gradient(
            ((309, 0), (375, 55), (420, 194), (498, 222), (640, 248))
        )
        self.shutter = pg.Surface(size, pg.SRCALPHA)
        self.title_image = self.make_title()

    def gradient(self, stops: tuple, vertical: bool = True) -> tuple[pg.Surface, pg.Rect]:
        """計器の後ろだけに薄い明暗差を作り、画面端の余白にも連続させる。"""
        width, height = self.surface.get_size()
        length = height if vertical else width
        offset = self.top if vertical else self.left
        stops = tuple((round(x * self.scale) + offset, v) for x, v in stops)
        lo, hi = (
            stops[0][0] if stops[0][1] == 0 else 0,
            stops[-1][0] if stops[-1][1] == 0 else length,
        )
        strip = pg.Surface((1, hi - lo) if vertical else (hi - lo, 1), pg.SRCALPHA)
        for k in range(lo, hi):
            alpha = stops[-1][1]
            for (a, light), (b, dark) in pairwise(stops):
                if k <= b:
                    fraction = clamp((k - a) / max(1, b - a), 0, 1)
                    alpha = round(light + (dark - light) * fraction)
                    break
            strip.set_at((0, k - lo) if vertical else (k - lo, 0), (1, 3, 6, alpha))
        bounds = pg.Rect(0, lo, width, hi - lo) if vertical else pg.Rect(lo, 0, hi - lo, height)
        image = pg.transform.scale(strip, bounds.size)
        image.set_alpha(None)
        return image, bounds

    def band(self, layer: tuple[pg.Surface, pg.Rect]) -> None:
        """グラデーションを描いた領域だけをGPUへ転送する。"""
        image, area = layer
        self.surface.blit(image, area)
        self.panels.append(area)

    def face(self, style: str, size: float) -> pg.font.Font:
        """和文はゴシック体、飛行計器には桁の揃う欧文書体を使う。"""
        key = (style, size)
        if key not in self.faces:
            names = {
                "title": "YuGothB.ttc",
                "jp": "meiryo.ttc",
                "strong": "meiryob.ttc",
                "latin": "arial.ttf",
                "label": "arialbd.ttf",
                "display": "bahnschrift.ttf",
                "clock": "segoeui.ttf",
                "mono": "consola.ttf",
            }
            path = self.font_dir / names[style]
            if path.is_file():
                face = pg.font.Font(str(path), max(1, self.px(size)))
            else:
                face = pg.font.SysFont(
                    ["Noto Sans CJK JP", "Yu Gothic", "MS Gothic", "Arial"],
                    max(1, self.px(size)),
                    bold=style in ("title", "strong", "label"),
                )
            self.faces[key] = face
        return self.faces[key]

    def stamp(
        self, text: str, size: float, style: str = "jp", color: tuple = WHITE, spacing: float = 0
    ) -> pg.Surface:
        """ラベルは字間を調節する。数値は同じ基準線に固定して上下の揺れを防ぐ。"""
        key = (text, size, style, color, spacing)
        if key in self.glyph:
            return self.glyph[key]
        face = self.face(style, size)
        if spacing:
            marks = [face.render(c, True, color) for c in text]
            gap = self.px(spacing)
            width = sum(m.get_width() for m in marks) + gap * (len(marks) - 1)
            image = pg.Surface((max(1, width), face.get_height() + self.px(4)), pg.SRCALPHA)
            x = 0
            for mark in marks:
                image.blit(mark, (x, 0))
                x += mark.get_width() + gap
        else:
            image = face.render(text, True, color)
        rect = image.get_bounding_rect()
        if rect.width and rect.height:
            if style in ("display", "clock", "mono") and text[0:1].isdigit():
                ref = face.metrics("0")[0]
                if ref:
                    # 数字と一緒に描くカンマや単位の下端も残す。
                    rect = rect.union(
                        pg.Rect(
                            rect.x, face.get_ascent() - ref[3], rect.width, ref[3] - ref[2] + 1
                        )
                    ).clip(image.get_rect())
            image = image.subsurface(rect).copy()
        if len(self.glyph) > 780:
            self.glyph.clear()
        self.glyph[key] = image
        return image

    def label(
        self,
        text: str,
        x: float,
        y: float,
        size: float = 15,
        style: str = "jp",
        color: tuple = WHITE,
        align: str = "midleft",
        spacing: float = 0,
    ) -> pg.Rect:
        """指定位置に字面の中心を合わせて配置する。"""
        art = self.stamp(text, size, style, color, spacing)
        rect = art.get_rect(**{align: self.point(x, y)})
        return self.surface.blit(art, rect)

    def rule(self, x: float, y: float, end: float, tone: tuple = (156, 162, 168)) -> None:
        """細い水平線で情報を区切る。"""
        pg.draw.line(
            self.surface, tone, self.point(x, y), self.point(end, y), max(1, self.px(0.64))
        )

    def stroke(
        self,
        pts: list[tuple[float, float]],
        color: tuple = WHITE,
        weight: float = 1.1,
        closed: bool = False,
    ) -> None:
        """細い線にアンチエイリアスをかける。"""
        xy = [self.point(x, y) for x, y in pts]
        width = self.px(weight)
        if width > 1:
            pg.draw.lines(self.surface, color, closed, xy, width)
        pg.draw.aalines(self.surface, color, closed, xy)

    def circle(self, x: float, y: float, r: float, tone: tuple = WHITE, line: float = 0) -> None:
        """円・目盛り・状態点を同じ縮尺で描く。"""
        pg.draw.circle(
            self.surface,
            tone,
            self.point(x, y),
            max(1, self.px(r)),
            max(1, self.px(line)) if line else 0,
        )

    def arrow(
        self, x: float, y: float, sign: int = 1, color: tuple = WHITE, length: float = 20
    ) -> None:
        """操作の向きを示す矢印。"""
        self.line(color, (x - length * sign, y), (x, y), 1.3)
        self.stroke([(x - sign * 6, y - 6), (x, y), (x - sign * 6, y + 6)], color, 1.3)

    def make_title(self) -> pg.Surface:
        """上段は角を切り落としたカナ、下段は太めの和文。両段に同じ前傾を付ける。"""
        scale = 4
        plate = pg.Surface((351 * scale, 181 * scale), pg.SRCALPHA)

        def cut(*pts: tuple[float, float], tone: tuple = WHITE) -> None:
            """輪郭を高解像度で切り出して、縮小時に斜線を滑らかにする。"""
            pg.draw.polygon(plate, tone, [(round(x * scale), round(y * scale)) for x, y in pts])

        cut((0, 6), (83, 6), (83, 76), (77, 82), (64, 82), (64, 77), (19, 77), (19, 82), (0, 82))
        cut((19, 23), (64, 23), (64, 60), (19, 60), tone=(0, 0, 0, 0))
        cut(
            (110, 1),
            (131, 1),
            (127, 16),
            (181, 16),
            (181, 33),
            (166, 33),
            (164, 44),
            (160, 56),
            (154, 66),
            (147, 73),
            (137, 79),
            (123, 84),
            (104, 84),
            (105, 78),
            (119, 70),
            (129, 63),
            (136, 55),
            (141, 46),
            (144, 33),
            (119, 33),
            (112, 41),
            (104, 46),
            (91, 50),
            (91, 35),
            (99, 27),
            (105, 17),
        )
        cut((191, 20), (207, 20), (217, 47), (199, 47))
        cut((214, 16), (231, 16), (240, 43), (222, 43))
        cut(
            (247, 19),
            (266, 19),
            (264, 36),
            (260, 50),
            (253, 63),
            (244, 72),
            (231, 79),
            (214, 84),
            (193, 84),
            (194, 76),
            (211, 69),
            (226, 61),
            (235, 52),
            (241, 41),
        )
        cut(
            (278, 1),
            (299, 1),
            (299, 25),
            (348, 41),
            (348, 62),
            (299, 45),
            (299, 77),
            (292, 84),
            (278, 84),
        )
        lower = self.stamp("箸つかみ", 180, "strong", WHITE, 2)
        art = pg.transform.smoothscale(lower, (345 * scale, 82 * scale))
        for dx, dy in ((0, 0), (4, 0), (2, 3), (2, -2)):
            plate.blit(art, (dx, 96 * scale + dy))
        tilted = pg.Surface((391 * scale, 181 * scale), pg.SRCALPHA)
        for y in range(plate.get_height()):
            tilted.blit(
                plate, (round((plate.get_height() - y) * 0.195), y), (0, y, plate.get_width(), 1)
            )
        mark = pg.transform.rotate(tilted, 3.5)
        word = mark.subsurface(mark.get_bounding_rect())
        return pg.transform.smoothscale(word, (self.px(361), self.px(188)))

    def tool_command(self, event: pg.event.Event, w: World) -> int | Quality:
        """画質は表示中の「高」「軽」をクリックして直接選ぶ。"""
        if event.type == pg.KEYDOWN:
            self.hover = 0
            return event.key if event.key in (pg.K_m, pg.K_F11) else 0
        if event.type in (pg.WINDOWLEAVE, pg.WINDOWFOCUSLOST):
            self.hover = 0
        if event.type in (pg.MOUSEMOTION, pg.MOUSEBUTTONDOWN):
            self.hover = 0
            if w.phase == Phase.READY or w.paused or result_visible(w):
                for key, x in self.TOOLS:
                    if self.box((x - 22, 24, 44, 44)).collidepoint(event.pos):
                        self.hover = key
                        if event.type == pg.MOUSEBUTTONDOWN and event.button == 1:
                            return key
                        break
        return 0

    def tools(self) -> None:
        """現在の画質に下線を引き、消音と全画面のボタンを並べる。"""
        self.label("画質", 810, 46, 13, "jp", SILVER, "midright")
        self.line((170, 185, 201, 120), (919, 36), (919, 56))
        for key, x in self.TOOLS:
            y = 46
            active = self.hover == key
            if active:
                self.rect(WHITE, (x - 19, y - 19, 38, 38))
            color = JET_BLACK if active else WHITE
            if isinstance(key, Quality):
                if key is self.quality:
                    self.line(EMBER, (x - 10, 60), (x + 10, 60), 2)
                elif not active:
                    color = SILVER
                self.label(key.value, x, y, 15, "strong", color, "center")
                continue
            if key == pg.K_m:
                self.stroke(
                    [
                        (x - 11, y - 3),
                        (x - 7, y - 3),
                        (x - 2, y - 8),
                        (x - 2, y + 8),
                        (x - 7, y + 3),
                        (x - 11, y + 3),
                    ],
                    color,
                    1.5,
                    True,
                )
                if self.silent:
                    self.stroke([(x + 3, y - 3), (x + 10, y + 4)], color, 1.7)
                    self.stroke([(x + 10, y - 3), (x + 3, y + 4)], color, 1.7)
                else:
                    for rad in (5.0, 9.0):
                        self.stroke(
                            [
                                (x - 1 + rad * math.cos(i * 0.11), y + rad * math.sin(i * 0.11))
                                for i in range(-7, 8)
                            ],
                            color,
                            1.4,
                        )
            else:
                for i in (-1, 1):
                    for j in (-1, 1):
                        a = 3.0 if self.fullscreen else 9.0
                        b = 12.0 - a
                        self.stroke(
                            [
                                (x + i * b, y + j * a),
                                (x + i * a, y + j * a),
                                (x + i * a, y + j * b),
                            ],
                            color,
                            1.6,
                        )
        if self.hover in (pg.K_m, pg.K_F11):
            desc = (
                ("音を出す" if self.silent else "消音")
                if self.hover == pg.K_m
                else ("全画面を解除" if self.fullscreen else "全画面")
            )
            self.label(desc, 1012, 84, 13, "strong", WHITE, "midright")

    def pointer(self, x: float, y: float) -> None:
        """選択している行の左に、噴射中の小さな機体を置く。"""
        pts = [
            (x - 3, y - 4),
            (x + 7, y - 4),
            (x + 16, y),
            (x + 7, y + 4),
            (x - 3, y + 4),
            (x, y),
        ]
        pg.draw.polygon(self.surface, EMBER, [self.point(a, b) for a, b in pts])
        self.stroke([(x - 13, y - 1.8), (x - 6, y - 1.8)], EMBER, 1.5)
        self.stroke([(x - 17, y + 1.8), (x - 6, y + 1.8)], EMBER, 1.5)

    def options(self, items: tuple[MenuItem, ...]) -> None:
        """同じ選択印をすべての画面で使い、メニューの文字位置は固定する。"""
        home = items is HOME_ITEMS
        for i, item in enumerate(items):
            active = i == self.nav.focus
            x, y, _, h = item.bounds
            cy = y + h * 0.5
            if active:
                self.pointer(x + 18, cy)
            size = 21 if home else (15 if items is RESULT_ITEMS else 18)
            self.label(
                item.label,
                x + 48,
                cy,
                size,
                "strong",
                WHITE if active else SILVER,
                spacing=1.05 if home else 0.4,
            )

    def home(self, w: World) -> None:
        """太陽と機体の間の余白を残し、タイトルと三つの選択肢だけを置く。"""
        self.band(self.cover)
        self.surface.blit(self.title_image, self.point(53, 120))
        self.options(HOME_ITEMS)
        if w.course.best:
            self.label(f"最高得点    {w.course.best:,}", 104, 569, 14, "strong", SMOKE_WHITE)

    def guide_sketch(self, section: int, t: float, y: int) -> None:
        """白線で回避、短い噴射、アームへの進入を実演する。"""
        x = 108
        slide = (t % 3.0) / 3.0
        cx = x + round(18 * math.sin(math.pi * slide) ** 2) if section == 0 else x
        cy = y - 6 if section == 1 else y - 2
        if section == 2:
            cy += round(16 * smooth(slide / 0.74)) - 10
        # 簡略化したブースターの側面
        self.rect(WHITE, (cx - 4, cy - 14, 8, 29), 1.35)
        self.line(WHITE, (cx - 7, cy - 12), (cx + 7, cy - 12), 1.5)
        self.line(SILVER, (cx - 3, cy + 8), (cx + 3, cy + 8), 1.3)
        if section == 0:
            self.arrow(x + 29, y - 23, 1, WHITE, 27)
            ox = x + 29 - 61 * slide
            oy = y + 32 - 55 * slide
            pg.draw.ellipse(
                self.surface, SILVER, self.box((ox - 5, oy - 5, 10, 9)), max(1, self.px(1))
            )
            pg.draw.ellipse(self.surface, WHITE, self.box((ox - 11, oy - 2, 22, 5)))
        elif section == 1:
            for j in (-1, 0, 1):
                height = 5 + round(
                    (20 if not j else 12) * max(0.0, math.sin(2 * math.tau * slide))
                )
                self.line(CAUTION, (cx + j * 2, cy + 18), (cx + j * 4, cy + 18 + height), 1.6)
            self.stroke([(x - 20, y - 20), (x - 30, y - 20), (x - 30, y - 10)])
            self.stroke([(x + 20, y - 20), (x + 30, y - 20), (x + 30, y - 10)])
        else:
            gap = 21 - 12 * smooth((slide - 0.62) / 0.24)
            for side in (-1, 1):
                px = x + side * gap
                self.stroke([(x + side * 36, y + 9), (px, y + 9), (px, y - 1)], WHITE, 2)
                self.line(SILVER, (x + side * 36, y + 15), (px + side * 6, y + 15), 1)
            self.line(WHITE, (x, y - 33), (x, y - 26))
            self.stroke([(x - 4, y - 30), (x, y - 26), (x + 4, y - 30)])

    def guide(self, t: float) -> None:
        """操作の順番を三つの図で示す。"""
        self.band(self.manual)
        self.label("遊び方", 64, 90, 36, "title", spacing=1.0)
        self.label(
            "発射台で Space を押すと発射します。分離後は機体をアームに戻します。",
            65,
            134,
            16,
            "jp",
            SMOKE_WHITE,
        )
        rows = (
            (
                "障害物をかわす",
                "← → または A・D で移動。横から飛んでくる物体を避けます。",
                "緑の十字が付いた気球は機体で取れます。",
            ),
            (
                "逆噴射で撃破",
                "機体の下に障害物が来たら、Space を短く押して炎を当てます。",
                "燃料を使い切ると噴射できません。最後の減速にも残しましょう。",
            ),
            (
                "アームに合わせて減速",
                f"矢印キーか WASD で地上 {-GROUND_HEIGHT:g} m のアームに合わせ、Space で減速します。",
                "横滑りを抑え、アームの中央でゆっくり下降しましょう。",
            ),
        )
        for i, (title, body, detail) in enumerate(rows):
            y = 213 + i * 101
            self.rule(65, y - 48, 670, (151, 157, 164, 145))
            self.guide_sketch(i, t, y)
            self.label(title, 175, y - 25, 18, "strong", WHITE, spacing=0.4)
            self.label(body, 175, y + 4, 14, "jp", SMOKE_WHITE)
            self.label(detail, 175, y + 25, 14, "jp", SILVER)
        self.options(GUIDE_ITEMS)
        self.label(
            "P   一時停止       R   降下から再挑戦       M   消音       F11   全画面",
            65,
            592,
            13,
            "jp",
            SILVER,
        )

    def paused(self, w: World) -> None:
        """停止中は背景を暗くし、再開にフォーカスを置く。"""
        self.surface.fill((1, 3, 5, 195))
        self.label("一時停止", 540, 192, 39, "title", WHITE, "center", 2.0)
        self.label(self.time_text(w), 540, 232, 15, "display", SILVER, "center", 1.7)
        self.options(self.nav.items(w))

    @staticmethod
    def time_text(w: World) -> str:
        """発射前は負のカウント、それ以降はゲーム内の経過秒を表示する。"""
        if w.phase == Phase.PAD:
            return "T-00:00:00"
        prep = w.phase == Phase.COUNTDOWN
        seconds = (
            max(1, 3 - int(w.elapsed / COUNTDOWN_BEAT))
            if prep
            else int(max(0, w.time - w.liftoff_time) + 0.00001)
        )
        return f"T{'-' if prep else '+'}{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"

    def reading(self, x: float, name: str, value: str, unit: str) -> None:
        """単位を数値の右下に揃えて、読み上げる順に並べる。"""
        self.label(name, x, 550, 13, "strong", SMOKE_WHITE, spacing=1.0)
        number = self.label(value, x - 1, 589, 34, "display")
        suffix = self.stamp(unit, 15, "display", SMOKE_WHITE)
        self.surface.blit(
            suffix,
            suffix.get_rect(bottomleft=(number.right + self.px(7), number.bottom - self.px(1))),
        )

    def systems(self, w: World) -> None:
        """燃料は連続量。耐久度は被弾一回で失った区間を短く赤く残す。"""
        r = w.rocket
        color = (
            DANGER if r.fuel <= CRITICAL_FUEL else CAUTION if r.fuel <= LANDING_RESERVE else WHITE
        )
        durability = r.durability
        hp = DANGER if durability <= 25 else CAUTION if durability <= 50 else WHITE
        age = w.time - w.damage.struck_at
        flash = w.damage.lost > 0 and 0 <= age < 0.59
        x, end = 769, 1041
        self.label("燃料", x, 557, 14, "strong", SMOKE_WHITE, spacing=1.1)
        self.label(r.fuel_text, end, 557, 21, "display", color, "midright")
        self.label("耐久度", x, 595, 14, "strong", DANGER if flash else SMOKE_WHITE, spacing=1.1)
        self.label(str(durability), end, 595, 21, "display", hp, "midright")
        self.rect((184, 197, 208, 104), (834, 555, 129, 4))
        if r.fuel > 0:
            self.rect(color, (834, 555, max(1.0, 129 * r.fuel / 100.0), 4))
        for i in range(20):
            value = i * 5
            lost = flash and durability <= value < durability + w.damage.lost
            tone = hp if value < durability else DANGER if lost else (184, 197, 208, 104)
            self.rect(tone, (834 + 6.5 * i, 592, 5, 6))

    def telemetry(self, w: World) -> None:
        """左右の計器は同じ位置に固定し、中央の表示を飛行段階に合わせる。"""
        self.band(self.horizon)
        r = w.rocket
        landing = w.phase in (Phase.RETURN, Phase.DESCENT)
        w.instruments.draw_flight_instruments(w, self)
        self.systems(w)
        if w.phase == Phase.PAD:
            # 飛行時計の位置を発射操作に使い、機体と発射台を見渡せるようにする。
            _, y, _, height = IGNITE.bounds
            color = WHITE if self.nav.pointing else EMBER
            self.callout("SPACE", IGNITE.label, color, y=y + height / 2)
            return
        if landing:
            if r.fuel <= 0:
                self.label("燃料切れ", 540, 565, 18, "strong", DANGER, "center", 1.0)
                self.label("エンジン停止", 540, 596, 14, "jp", WHITE, "center")
            else:
                self.flight_status(w)
            return
        if w.phase == Phase.COUNTDOWN:
            status = "発射まで"
        elif w.phase == Phase.ASCENT:
            status = "上昇中" if w.flight_time < ASCENT_BURN_TIME else "慣性上昇"
        else:
            status = "上段分離"
        self.label(status, 540, 550, 14, "strong", SMOKE_WHITE, "center", 1.45)
        self.label(self.time_text(w), 540, 589, 26, "display", WHITE, "center", 1.1)

    def callout(self, key: str, text: str, tone: tuple = WHITE, *, y: float = 578) -> None:
        """押すキーだけを反転し、機体の正面に帯を置かずに操作の瞬間を示す。"""
        key_img = self.stamp(key, 14, "label" if key.isascii() else "strong", JET_BLACK, 0.5)
        message = self.stamp(text, 16, "strong", WHITE, 0.6)
        kw = key_img.get_width() + self.px(19)
        gap = self.px(14)
        width = kw + gap + message.get_width()
        cx, cy = self.point(540, y)
        tab = pg.Rect(cx - width // 2, cy - self.px(14), kw, self.px(28))
        pg.draw.rect(self.surface, tone, tab, border_radius=self.px(3))
        self.surface.blit(key_img, key_img.get_rect(center=tab.center))
        self.surface.blit(message, message.get_rect(midleft=(tab.right + gap, cy)))

    def score(self, w: World, c: SkyCourse) -> None:
        """左上に得点とコンボを表示し、直前の回避・撃破・損傷を短く添える。"""
        self.band(self.ceiling)
        self.label("得点", 39, 43, 14, "strong", SMOKE_WHITE, spacing=1.0)
        n = self.label(f"{c.score:,}", 86, 42, 26, "display")
        if c.combo >= 2:
            self.label(
                f"{c.combo} 連続",
                (n.right - self.left) / self.scale + 19,
                43,
                14,
                "strong",
                CAUTION,
            )
        age = w.time - c.stamp
        repair_age = w.time - c.repaired_at
        if 0 <= repair_age < 1.15 and c.hit < c.repaired_at:
            notice = f"気球　耐久度 +{c.restored}" if c.restored else "気球　耐久度は満タン"
            self.label(notice, 39, 82 - 6 * smooth(repair_age / 1.15), 15, "strong", CONFIRM)
        elif c.label and 0 <= age < 0.85:
            tone = {"撃破": CAUTION, "極限回避": CONFIRM, "接触": DANGER}.get(c.label, WHITE)
            note = f"{c.label}  +{c.reward:,}" if c.reward else w.damage.notice
            self.label(note, 39, 82 - 6 * smooth(age / 0.85), 15, "strong", tone)

    def flight_status(self, w: World) -> None:
        """降下から回収直前まで、時刻と現在の飛行状態を表示する。"""
        status = "逆噴射中" if w.thrusting else "降下中"
        if w.missed:
            status = "アーム通過"
        self.label(
            status,
            540,
            558,
            14,
            "strong",
            CAUTION if w.thrusting else SMOKE_WHITE,
            "center",
            1.45,
        )
        self.label(self.time_text(w), 540, 592, 22, "display", WHITE, "center", 1.05)

    def falling(self, w: World) -> None:
        """空中分解後は追尾中のエンジン部の実測値を表示する。"""
        self.band(self.horizon)
        a = w.damage.air
        if a is None:
            return
        core = a.core
        height = max(0.0, core.pos.y / UNIT - GROUND_HEIGHT)
        velocity = core.speed.y / UNIT
        name = "降下" if velocity <= 0 else "上昇"
        self.label("空中分解", 39, 560, 26, "title", WHITE, spacing=1.2)
        hit = w.damage
        if hit.cause and w.elapsed < 2.5:
            text = f"{hit.cause}に接触　耐久度 {hit.lost} → 0"
        else:
            text = f"エンジン部　 高度 {height:,.0f} m　 {name}速度 {abs(velocity):.0f} m/s"
        self.label(text, 40, 599, 14, "strong", SMOKE_WHITE)
        x, y, _, h = FAILED_RETRY.bounds
        cy = y + h / 2
        hover = self.nav.pointing
        self.rect(EMBER if hover else WHITE, (x + 15, cy - 13, 26, 26))
        self.label("R", x + 28, cy, 15, "label", JET_BLACK, "center")
        self.label(
            FAILED_RETRY.label, x + 55, cy, 16, "strong", EMBER if hover else WHITE, spacing=0.25
        )

    def result_backdrop(self, w: World) -> None:
        """アームを通過した失敗に限り、超過した値を強調して結果画面に添える。"""
        if not w.missed or w.arm_pass is None or w.missed == "簡易回収の範囲外":
            self.band(self.results)
            return
        self.band(self.missed_band)
        self.label("アーム通過時", 40, 422, 16, "strong")
        self.label("実測値  /  上限", 40, 447, 13, "jp", SILVER)
        for i, (label, actual, limit, unit) in enumerate(w.arm_pass.readings()):
            x = 240 + 205 * i
            over = actual > limit
            text = f"{actual:.2f}"
            if over and float(text) <= limit:
                text = f">{limit:g}"
            self.label(label, x, 418, 13, "strong", SMOKE_WHITE, spacing=1)
            value = self.label(text, x, 445, 23, "display", DANGER if over else WHITE)
            suffix = (value.right - self.left) / self.scale + 7
            self.label(f"/ {limit:g} {unit}", suffix, 447, 15, "display", SILVER)
        self.rule(40, 468, 1040, (180, 194, 208, 105))

    def report(self, w: World, c: SkyCourse) -> None:
        """結果を一段にまとめ、回収した機体と崩れ落ちる塔の前を空ける。"""
        self.result_backdrop(w)
        ok = w.phase == Phase.CAPTURED
        air = w.damage.air
        if ok:
            title = "完全制覇" if c.total == TOTAL_FLYBYS == c.cleared else "回収成功"
            detail = f"回収ボーナス  +{c.catch_bonus:,}" if c.catch_bonus else "アーム固定完了"
            speed = f"回収速度   {w.catch_speed:.1f} m/s"
        else:
            title = "空中分解" if air else "回収失敗"
            detail = f"分解高度   {air.altitude:,.0f} m" if air else w.result
            speed = f"衝突速度   {w.damage.speed:,.0f} m/s"
        self.label(title, 38, 508, 32, "title", WHITE, spacing=1.1)
        self.label(detail, 40, 558, 15, "strong", CONFIRM if ok else DANGER)
        self.label(speed, 40, 593, 14, "jp", SMOKE_WHITE)
        self.label("得点", 301, 498, 14, "strong", SMOKE_WHITE, spacing=1.0)
        self.label(f"{c.score:,}", 299, 544, 39, "display")
        self.label(f"最高得点   {max(c.best, c.score):,}", 301, 593, 14, "jp", SMOKE_WHITE)
        rows = (
            ("突破", f"{c.cleared} / {c.total}"),
            ("回避", c.dodged),
            ("撃破", c.destroyed),
            ("接触 / 被弾", f"{c.results.count('接触')} / {c.damage_count}"),
            ("最大コンボ", c.longest),
            ("極限回避", c.results.count("極限回避")),
            ("残り燃料", w.rocket.fuel_text),
            ("耐久度", w.rocket.durability),
        )
        for i, (name, value) in enumerate(rows):
            x = 469 + 166 * (i // 4)
            y = 497 + 33 * (i % 4)
            self.label(name, x, y, 14, "jp", SMOKE_WHITE)
            tone = DANGER if i == 7 and w.rocket.durability <= 25 else WHITE
            self.label(str(value), x + 130, y, 17, "display", tone, "midright")
        self.line((157, 167, 178, 161), (798, 486), (798, 606))
        self.options(RESULT_ITEMS)
        self.band(self.ceiling)
        self.tools()

    def render(self, world: World, camera: Camera, muted: bool) -> pg.Surface:
        """従来版でも通常プレイと同じ飛行計器を表示する。"""
        self.surface.fill((0, 0, 0, 0))
        self.panels.clear()
        phase = world.phase
        if world.paused:
            self.surface.fill((1, 3, 6, 184))
            self.label("一時停止", 540, 266, 38, "title", WHITE, "center")
            self.label(
                "P   再開　　 R   ホーム　　 ESC   終了", 540, 337, 16, "jp", WHITE, "center"
            )
        elif phase == Phase.READY:
            self.band(self.cover)
            self.surface.blit(self.title_image, self.point(64, 155))
            self.label("ENTER    発射台へ", 66, 390, 18, "strong")
            self.label("T    手動回収", 66, 435, 15, "jp", SMOKE_WHITE)
            self.label("WASD で移動　　Space で逆噴射", 65, 559, 15)
        elif phase in RESULTS:
            if world.elapsed > 1.2:
                self.result_backdrop(world)
                ok = phase == Phase.CAPTURED
                title = "回収成功" if ok else "回収失敗"
                detail = (
                    f"降下速度  {world.catch_speed:.1f} m/s　ずれ  {world.catch_offset:.1f} m　燃料  {world.rocket.fuel_text}　耐久度  {world.rocket.durability}"
                    if ok
                    else f"{world.result}　　衝突前の耐久度  {world.rocket.durability}"
                )
                self.label(title, 60, 491, 34, "title")
                self.label(detail, 62, 544, 17, "strong", WHITE if ok else DANGER)
                self.label(
                    "ENTER   再挑戦　　 R   ホーム　　 T   手動回収", 62, 598, 14, "jp", SILVER
                )
        else:
            if phase == Phase.BREAKUP:
                self.band(self.horizon)
                self.label("空中分解", 39, 575, 28, "title")
            else:
                self.telemetry(world)
            if phase not in PRELAUNCH:
                self.band(self.ceiling)
                self.label("消音中" if muted else "音声 ON", 42, 42, 13, "strong")
            if phase in (Phase.DESCENT, Phase.RETURN) and world.damage.notice_until > world.time:
                self.alert(world.damage.notice, DANGER)
            if world.rocket.broken:
                self.callout("R", "ホームに戻る", DANGER)
        return self.surface

    def display(self, w: World) -> pg.Surface:
        """飛行中は画面の中央を空け、計器と得点を表示する。"""
        for region in self.panels:
            self.surface.fill((0, 0, 0, 0), region)
        self.panels.clear()
        c = w.course
        if w.phase == Phase.READY or w.paused:
            if w.paused:
                self.paused(w)
            elif self.nav.guide:
                self.guide(w.time)
            else:
                self.home(w)
            self.tools()
            self.panels = [self.surface.get_rect()]
        elif w.phase in RESULTS:
            if result_visible(w):
                self.report(w, c)
        elif w.phase == Phase.BREAKUP:
            self.falling(w)
        else:
            self.telemetry(w)
            if w.phase in (Phase.RETURN, Phase.DESCENT):
                self.score(w, c)
        if self.sound_message and pg.time.get_ticks() < self.sound_until:
            self.rect((2, 5, 8, 233), (456, 110, 168, 37))
            self.label(self.sound_message, 540, 128, 14, "strong", WHITE, "center")
            self.panels = [self.surface.get_rect()]
        if w.time < self.nav.fade_until:
            self.shutter.fill(
                (0, 0, 0, round(236 * smooth((self.nav.fade_until - w.time) / 0.27)))
            )
            self.surface.blit(self.shutter, (0, 0))
            self.panels = [self.surface.get_rect()]
        return self.surface


# endregion


# region 画面の初期化とキー入力


def prepare_display() -> None:
    """Windowsの拡大率による二重拡大を避け、SDLの初期化前に実ピクセルを選ぶ。"""
    if sys.platform == "win32":
        user32 = ct.windll.user32
        try:
            user32.SetProcessDpiAwarenessContext(ct.c_void_p(-4))  # Per-Monitor V2
        except AttributeError:
            user32.SetProcessDPIAware()
    pg.display.init()


def window_size(desktop: tuple[int, int]) -> tuple[int, int]:
    """従来の縦横比を保ち、タイトルバーとタスクバー用の余白を残す。"""
    width, height = desktop
    aspect = BASE_SIZE[0] / BASE_SIZE[1]
    available = min(width * 0.96, (height - min(112, height * 0.14)) * aspect)
    target = min(available, max(SIZE[0], width * 5 / 6))
    w = max(2, 2 * round(target / 2))
    return w, max(2, 2 * round(w / aspect / 2))


def parse_resolution(text: str) -> tuple[int, int]:
    """起動オプションで指定された幅と高さをピクセル単位で返す。"""
    try:
        w, h = map(int, text.lower().replace("×", "x").split("x"))
        if 640 <= w <= 7680 and 360 <= h <= 4320:
            return w, h
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("解像度は 1920x1080 のように幅×高さで指定してください。")


def open_window(size: tuple[int, int], hidden: bool) -> None:
    """PygameでGL互換コンテキストを開く。"""
    pg.mixer.pre_init(44100, -16, 2, 512)
    pg.init()
    pg.display.gl_set_attribute(pg.GL_DEPTH_SIZE, 24)
    pg.display.gl_set_attribute(pg.GL_DOUBLEBUFFER, 1)
    flags = pg.OPENGL | pg.DOUBLEBUF | (pg.HIDDEN if hidden else 0)
    pg.display.set_caption("ロケット箸つかみ")
    try:
        pg.display.gl_set_attribute(pg.GL_MULTISAMPLEBUFFERS, 1)
        pg.display.gl_set_attribute(pg.GL_MULTISAMPLESAMPLES, 4)
        pg.display.set_mode(size, flags, vsync=int(not hidden))
    except pg.error:
        pg.display.gl_set_attribute(pg.GL_MULTISAMPLEBUFFERS, 0)
        pg.display.gl_set_attribute(pg.GL_MULTISAMPLESAMPLES, 0)
        pg.display.set_mode(size, flags)
    # 初回の地形生成とシェーダーの準備に入る前に、描画先を初期化する。
    gl_clear_color(0.018, 0.027, 0.046, 1.0)
    gl_clear(0x4000)
    pg.display.flip()
    pg.event.pump()


def controls_from_keyboard() -> Controls:
    """WASDまたは方向キーで平面移動し、Spaceで噴射する。"""
    pressed = pg.key.get_pressed()
    left = pressed[pg.K_a] or pressed[pg.K_LEFT]
    right = pressed[pg.K_d] or pressed[pg.K_RIGHT]
    forward = pressed[pg.K_w] or pressed[pg.K_UP]
    back = pressed[pg.K_s] or pressed[pg.K_DOWN]
    return Controls(int(right) - int(left), int(forward) - int(back), pressed[pg.K_SPACE])


# endregion


# region 従来の3Dモードと自動デモ


def on_key(key: int, game: Game, camera: Camera, audio: Audio) -> None:
    """開始、再試行、計器の表示、音を切り替える。"""
    phase = game.world.phase
    if key == pg.K_F1:
        camera.show_hud = not camera.show_hud
        return
    if key == pg.K_r:
        game.reset()
    elif key == pg.K_m:
        audio.muted = not audio.muted
    elif key == pg.K_p and phase in (Phase.RETURN, Phase.DESCENT):
        game.world.paused = not game.world.paused
    elif key == pg.K_t and phase in (Phase.READY, Phase.CRASH, Phase.CAPTURED):
        game.begin_descent()
    elif key == pg.K_RETURN:
        if phase == Phase.READY:
            game.begin_launch()
        elif phase == Phase.CRASH and game.world.elapsed > 0.6:
            game.begin_descent()
        elif phase == Phase.CAPTURED and game.world.elapsed > 1.45:
            game.reset(game.world.round_number + 1)
            game.begin_launch()
    elif key == pg.K_SPACE:
        if phase == Phase.READY:
            game.begin_launch()
        elif phase == Phase.PAD:
            game.ignite()


def demo_control(game: Game, camera: Camera) -> Controls:
    """動作確認時だけ、回収地点へ向けて操縦を入力する。"""
    w = game.world
    if w.phase not in (Phase.RETURN, Phase.DESCENT):
        return Controls()
    craft = w.rocket
    yaw = camera.steering_yaw(w)
    cos, sin = math.cos(yaw), math.sin(yaw)
    dx = -craft.x - craft.vx * 0.11
    dz = -craft.z - craft.vz * 0.11
    right = dx * cos - dz * sin
    forward = -dx * sin - dz * cos

    def direction(value: float) -> int:
        """中央付近ではキーを離し、離れていれば対応する方向を押す。"""
        return 1 if value > 1.45 else -1 if value < -1.45 else 0

    boost = w.phase == Phase.DESCENT and (w.thrusting or braking_margin(craft) <= 0.45)
    return Controls(direction(right), direction(forward), boost)


def run_classic(game: Game, home: HomeFlight) -> int:
    """入力と描画の間で一定間隔の物理計算を行う。--demo で一周を自動テストする。"""
    parser = argparse.ArgumentParser(description="ロケット箸つかみ　14班 ローカル統合版")
    parser.add_argument(
        "--demo", action="store_true", help="打ち上げから回収までを自動操縦で試す"
    )
    parser.add_argument(
        "--headless", action="store_true", help="ウィンドウを表示せずに描画を確認する"
    )
    parser.add_argument(
        "--capture-dir", type=Path, help="デモの各段階でスクリーンショットを保存する"
    )
    parser.add_argument("--cinema", action="store_true", help="発表用カメラで自動飛行を鑑賞する")
    args = parser.parse_args()
    if args.cinema:
        args.demo = True
    if args.headless and not args.demo:
        parser.error("--headless は --demo または --cinema と一緒に指定してください。")
    try:
        prepare_display()
        size = SIZE if args.headless else window_size(pg.display.get_desktop_sizes()[0])
        if args.cinema and not args.headless:
            size = (size[0], round(size[0] * 9 / 16))
        open_window(size, args.headless)
        # 非表示のウィンドウは垂直同期を待たず、裏画面の描画完了を確認する。
        present = bind("Finish", None) if args.headless else pg.display.flip
        scene = Scene(size, home, type(game.world))
        hud = FlightHUD(size)
        audio = Audio(args.demo)
        camera = Camera(cinema=args.cinema, show_hud=not args.cinema)
        clock = pg.time.Clock()
        accumulator = 0.0
        steps = 0
        controls = Controls()
        realtime = not args.demo or (args.cinema and not args.headless)
        screens = set()
        captured_at = {
            Phase.ASCENT: ("02_打ち上げ", 1.8),
            Phase.SEPARATION: ("03_上段分離", 1.22),
            Phase.RETURN: ("04_帰還", 2.8),
            Phase.DESCENT: ("05_降下", 4.75),
            Phase.CAPTURED: ("06_回収成功", 2.0),
            Phase.READY: ("01_起動", 0),
            Phase.CRASH: ("失敗", 0.8),
        }
        if args.capture_dir:
            args.capture_dir.mkdir(parents=True, exist_ok=True)
        while True:
            dt = clock.tick(60) / 1000 if realtime else 1 / 60
            for event in pg.event.get():
                if event.type == pg.QUIT or (
                    event.type == pg.KEYDOWN and event.key == pg.K_ESCAPE
                ):
                    return 0
                if event.type == pg.KEYDOWN and (not args.cinema or event.key == pg.K_F1):
                    on_key(event.key, game, camera, audio)
                if (
                    event.type == pg.WINDOWFOCUSLOST
                    and game.world.phase in (Phase.RETURN, Phase.DESCENT)
                    and not args.demo
                ):
                    game.world.paused = True
            if not args.demo:
                controls = controls_from_keyboard()
            accumulator += min(dt, 0.12 if args.cinema else 0.06)
            while accumulator >= STEP:
                # 描画の速さによらず、自動操縦は物理計算2回ごと（毎秒60回）に入力する。
                if args.demo and steps % 2 == 0:
                    if steps == 50:
                        game.begin_launch(automatic=True)
                    controls = demo_control(game, camera)
                game.update(STEP, controls, camera.steering_yaw(game.world))
                steps += 1
                accumulator -= STEP
            scene.draw(game.world, camera)
            if camera.show_hud or game.world.paused:
                scene.draw_hud(hud.render(game.world, camera, audio.muted))
            if (
                args.capture_dir
                and game.world.phase in captured_at
                and game.world.phase not in screens
            ):
                name, at = captured_at[game.world.phase]
                if game.world.elapsed >= at:
                    pg.image.save(gl_screenshot(size), args.capture_dir / (name + ".jpg"))
                    screens.add(game.world.phase)
                    error = gl_gl_error()
                    if error:
                        raise RuntimeError(f"OpenGL error: {error:#x}")
            audio.update(game.world)
            present()
            if (
                args.demo
                and game.world.phase in (Phase.CAPTURED, Phase.CRASH)
                and game.world.elapsed > 2.4
            ):
                w = game.world
                print(
                    f"{w.phase.name} speed={w.catch_speed:.2f} offset={w.catch_offset:.2f} fuel={w.rocket.fuel:.1f} {w.result}"
                )
                return 0 if w.phase == Phase.CAPTURED else 2
            if args.demo and steps >= 16000:
                raise RuntimeError("デモが制限時間内に終了しませんでした。")
    finally:
        pg.quit()


# endregion


# region 動作確認用の自動操縦


def flight_demo(game: SideGame) -> Controls:
    """非表示の動作確認用。人と同じ方向キーと逆噴射で回避から回収まで試す。"""
    w = game.world
    r = w.rocket
    c = w.course
    if w.phase not in (Phase.RETURN, Phase.DESCENT):
        return Controls()
    if group := c.incoming:
        if group.flights[0].meet - c.progress > 1.68:
            return Controls()
        right, forward = group.gap - r.x - 0.104 * r.vx, 0.0
    elif (w.phase == Phase.RETURN and c.index < c.total) or approach_blend(w) < 1.0:
        return Controls()
    else:
        right, forward = camera_axes(-r.x - 0.104 * r.vx, -r.z - 0.104 * r.vz, APPROACH_YAW)
    brake = w.phase == Phase.DESCENT and (w.thrusting or braking_margin(r) <= 0.48)
    return Controls(
        int(right > 0.35) - int(right < -0.35),
        int(forward > 0.35) - int(forward < -0.35),
        brake,
    )


# endregion


def run(game: SideGame, home: HomeFlight) -> int:
    """通常はホームから起動し、非表示テスト時だけ自動で一周する。"""
    from pygame._sdl2 import Window

    parser = argparse.ArgumentParser(description="ロケット箸つかみ")
    parser.add_argument(
        "--resolution",
        type=parse_resolution,
        metavar="幅x高さ",
        help="ウィンドウの解像度を指定（省略時は自動、F11 で全画面）",
    )
    parser.add_argument(
        "--headless", action="store_true", help="画面を開かずに飛行と回収の動作を確認"
    )
    args = parser.parse_args()
    try:
        prepare_display()
        desktop = pg.display.get_desktop_sizes()[0]
        size = args.resolution or window_size(desktop)
        if not args.headless and any(s > d for s, d in zip(size, desktop)):
            parser.error(f"画面の解像度 {desktop[0]}x{desktop[1]} 以内で指定してください。")
        open_window(size, args.headless)
        # 非表示のウィンドウは垂直同期を待たず、裏画面の描画完了を確認する。
        present = bind("Finish", None) if args.headless else pg.display.flip
        window = Window.from_display_module()
        restore = None
        width, height = window.size
        size = (width, height)
        settings = PlayerSettings() if args.headless else PlayerSettings.load(settings_file())
        game.world.course.best = settings.best
        scene = Scene(size, home, type(game.world), settings.quality)
        scene.course = SideDisplay()
        if not args.headless:
            game.world.course.seed = random.getrandbits(32)
        hud, cam = FlightHUD(size), Camera(yaw=0)
        hud.quality = settings.quality
        nav = hud.nav
        audio = Audio(muted=args.headless)
        clock = pg.time.Clock()
        lag = 0.0
        steps = 0
        hand = False
        while True:
            dt = 1 / 60 if args.headless else min(0.12, clock.tick(60) * 0.001)
            for event in pg.event.get():
                if event.type == pg.QUIT:
                    return 0
                command = hud.tool_command(event, game.world)
                if args.headless:
                    if event.type == pg.KEYDOWN and event.key == pg.K_ESCAPE:
                        return 0
                elif isinstance(command, Quality):
                    if settings.quality is not command:
                        settings.quality = hud.quality = command
                        if not settings.save():
                            hud.sound_message = "設定を保存できません"
                            hud.sound_until = pg.time.get_ticks() + 1800
                elif command == pg.K_F11:
                    if restore is None:
                        restore = window.size, window.position
                        window.size = pg.display.get_desktop_sizes()[window.display_index]
                        window.set_fullscreen(desktop=True)
                    else:
                        window.set_windowed()
                        window.size, window.position = restore
                        restore = None
                elif command == pg.K_m:
                    audio.muted = not audio.muted
                    hud.sound_message = "効果音 OFF" if audio.muted else "効果音 ON"
                    if not audio.sounds:
                        hud.sound_message = "音声機器を確認"
                    hud.sound_until = pg.time.get_ticks() + 1050
                elif not nav.handle(event, game, size):
                    return 0
            if (window.size != size or settings.quality != scene.quality) and min(
                window.size
            ) > 0:
                if window.size != size:
                    size = tuple(window.size)
                    hud.resize(size)
                scene.resize(size, settings.quality)
                clock.tick()
                dt = 0.0
            hud.silent = audio.muted or not audio.sounds
            hud.fullscreen = restore is not None
            pointing = nav.pointing or bool(hud.hover)
            if hand != pointing:
                hand = pointing
                pg.mouse.set_cursor(pg.SYSTEM_CURSOR_HAND if hand else pg.SYSTEM_CURSOR_ARROW)
            keys = controls_from_keyboard()
            lag += dt
            while lag >= STEP:
                if args.headless and steps == 192:
                    game.begin_launch(automatic=True)
                controls = flight_demo(game) if args.headless else keys
                game.update(STEP, controls)
                steps += 1
                lag -= STEP
            w = game.world
            if not settings.record(w.course.best):
                hud.sound_message = "記録を保存できません"
                hud.sound_until = pg.time.get_ticks() + 1800
            audio.update(w)
            if w.phase == Phase.READY:
                scene.home_flight.track(nav.aim, dt)
            scene.draw(w, cam)
            overlay = hud.display(w)
            scene.draw_hud(overlay, hud.panels)
            present()
            if args.headless and w.phase in RESULTS and w.elapsed > 2.8:
                print(w.phase.name, w.course.score, w.course.results)
                return 0 if w.phase == Phase.CAPTURED else 1
            if args.headless and steps > 9600:
                raise RuntimeError("飛行に時間がかかりすぎています")
    finally:
        pg.quit()


# region 障害物の飛行経路・当たり判定・カメラ


@dataclass(slots=True)
class Obstacle:
    """飛行物体の航路。x と z は箸からの距離、height は箸基準の高さ（m）。"""

    kind: str
    x: float
    height: float
    z: float
    speed: float
    radius: float
    pass_time: float = 0.0
    pass_x: float = 0.0
    base_z: float = 0.0
    base_height: float = 0.0
    touching: bool = False


@dataclass
class Obstacles:
    """帰還時は高度に合わせ、手動回収では経過時間に合わせて障害物を動かす。"""

    side_view: ClassVar[bool] = False
    objects: list[Obstacle] = field(default_factory=list)
    phase: Phase = Phase.READY
    previous: tuple[float, float, float] | None = None
    warned: set[int] = field(default_factory=set)

    def view(self, w: World) -> tuple[pg.Vector3, float, float, float, float] | None:
        """従来の3Dモードではカメラを操作せず、横視点のコースだけが構図を返す。"""
        return None

    def spawn_obstacles(self, world: World) -> None:
        """段階ごとの航路を設定する。周回ごとに左右を入れ替える。"""
        self.phase = world.phase
        self.objects.clear()
        self.warned.clear()
        self.previous = None
        mirror = 1 if world.round_number % 2 else -1
        if self.phase == Phase.RETURN:
            # 高速で落下していても画面を横切る速度はほぼ一定に保つ。
            for kind, height, x, z, speed, radius in (
                ("UFO", 61_900, -31, -6, 82, 6.4),
                ("UFO", 37_100, 8, 6, -78, 6.4),
                ("UFO", 9_900, 2, -2, 70, 6.4),
                ("鳥", 880, -17, -5, -44, 4.0),
            ):
                self.objects.append(
                    Obstacle(
                        kind,
                        0,
                        height,
                        z,
                        speed * mirror,
                        radius,
                        time_at_height(height),
                        x * mirror,
                    )
                )
        elif self.phase == Phase.DESCENT:
            for kind, x, h, z, v, radius in (
                ("鳥", -68, 90, 10, 29, 3.7),
                ("アザラシ", 82, 45, -8, -22, 4.2),
                ("UFO", -98, 18, 6, 23, 5.2),
            ):
                self.objects.append(
                    Obstacle(
                        kind,
                        x * mirror,
                        h,
                        z,
                        v * mirror,
                        radius,
                        base_z=z,
                        base_height=h,
                    )
                )

    @staticmethod
    def check_obstacle_hit(
        start: tuple[float, float, float], end: tuple[float, float, float], radius: float
    ) -> bool:
        """相対位置の線分と機体の当たり判定を比較し、高速でのすり抜けを防ぐ。"""
        # ロケットはつかみ部の約18 m下まで伸びている。高さは中央から測る。
        width = radius + 2.9
        half_height = 11.5 + radius * 0.55
        x, y, z = start
        dx, dy, dz = end[0] - x, end[1] - y, end[2] - z
        x, y, z = x / width, (y + 7.6) / half_height, z / width
        dx, dy, dz = dx / width, dy / half_height, dz / width
        length_sq = dx * dx + dy * dy + dz * dz
        t = clamp(-(x * dx + y * dy + z * dz) / length_sq, 0.0, 1.0) if length_sq else 0.0
        return (x + t * dx) ** 2 + (y + t * dy) ** 2 + (z + t * dz) ** 2 <= 1.0

    @staticmethod
    def seconds_until_pass(obj: Obstacle, world: World) -> float:
        """機体と障害物が同じ高さになるまでの実時間の目安を返す。"""
        return (obj.pass_time - world.flight_time) / flight_clock_rate(obj.height)

    def update_obstacles(self, world: World, dt: float) -> tuple[Contact, ...]:
        """奥行きまで判定し、接触が始まった瞬間にだけ相手の種類を伝える。"""
        if self.phase != world.phase:
            self.spawn_obstacles(world)
        r = world.rocket
        px, ph, pz = self.previous or (r.x, r.height, r.z)
        self.previous = (r.x, r.height, r.z)
        contacts = []
        for index, obj in enumerate(self.objects):
            start = (obj.x - px, obj.height - ph, obj.z - pz)
            if world.phase == Phase.RETURN:
                remaining = self.seconds_until_pass(obj, world)
                obj.x = obj.pass_x - obj.speed * remaining
                if 0.0 < remaining < 1.95 and index not in self.warned:
                    world.sound_events.append("alert")
                    self.warned.add(index)
                if not -2.6 < remaining < 2.6:
                    obj.touching = False
                    continue
            else:
                obj.x += obj.speed * dt
                if abs(obj.x) > 102:
                    # 再出現した前後を結ぶと、画面を横断する誤判定になる。
                    obj.x = -math.copysign(101.9, obj.speed)
                    obj.touching = False
                    continue
                obj.height = obj.base_height + 2.2 * math.sin(1.7 * world.elapsed + index)
                obj.z = obj.base_z + 3.7 * math.sin(1.1 * world.elapsed + index * 2.5)
            end = (obj.x - r.x, obj.height - r.height, obj.z - r.z)
            hit = self.check_obstacle_hit(start, end, obj.radius)
            if hit and not obj.touching:
                contacts.append(Contact(obj.kind))
            obj.touching = hit
        return tuple(contacts)

    def draw_obstacles(self, world: World, scene: Scene) -> None:
        """航路に沿って飛行物体を描き、鳥の翼と円盤を動かす。"""
        for obj in self.objects:
            if world.phase == Phase.RETURN and abs(self.seconds_until_pass(obj, world)) > 2.6:
                continue
            gl_push()
            gl_translate(*scene.position(obj.x, obj.height, obj.z))
            if obj.kind == "UFO":
                gl_rotate(9 * math.sin(world.time * 2.8), 0, 0, 1)
                gl_rotate(world.time * 66, 0, 1, 0)
            else:
                gl_rotate(0 if obj.speed > 0 else 180, 0, 1, 0)
                gl_rotate(6 * math.sin(3 * world.time), 0, 0, 1)
            gl_call(scene.obstacle_models[obj.kind])
            if obj.kind == "鳥":
                for side in (-1, 1):
                    gl_push()
                    gl_scale(1, 1, side)
                    gl_rotate(30 * math.sin(world.time * 14), 1, 0, 0)
                    gl_call(scene.wing)
                    gl_pop()
            gl_pop()


# 横から入ってくる障害物。時刻は降下開始を0秒とし、座標は機体の回収ピン基準。
ENTRY_TIME = obstacle_rules.ENTRY_TIME
BODY_CENTER = (ENGINE_Y + RING_Y) * 0.5 * HULL_SCALE / UNIT


@dataclass(frozen=True, slots=True)
class Flyby:
    """左右どちらかの画面外から機体の高さを横切る、1体分の飛行計画。"""

    kind: str
    meet: float
    speed: float
    aim: float = 0.0

    @property
    def direction(self) -> int:
        """右へ飛ぶときは正、左へ飛ぶときは負。"""
        return 1 if self.speed > 0 else -1

    def pose(self, elapsed: float) -> FlybyPose:
        """遠くで進入速度を調整し、機体に近づいた後の横速度は一定にする。"""
        t = elapsed - self.meet
        if self.kind == "落雷":
            return FlybyPose(self.aim, BODY_CENTER, 0.0, 0.0)
        if self.kind == "気球":
            # 左右のゆれは1.5 m以内。回避できる隙間の中央を通る。
            return FlybyPose(
                self.aim + 1.5 * math.sin(t * 2.6),
                BODY_CENTER + 38 * t,
                4.4 * math.sin(t * 3.2),
                0.0,
            )
        start = -110 * self.direction
        lead = self.aim - ENTRY_TIME * self.speed
        approach = max(0.0, (-t - 0.70) / (ENTRY_TIME - 0.70))
        x = self.aim + t * self.speed + (start - lead) * approach**2
        y = BODY_CENTER + 21 * t + 11.1 * math.tanh(2.25 * t)
        if self.kind == "宇宙ゴミ":
            return FlybyPose(x, y + 1.35 * math.sin(3 * t), 122 * t + self.meet * 14, 0.0)
        if self.kind == "隕石":
            # 流星は機体を追い越すので、画面上を斜め下へ進む。
            return FlybyPose(x, BODY_CENTER - 36 * t, 25 + 93 * t, 0.0)
        if self.kind == "航空機":
            return FlybyPose(
                x, BODY_CENTER + 25 * t + 8 * math.tanh(2 * t), 4 + 3 * math.sin(t * 3), 0.0
            )
        if self.kind == "ドローン":
            sway = 3.7 * math.sin(t * 4.6)
            return FlybyPose(x, y + sway, -7 + 5 * math.sin(t * 5), 0.0)
        if self.kind == SPECIAL_BIRD:
            return FlybyPose(x, y + 2.6 * math.sin(t * 6), 9 * math.sin(t * 6), 0.0)
        if self.kind == "UFO":
            wave = 4.0 * t
            return FlybyPose(x, y + 1.45 * math.sin(wave), 6 * math.cos(wave) - 2, 0.0)
        if self.kind == "鳥":
            wing = elapsed * 12.7
            return FlybyPose(
                x, y + 0.89 * math.sin(wing), 4 + 3 * math.cos(wing), 36 * math.sin(wing)
            )
        # 背中のジェットで弧を描きながら横切るアザラシ。
        return FlybyPose(x, y + 3.15 * (math.cos(2.7 * t) - 1), 6 - 11 * math.sin(2.7 * t), 0.0)


# 各部が描画される位置に小さな円を重ね、機体の傾いた中心線との距離を測る。
# 各モデルの (x, y, 半径)。障害物自身のジェット、光のにじみ、羽毛の先端は除く。
HIT_PARTS = {
    "宇宙ゴミ": (
        (0, 0, 0.209),
        (-0.32, 0.015, 0.144),
        (-0.54, 0.015, 0.12),
        (0.31, 0, 0.14),
        (0.512, 0, 0.119),
    ),
    "隕石": ((0, 0, 0.355),),
    "航空機": (
        (-0.685, 0.126, 0.092),
        (-0.49, 0.033, 0.096),
        (-0.314, 0, 0.095),
        (-0.12, 0, 0.107),
        (0.064, 0.008, 0.111),
        (0.241, 0, 0.118),
        (0.43, 0.014, 0.102),
        (0.59, 0.004, 0.073),
        (-0.18, 0.186, 0.093),
        (-0.19, -0.152, 0.097),
    ),
    "ドローン": (
        (0, 0, 0.174),
        (-0.39, 0.062, 0.118),
        (0.39, 0.062, 0.118),
        (0.025, -0.177, 0.082),
    ),
    SPECIAL_BIRD: ((0, 0, 0.34), (0.02, 0.17, 0.229)),
    "気球": ((0, 0.117, 0.389), (0, -0.244, 0.17), (0, -0.487, 0.136)),
    "UFO": (
        (0, 0.089, 0.235),
        (-0.32, 0.01, 0.157),
        (0.32, 0.01, 0.157),
        (-0.558, 0, 0.105),
        (0.558, 0, 0.105),
        (-0.718, 0, 0.075),
        (0.718, 0, 0.075),
    ),
    "鳥": (
        (-0.297, 0.026, 0.086),
        (-0.11, 0, 0.122),
        (0.096, 0.02, 0.124),
        (0.284, 0.085, 0.118),
        (0.44, 0.062, 0.046),
    ),
    "アザラシ": (
        (-0.641, 0.021, 0.092),
        (-0.423, 0, 0.155),
        (-0.132, 0, 0.228),
        (0.144, 0.01, 0.215),
        (0.443, 0.098, 0.207),
        (0.62, 0.08, 0.092),
    ),
}


def flyby_contact(
    rocket: Rocket, flight: Flyby, pose: FlybyPose, plume: EnginePlume
) -> tuple[float, bool]:
    """同じ姿勢と外形から、機体までのすき間（m）と噴流に触れたかを返す。"""
    tilt = math.radians(rocket.roll)
    sin_r, cos_r = math.sin(tilt), math.cos(tilt)
    rocket_x = clamp(rocket.x, -62.0, 62.0)
    angle = math.radians(pose.bank)
    if flight.kind == "落雷":
        # 固定された放電域と、傾いた機体の中心線が占める横幅を比較する。
        a = rocket_x + ENGINE_Y * HULL_SCALE / UNIT * sin_r
        b = rocket_x + RING_Y * HULL_SCALE / UNIT * sin_r
        distance = abs(pose.x - clamp(pose.x, min(a, b), max(a, b)))
        return distance - STRIKE_RADIUS - RADIUS_M * HULL_SCALE / UNIT, False
    scale = MODEL_SIZE[flight.kind] / UNIT
    dx, dy = math.cos(angle) * scale, math.sin(angle) * scale
    radius = RADIUS_M * HULL_SCALE / UNIT
    bottom = ENGINE_Y * HULL_SCALE / UNIT + radius
    top = RING_Y * HULL_SCALE / UNIT - radius
    shapes = HIT_PARTS[flight.kind]
    if flight.kind == "鳥":
        wing = math.radians(pose.flap)
        shapes += (
            (-0.092, 0.12 * math.cos(wing) + 0.368 * math.sin(wing), 0.071),
            (-0.185, 0.12 * math.cos(wing) + 0.586 * math.sin(wing), 0.058),
        )
    best = math.inf
    in_jet = False
    for x, y, r in shapes:
        horizontal = pose.x - rocket_x + flight.direction * (dx * x - dy * y)
        vertical = pose.y + dy * x + dx * y
        # ロケットのローカル座標に戻すと、当たり判定の軸は常に縦になる。
        across = horizontal * cos_r - vertical * sin_r
        along = horizontal * sin_r + vertical * cos_r
        end = along - clamp(along, bottom, top)
        best = min(best, math.hypot(across, end) - r * scale - radius)
        in_jet = in_jet or plume.touches(across, along, r * scale)
    return best, in_jet


# 上空は宇宙ゴミと隕石、雲の周辺は航空機と落雷、海岸に近づくと生き物が増える。
# 各行は交差時刻、先頭の横速度、編隊の順。速度の符号で進入方向を表す。
WAVES: tuple[tuple[float, float, tuple[str, ...]], ...] = (
    (2.55, -22, ("UFO", "宇宙ゴミ")),
    (4.91, 24, ("宇宙ゴミ", "隕石")),
    (7.13, -25, ("隕石", "UFO", "宇宙ゴミ")),
    (9.33, -26, ("UFO", "隕石", "宇宙ゴミ")),
    (11.53, 27, ("宇宙ゴミ", "UFO", "隕石")),
    (13.61, -26, ("隕石", "宇宙ゴミ", "UFO", "隕石")),
    (15.74, 27, ("航空機", "航空機", "航空機")),
    (17.85, 26, ("鳥", "航空機", "鳥")),
    (20.00, -28, ("落雷", "ドローン", "鳥", "航空機")),
    (22.16, 31, ("ドローン", "鳥", SPECIAL_BIRD, "ドローン")),
    (24.28, -29, (SPECIAL_BIRD, "鳥", "ドローン", "アザラシ")),
    (26.38, -27, ("落雷", "アザラシ", "鳥", SPECIAL_BIRD)),
    (28.42, 31, ("アザラシ", SPECIAL_BIRD, "アザラシ", "鳥")),
)
TOTAL_FLYBYS = sum(len(kinds) for _, _, kinds in WAVES)
LANE_GAP = 34.0
ROAST_LIFETIME = 1.43


@dataclass(frozen=True, slots=True)
class BurnBurst:
    """撃破した位置を保持し、機体が横に逃げても炎と火花がその場に残るようにする。"""

    start: float
    flight: Flyby
    pose: FlybyPose
    impact: float

    @property
    def lifetime(self) -> float:
        """火花が消えても丸焼きが落ち切るまでは描画を続ける。"""
        return ROAST_LIFETIME if self.flight.kind in ROASTABLE else BURN_LIFETIME


@dataclass(slots=True)
class Formation:
    """出現時に決めた各機の航路と、接触・最接近の記録。"""

    flights: tuple[Flyby, ...]
    gap: float
    closest: list[float]
    burned: set[int] = field(default_factory=set)
    struck: bool = False
    passed: bool = False
    scored: bool = False
    balloon: Flyby | None = None
    warned: bool = False

    @classmethod
    def enter(cls, index: int, x: float, seed: int | None = None) -> Formation:
        """プレイヤーの隣を一つ空け、画面端なら中央側へ逃げられるようにする。"""
        meet, speed, kinds = WAVES[index]
        if seed is not None:
            # 編隊ごとに決定し、画質やフレーム数が変わっても航路を保つ。
            rng = random.Random((seed << 5) + index)
            speed *= rng.uniform(0.93, 1.07) * rng.choice((-1, 1))
            # 落雷の予告と回復気球は固定。隕石は逆向きに落ちるため先頭を入れ替えない。
            tail = list(kinds[1:])
            rng.shuffle(tail)
            kinds = (kinds[0], *tail)
        if abs(x) > 14:
            speed = math.copysign(speed, x)
        step = math.copysign(LANE_GAP, speed)
        # 先頭は現在地を横切る。残りは逃げ道の先と、画面内に収まる側に置く。
        offsets = [0, -2] + sorted((1, -3, 2), key=lambda n: abs(x + step * n))
        times = (0.0, 0.16, -0.12, 0.09)
        flights = []
        for i, kind in enumerate(kinds):
            lane = offsets[i]
            aim = x + lane * step
            # 前後を入れ替えながら飛来させ、逃げ道を挟む二機は違う方向から入れる。
            velocity = speed * (1.0, -0.87, 0.81, -0.94)[i]
            if kind == "航空機":
                velocity *= 1.24
            if abs(aim) > 54:
                velocity = math.copysign(abs(velocity), aim)
            flights.append(Flyby(kind, meet + times[i], velocity, aim))
        group = cls(tuple(flights), x - step, [math.inf] * len(flights))
        if index + 1 in obstacle_rules.BALLOON_WAVES:
            group.balloon = Flyby("気球", meet, 0, group.gap)
        return group


@dataclass
class SkyCourse(Obstacles):
    """編隊の軌道、物体ごとの衝突判定、噴射とカメラを計算する。"""

    side_view: ClassVar[bool] = True
    total: int = TOTAL_FLYBYS
    burn_points: ClassVar[int] = obstacle_rules.BURN_POINTS
    catch_bonus: ClassVar[int] = obstacle_rules.CATCH_BONUS

    progress: float = 0.0
    seed: int | None = None  # 自動テストのときは固定コースを使う。
    progress_rate: float = 1.0
    burn_age: float = 0.0
    bursts: list[BurnBurst] = field(default_factory=list)
    repaired_at: float = -5.0
    repair_x: float = 0
    repair_y: float = 0
    restored: int = 0
    formations: list[Formation] = field(default_factory=list)
    next_wave: int = 0
    combo: int = 0
    longest: int = 0
    score: int = 0
    best: int = 0
    damage_count: int = 0  # 耐久度を実際に失った回数。接触した物体の数とは別に集計する。
    results: list[str] = field(default_factory=list)
    reward: int = 0
    label: str = ""
    stamp: float = -5.0
    hit: float = -5.0
    last_x: float = 0.0
    last_y: float = 0.0

    @property
    def index(self) -> int:
        """すでに回避か接触が確定した数。"""
        return len(self.results)

    @property
    def destroyed(self) -> int:
        """逆噴射で撃破した数。回避には重ねて数えない。"""
        return self.results.count("撃破")

    @property
    def dodged(self) -> int:
        """噴射で倒さずに通り抜けた障害物の数。"""
        return self.results.count("回避") + self.results.count("極限回避")

    @property
    def cleared(self) -> int:
        """回避または撃破で安全に突破した数。"""
        return self.index - self.results.count("接触")

    @property
    def incoming(self) -> Formation | None:
        """今、進入中の編隊を返す。"""
        if self.formations and not self.formations[-1].scored:
            return self.formations[-1]
        return None

    def spawn_wave(self, x: float) -> None:
        """先頭の障害物が機体の高さに届く少し前に、編隊を1組ずつ出す。"""
        if self.next_wave >= len(WAVES):
            return
        meet_time = WAVES[self.next_wave][0]
        ready = obstacle_rules.should_spawn(self.progress, meet_time)
        if ready is None:
            # ①の実装前にも②の接触・回復テストができるよう、2組だけ流す。
            samples = (0.5, 3.0)
            if self.next_wave >= len(samples):
                return
            if self.next_wave == 0:
                self.total = sum(len(kinds) for _, _, kinds in WAVES[: len(samples)])
            ready = self.progress >= samples[self.next_wave]
        if ready:
            self.formations.append(Formation.enter(self.next_wave, x, self.seed))
            self.next_wave += 1

    def award(self, base: int, struck: bool) -> int:
        """接触のない編隊では撃破と回避を共通のコンボにつなげる。"""
        if not struck:
            self.combo += 1
            self.longest = max(self.combo, self.longest)
        points = obstacle_rules.combo_points(base, self.combo)
        self.score += points
        return points

    def collect_balloon(self, w: World, group: Formation, plume: EnginePlume) -> None:
        """気球は機体で取る。炎や他の障害物に反応せず、得点にも含めない。"""
        balloon = group.balloon
        if balloon is None:
            return
        pos = balloon.pose(self.progress)
        gap, _ = flyby_contact(w.rocket, balloon, pos, plume)
        if gap > 0:
            return
        group.balloon = None
        previous = w.rocket.durability
        w.rocket.durability = damage_rules.repair(previous)
        self.restored = w.rocket.durability - previous
        # 全快後にまた被弾しても、修理済みの傷が復活しないようにする。
        if w.rocket.durability == 100:
            w.damage.marks.clear()
        self.repaired_at = w.time
        self.repair_x, self.repair_y = pos.x, pos.y
        w.sound_events.append("repair")

    def score_wave(self, group: Formation, now: float) -> None:
        """撃破済みの機体を除き、残った障害物の回避と接触を記録する。"""
        group.scored = True
        near = False
        bonus = 0
        for i, gap in enumerate(group.closest):
            if i in group.burned:
                continue
            award = obstacle_rules.pass_result(gap)
            if award is None:
                self.results.append("接触" if gap <= 0 else "回避")
                continue
            result, base = award
            self.results.append(result)
            if base == 0:
                continue
            if result == "極限回避":
                near = True
            bonus += self.award(base, group.struck)
        if bonus and not group.struck:
            self.label = "極限回避" if near else "回避"
            self.reward = bonus
            self.stamp = now

    def burn(self, w: World, group: Formation, index: int, pose: FlybyPose) -> None:
        """炎に触れた1体をその場で除外し、撃破の得点と演出を一度だけ発生させる。"""
        group.burned.add(index)
        flight = group.flights[index]
        self.results.append("撃破")
        axis_x = w.rocket.x + pose.y * math.tan(math.radians(w.rocket.roll))
        impact = clamp((axis_x - pose.x) * UNIT / MODEL_SIZE[flight.kind], -0.71, 0.71)
        self.bursts.append(BurnBurst(w.time, flight, pose, impact))
        w.sound_events.append("burn")
        points = self.award(self.burn_points, group.struck)
        if self.label == "撃破" and w.time - self.stamp < 0.30:
            points += self.reward
        self.stamp = w.time
        self.label = "撃破"
        self.reward = points

    def update_obstacles(self, w: World, dt: float) -> tuple[Contact, ...]:
        """噴流と機体への接触を個別に調べる。同じ編隊からの被弾は一度だけ数える。"""
        if w.phase not in (Phase.RETURN, Phase.BREAKUP):
            return ()
        t = self.progress
        self.burn_age = self.burn_age + dt if w.thrusting else 0.0
        self.bursts = [b for b in self.bursts if w.time - b.start < b.lifetime]
        if w.rocket.broken:
            # 通過中の編隊だけ画面外まで動かす。分解後は点数も新しい編隊も増やさない。
            self.formations = [g for g in self.formations if t <= g.flights[0].meet + 2.3]
            for g in self.formations:
                if g.struck and not g.scored:
                    g.scored = True
                    self.results.append("接触")
            return ()
        firing = w.thrusting and w.throttle > 0 and w.rocket.can_fire
        plume = engine_plume(w)
        self.spawn_wave(w.rocket.x)
        while self.formations and t > self.formations[0].flights[0].meet + 2.3:
            self.formations.pop(0)
        hits = []
        for group in self.formations:
            if group.scored:
                continue
            lead = group.flights[0]
            self.collect_balloon(w, group, plume)
            if lead.kind == "落雷":
                if not group.warned and t >= lead.meet - obstacle_rules.WARNING_TIME:
                    group.warned = True
                    w.sound_events.append("alert")
                if not group.passed and t >= lead.meet:
                    group.passed = True
                    w.sound_events.append("thunder")
            elif not group.passed and t >= lead.meet - 0.08:
                group.passed = True
                if not group.struck and 0 not in group.burned:
                    w.sound_events.append("pass_r" if lead.direction > 0 else "pass_l")
            cleared = True
            for i, flight in enumerate(group.flights):
                if i in group.burned:
                    continue
                if flight.kind == "落雷":
                    if t < flight.meet:
                        cleared = False
                        continue
                    if t >= flight.meet + obstacle_rules.STRIKE_TIME:
                        continue
                pose = flight.pose(t)
                gap, in_jet = flyby_contact(w.rocket, flight, pose, plume)
                # 既に胴体へ衝突した相手を後から焼いて判定を取り消すことはできない。
                if firing and in_jet and group.closest[i] > 0 and flight.kind != "落雷":
                    self.burn(w, group, i, pose)
                    continue
                # 隕石だけは下端から抜ける。ほかは機体の上端を通り過ぎるまで待つ。
                if flight.kind == "隕石":
                    if pose.y > -35:
                        cleared = False
                elif pose.y < 9:
                    cleared = False
                group.closest[i] = min(group.closest[i], gap)
                if gap <= 0 and not group.struck:
                    group.struck = True
                    self.stamp = self.hit = w.time
                    self.last_y = clamp(
                        pose.y, ENGINE_Y * HULL_SCALE / UNIT, RING_Y * HULL_SCALE / UNIT
                    )
                    x = w.rocket.x + self.last_y * math.tan(math.radians(w.rocket.roll))
                    self.last_x = clamp(pose.x, x - 1.90, x + 1.90)
                    self.label = "接触"
                    self.combo = self.reward = 0
                    hits.append(Contact(flight.kind))
            if cleared:
                self.score_wave(group, w.time)
        return tuple(hits)

    def view(self, w: World) -> tuple[pg.Vector3, float, float, float, float]:
        """打ち上げを周回し、障害物は真横、回収は斜め上から追う。"""
        r = w.rocket
        if w.phase == Phase.BREAKUP and w.damage.air:
            return w.damage.air.view(w)
        if w.phase == Phase.READY:
            target = SceneCoordinates.vehicle_center(w)
            target.y += 0.12
            target.x -= 2.37
            return (
                target,
                math.radians(12.0),
                math.radians(27.0 + 4.0 * math.sin(w.time * 0.26)),
                17.75,
                0.0,
            )
        if w.phase in (*PRELAUNCH, Phase.ASCENT, Phase.SEPARATION):
            age = w.launch_age
            # すぐ点火した場合も、発射台の構図から飛行時の追跡へ連続して移る。
            elapsed = COUNTDOWN_SECONDS + age
            remaining = max(0.0, elapsed - (w.time - w.pad_entry))
            elapsed -= remaining * (1.0 - smooth(age / 1.15))
            # カメラを発射台の海側へ回し、九州を望む北向きで姿勢を安定させる。
            # 地球と機体で投影を共有。地球の中心や視点高度の差し替えは行わない。
            leave = smooth(elapsed / 3.7)
            coast = smooth((age - 0.65) / 5.37)
            north = smooth((age - 5.72) / 6.86)
            high = smooth((age - 6.14) / 4.82)
            split = SceneCoordinates.separation_time(w)
            separate = smooth(split / 1.99)
            initial = 36.0 + 4.0 * math.sin((w.time - elapsed) * 0.26)
            yaw = math.radians(initial * (1 - leave) + 10.0 * leave - 40.0 * coast + 35.4 * north)
            pitch = math.radians(-12.45 + 21.8 * leave + 31.85 * coast - 21.65 * high)
            distance = 14.48 - 0.98 * leave + 4.8 * coast - 2.86 * high + 2.24 * separate
            screen_right = pg.Vector3(math.cos(yaw), 0.0, -math.sin(yaw))
            off = (0.176 * north - 0.21 * separate) * distance
            target = SceneCoordinates.vehicle_center(w) - screen_right * off
            target.x -= 1.06 * (1.0 - leave)
            target.y += -0.19 - 0.41 * leave - 0.88 * coast + 0.94 * high + 1.22 * separate
            # 点火直後は側方へ流れる蒸気、離床後は柱の立ち上がりを追う。
            clear_pad = smooth((elapsed - COUNTDOWN_SECONDS + 1.42) / 1.38)
            clear_pad *= 1 - smooth((age - 2.48) / 2.56)
            dolly = smooth(age / 2.38) * (1 - smooth((age - 2.79) / 2.39))
            distance += 4.43 * clear_pad + 6.57 * dolly
            target.y -= 1.07 * clear_pad + 1.57 * dolly
            pitch += math.radians(5.47 * clear_pad + 5.1 * dolly)
            tremor = smooth(age / 0.26) * (1 - smooth((age - 0.48) / 2.67))
            target.x += tremor * (0.013 * math.sin(69 * age) + 0.008 * math.sin(41 * age))
            target.y += tremor * (0.021 * math.sin(57 * age) - 0.009 * math.sin(99 * age))
            pan = smooth(
                (w.flight_time - ASCENT_END - 11.0) / (SEPARATION_END - ASCENT_END - 11.0)
            )
            side = pg.Vector3(0, SceneCoordinates.vehicle_y(w) - 1.53, 0)
            return (
                target.lerp(side, pan),
                pitch * (1 - pan),
                yaw * (1 - pan),
                distance + (21.4 - distance) * pan,
                0.335 * pan,
            )
        # 横からの回避中は画面を固定し、最後の飛来物を抜けたら機体を追う。
        target = pg.Vector3(0, SceneCoordinates.vehicle_y(w) - 1.53, 0)
        turn = approach_blend(w)
        yaw = APPROACH_YAW * turn
        pitch, distance, shift = 0.0, 21.4, 0.335
        if turn > 0:
            # 高いときは機体を追い、地上に近づくと箸との中間へ注視点を移す。
            high = smooth(r.height / (r.height + 65.0))
            angle = math.radians(47 + 29.5 * high)
            framing = 0.18 * high
            right, forward = camera_axes(r.x * UNIT, r.z * UNIT, yaw)
            near = 1 - smooth(r.height / 480)
            follow = 1 - (1 - turn) ** 2
            across = right * (0.84 - 0.28 * near)
            ahead = forward * (0.96 - 0.32 * near)
            target.x, target.z = camera_axes(across * follow, ahead * follow, yaw)
            pitch = angle * turn
            shift += (framing - shift) * turn
            zoom = self.approach_distance(r, forward, ahead, angle, framing)
            distance += (zoom - distance) * turn
        if w.phase == Phase.CAPTURED:
            # 操作が終わって箸が機体を支えたら、結果表示の右側に機体を収める。
            close = smooth((w.elapsed - 0.17) / 2.47)
            distance += (8.92 - distance) * close
            pitch += (math.radians(8.6) - pitch) * close
            yaw += (math.radians(24.5) - yaw) * close
            target = target.lerp(pg.Vector3(-1.78, -1.57, 0.06), close)
        if w.phase == Phase.CRASH:
            # 着弾点から、倒れつつある塔と煙の両方が見える側へ滑らかに回る。
            t = w.elapsed
            hit = w.damage
            if hit.air and hit.air.arrival_pose:
                target, pitch, yaw, distance, shift = hit.air.arrival_pose
            frame = hit.frame
            strength = 0.76 * hit.severity + 0.47 * hit.fire
            cloud = hit.plume_at(t)
            reveal = smooth(t / 0.91)
            rise = smooth((t - 0.32) / 2.48)
            follow = smooth((t - 1.14) / 3.7)
            close = smooth((t - 3.64) / 5.8)
            site = bool(frame and frame.tower)
            pan = smooth(t / 1.72)
            dolly = 16.5 + strength * 4.98 + hit.fire * (12.1 + 10.25 * rise)
            distance += (dolly - distance) * reveal
            distance -= (4.0 + 21.68 * hit.fire) * close
            if site:
                distance = max(distance, (17.2 + 4.5 * hit.fire) * close)
            yaw += math.radians(
                ((-57.1 if site else 13.0) * smooth((t - 0.25) / 4.71)) + 15.0 * close
            )
            pitch += (math.radians(25.0 - 6.5 * follow + 8.0 * close) - pitch) * pan
            if site:
                # 煙の手前を回り込み、継ぎ手が折れる時だけ鉄骨に近付く。
                swing = smooth((t - 0.26) / 4.0) * (1.0 - smooth((t - 6.1) / 4.8))
                lean = smooth((t - 1.67) / 2.74) * (1.0 - smooth((t - 5.4) / 4.55))
                yaw -= math.radians(33.0) * swing
                pitch -= math.radians(3.38) * lean
                distance -= 4.13 * lean * hit.fire
            shift *= 1.0 - pan
            lift = 1.16 + (0.596 * cloud.radius + 3.23 * hit.fire * rise) * reveal
            lift -= (1.24 + 7.21 * hit.fire) * follow
            focus = hit.center + pg.Vector3(0, lift + 0.48 * hit.strike * (1.0 - follow), 0)
            if site and frame is not None:
                tip = frame.parts["bay3"].pos
                focus.x += (BASE_X - hit.center.x) * smooth((t - 0.45) / 3.2) * 0.94 + (
                    tip.x - BASE_X
                ) * 0.27 * follow
                focus.z += (-hit.center.z + 0.28 * tip.z) * follow
            target = target.lerp(focus, smooth(t / 0.9))
            shake = 0.146 * strength * math.exp(-3.15 * t)
            if frame:
                shake += 0.067 * frame.shake(t)
            target += (
                pg.Vector3(math.sin(54.3 * t), math.sin(77.8 * t), math.sin(39.0 * t)) * shake
            )
        if 0 <= w.time - self.hit < 0.25:
            amp = 0.14 * (1.0 - smooth((w.time - self.hit) / 0.25))
            target += pg.Vector3(math.sin(w.time * 107) * amp, math.cos(w.time * 88) * amp, 0)
        return target, pitch, yaw, distance, shift

    @staticmethod
    def approach_distance(
        r: Rocket, forward: float, ahead: float, angle: float, framing: float
    ) -> float:
        """機体の両端と箸を上下の計器の間に収めるためのカメラ距離を求める。"""
        sin, cos = math.sin(angle), math.cos(angle)
        distance = 11.8
        for depth, height, margin in (
            (forward - ahead, 1.90, 0.54),
            (forward - ahead, -1.90, 0.79),
            (-ahead, 1.53 - r.height * UNIT, 0.75),
        ):
            vertical = depth * sin + height * cos
            room = 0.63 - framing if vertical >= 0 else 0.63 + framing
            required = (abs(vertical) + margin) / (room * math.tan(FOV / 2))
            distance = max(distance, required - depth * cos + height * sin)
        return distance

    def draw_obstacles(self, w: World, scene: Scene) -> None:
        """横から飛ぶ物体を機体と同じ平面で描く。"""
        scene.course.draw(scene, w, self)


# endregion


# region 破片・火球・煙・発射台の損傷処理


@dataclass(frozen=True, slots=True)
class PlumeState:
    """衝突からの秒数で評価した火球半径、上昇位置、発光、地表火災、砂塵の先端。"""

    radius: float
    height: float
    heat: float
    pool: float
    front: float


# 衝突してから残骸が煙を引く時間（秒）。
TRAIL_TIME = 2.8


@dataclass
class DamageEffects:
    """衝突位置と機体の状態から、破片、煙、炎、発射台の破損を計算する。"""

    immune_until: float = 0.0
    lost: int = 0
    cause: str = ""
    struck_at: float = -3.0
    marks: list[tuple[float, float, float, float]] = field(default_factory=list)
    strike_point: pg.Vector3 = field(default_factory=pg.Vector3)
    failed_at: float = -1.0
    notice: str = ""
    notice_until: float = 0.0
    pieces: list[Wreckage] = field(default_factory=list)
    settled: bool = False
    frame: PadFailure | None = None
    air: AirBreakup | None = None
    hot_panels: list[Wreckage] = field(default_factory=list)
    trails: list[tuple[float, ...]] = field(default_factory=list)
    kinetic: float = 0.0
    severity: float = 0.0
    released: float = 0.0
    fire: float = 0.0
    speed: float = 0.0
    strike: float = 0.0
    crater: float = 0.0
    center: pg.Vector3 = field(default_factory=pg.Vector3)

    def apply_damage(self, world: World, hit: Contact) -> None:
        """一度の接触で耐久度を減らす。燃料は残し、耐久度を失った瞬間に機体を分解する。"""
        craft = world.rocket
        if not damage_rules.can_take_hit(craft.durability, world.time, self.immune_until):
            return
        self.mark_hull(world, hit)
        self.lost = damage_rules.damage_taken(craft.durability, hit.damage)
        craft.durability -= self.lost
        if world.obstacles.side_view and self.lost > 0:
            world.course.damage_count += 1
        self.immune_until = world.time + damage_rules.IMMUNITY_SECONDS
        reason = "落雷" if hit.kind == "落雷" else f"{hit.kind}に接触"
        self.notice = f"{reason}　耐久度 -{self.lost}"
        self.notice_until = world.time + damage_rules.NOTICE_SECONDS
        world.sound_events.append("hit")
        if craft.broken:
            self.break_apart(world)

    def break_apart(self, world: World) -> None:
        """分解は一度だけ。地上に届くまで地上用の火災・設備の損傷は作らない。"""
        if self.air or world.phase not in (Phase.RETURN, Phase.DESCENT):
            return
        self.failed_at = world.time
        world.set_throttle(0.0)
        world.instruments.stop_steering()
        self.air = AirBreakup(world)
        world.phase = Phase.BREAKUP
        world.elapsed = 0.0
        world.show_vehicle = False
        world.result = "空中分解"
        if world.obstacles.side_view:
            world.obstacles.update_obstacles(world, 0.0)
        world.sound_events.append("metal")

    def released_fuel(self, fill: float) -> float:
        """衝突が弱いときや、空中で機体が分解したときは地上の火球を小さくする。"""
        rupture = smooth((self.speed - 4.0) / 51.0)
        return damage_rules.released_fuel(fill, rupture, self.air is not None)

    def mark_hull(self, world: World, hit: Contact) -> None:
        """衝突した時刻と相手を記録し、外板の傷を機体座標で保存する。"""
        self.struck_at = world.time
        self.cause = hit.kind
        r = world.rocket
        c = world.obstacles
        if c.side_view:
            c = world.course
            offset = c.last_x - r.x - c.last_y * math.tan(math.radians(r.roll))
            x = clamp(offset * UNIT / HULL_SCALE, -3.52, 3.52)
            y = clamp(c.last_y * UNIT / HULL_SCALE, SKIRT_Y + 3.6, RING_Y - 1.0)
        else:
            x, y = 2.4, -35.0
        z = math.sqrt(max(0.01, RADIUS_M**2 - x * x))
        self.marks.append((x, y, z, 1.28 + 0.128 * hit.damage))
        self.marks = self.marks[-12:]
        origin = pg.Vector3(x, y, z) * HULL_SCALE
        origin.rotate_z_ip(-r.roll)
        origin.rotate_x_ip(r.pitch)
        self.strike_point = origin + pg.Vector3(r.x * UNIT, 0, r.z * UNIT)

    def spawn_explosion(self, world: World) -> None:
        """衝突速度、推進剤の残量、接触位置から初期状態を一度だけ作る。規模は演出用。"""
        world.show_vehicle = False
        r = world.rocket
        self.speed = math.hypot(r.vx, r.vy, r.vz)
        # ゲーム内の基準機体を 1 とする相対質量と運動エネルギー。
        # 実機の搭載量や被害半径を推定する係数ではない。
        fill = clamp(r.fuel / STAGING_FUEL, 0.0, 1.0)
        mass = 0.56 + 0.44 * fill
        self.kinetic = mass * (self.speed / 174.0) ** 2
        self.severity = min(1.24, math.sqrt(self.kinetic))
        self.released = self.released_fuel(fill)
        self.fire = self.released ** (1.0 / 3.0)
        self.strike = (
            0.0
            if self.air
            else max(0.0, SceneCoordinates.vehicle_y(world) + ENGINE_Y * HULL_SCALE - DECK)
        )
        self.center = pg.Vector3(r.x * UNIT, DECK, r.z * UNIT)
        self.crater = 0.10 + 1.17 * min(1.24, self.kinetic ** (1 / 3)) + 0.64 * self.fire
        rng = random.Random(314 + world.round_number)
        self.pieces.clear()
        self.settled = False
        if self.air is None:
            self.break_tank(r, rng)
        self.scatter_debris(rng)
        self.frame = PadFailure(self)
        self.trails.clear()
        self.hot_panels.clear()
        if self.fire:
            panels = (p for p in self.pieces if p.model in ("panel", "beam"))
            self.hot_panels = sorted(
                panels, key=lambda p: p.velocity.x**2 + p.velocity.z**2, reverse=True
            )[:HOT_FRAGMENTS]
            # 表面積の大きな薄板は開いた面に沿って先行する。以後は他の破片と同じ抵抗・重力を受ける。
            for index, fragment in enumerate(self.hot_panels):
                boost = 1.0 + self.fire * (0.78 + 0.66 * math.cos(index * 3.5) ** 2)
                fragment.velocity.x *= boost
                fragment.velocity.z *= boost

    @property
    def duration(self) -> float:
        """燃える気体がなければ砂塵が落ち着いた時点で計算を終える。"""
        return 24.0 if self.fire else (15.0 if self.frame and self.frame.parts else 7.5)

    def plume_at(self, t: float) -> PlumeState:
        """体積膨張・浮力と抵抗・巻き込む土の慣性をゲーム座標で解く。

        放出分を空中で急に燃える分と地上に残る分に分ける。風に運ばれる
        熱と煙は別の三次元格子で積分する。燃料がない場合も砂塵は進む。
        """
        t = max(0.0, t)
        # 地面に沿う薄い層の質量は半径の二乗に比例。運動量の減衰を積分し、
        # 進むにつれて土を巻き込み、速度が下がる先端を求める。
        impulse = math.sqrt(self.kinetic + 1.92 * self.released)
        front = (1.64**3 + 1610.0 * impulse * (-math.expm1(-0.72 * t))) ** (1.0 / 3.0) - 1.64
        if not self.released:
            return PlumeState(0.0, 0.0, 0.0, 0.0, front)
        # 燃える気体の体積から半径へ。発光後も熱い気体は慣性で上昇する。
        mix = 0.64 + 0.22 * min(1.0, self.severity)
        airborne = self.released * mix
        spread = 0.205 + 0.183 * self.fire
        growth = -math.expm1(-t / spread)
        radius = 8.31 * airborne ** (1.0 / 3.0) * growth
        heat = airborne**0.5 * (1.0 - math.exp(-t / 0.034)) * math.exp(-0.365 * t * t)
        pool = ((1.0 - mix) * self.released) ** 0.5 * math.exp(-t / 6.9)
        # 線形抵抗下で初速から終端速度に近づく上昇距離。
        terminal = 4.09 * self.fire
        lift = terminal * (t - 1.23 * (-math.expm1(-t / 1.23)))
        height = self.strike + 0.24 + 0.51 * radius + lift
        return PlumeState(radius, height, heat, pool, front)

    def break_tank(self, r: Rocket, rng: random.Random) -> None:
        """下端から順に胴体が座屈し、接触時の横速度を引き継いだ外板が倒れる。"""
        body = (RING_Y - ENGINE_Y) * HULL_SCALE
        kinetic = self.severity
        radius = RADIUS_M * HULL_SCALE
        lean = math.atan2(r.vz, r.vx) if math.hypot(r.vx, r.vz) > 0.8 else 0.24
        collapse = clamp(body / max(0.4, -r.vy * UNIT), 0.15, 1.05)
        drift = pg.Vector3(r.vx, 0, r.vz) * UNIT
        # 三つの長い区間と、上下にちぎれる短い区間。上下端にエンジンとフィンが残る。
        for i, (low, high) in enumerate(pairwise((0.0, 0.126, 0.336, 0.459, 0.687, 0.81, 1.0))):
            model = "motor" if i == 0 else "cap" if i == 5 else "tank"
            angle = lean + (i * 2.4 + rng.uniform(-0.41, 0.41)) * (0.22 + 0.77 * kinetic)
            axis = pg.Vector3(math.cos(angle), 0, math.sin(angle))
            h = (high - low) * body
            start = self.center + pg.Vector3(0, self.strike + (high + low) * 0.5 * body, 0)
            strength = 0.25 + kinetic * rng.uniform(0.56, 1.18) + self.fire * 1.48
            v = drift * (0.46 + 0.27 * low) + axis * strength
            v.y = (
                -max(0.33, body * (0.18 + 0.82 * low) / (collapse + 0.17)) + (1 - low) * self.fire
            )
            self.pieces.append(
                Wreckage(
                    model,
                    start,
                    v,
                    (radius, h, radius),
                    -math.degrees(angle),
                    0,
                    (41 + 97 * kinetic + 110 * self.fire) * (0.83 + low),
                    rng.uniform(-54, 54),
                    0.0,
                    DECK + 0.013,
                )
            )

    def scatter_debris(self, rng: random.Random) -> None:
        """破れた薄板、補強材、砕けたコンクリートを異なる初速で散らす。"""
        impact = self.severity
        energy = math.sqrt(self.kinetic + 1.57 * self.released)
        for i in range(25 + int(133 * impact + 66 * self.fire)):
            ang = i * 2.399963 + rng.uniform(-0.23, 0.23)
            axis = pg.Vector3(math.cos(ang), 0, math.sin(ang))
            metal = i % 3 == 0
            length = rng.uniform(0.041, 0.21) * (0.64 + 0.64 * energy)
            if metal:
                model = "beam" if i % 9 == 0 else "panel"
                length *= 2.6 if model == "beam" else 1.9
                width = length * rng.uniform(0.36, 0.84) if model == "panel" else length * 0.11
                height = 0.013 if model == "panel" else width
                start = self.center + axis * 0.21
                start.y += self.strike + rng.uniform(0.16, 2.74)
                delay = rng.uniform(0.02, 0.19)
            else:
                model = "stone"
                width = length * rng.uniform(0.42, 1.15)
                height = 0.63 * width
                start = self.center + axis * self.crater * rng.uniform(0.61, 1.21)
                start.y += height * 0.5
                delay = rng.uniform(0.0, 0.096)
            # 速度は分配エネルギーの平方根に比例。薄い外板ほど遠くまで飛ぶ。
            launch = (
                (1.33 if metal else 1.0)
                * energy
                * rng.uniform(1.05, 6.32)
                * rng.uniform(0.35, 1.0)
            )
            elevation = rng.uniform(0.17, 1.28)
            v = axis * (launch * math.cos(elevation))
            v.y = launch * math.sin(elevation) - (0.94 if metal else 0.0)
            self.pieces.append(
                Wreckage(
                    model,
                    start,
                    v,
                    (length, height, width),
                    rng.uniform(0, 360),
                    0,
                    rng.uniform(-272, 272),
                    rng.uniform(-194, 194),
                    delay,
                    DECK + 0.36 * height + 0.007,
                )
            )

    def update_explosion(self, world: World, dt: float) -> None:
        """破片が静止したら更新を止め、再挑戦までは残骸を残す。"""
        if self.air:
            self.air.advance(world, dt)
        if self.frame and not self.frame.stopped:
            self.frame.advance(world, dt)
        if self.settled:
            return
        self.settled = True
        for piece in self.pieces:
            if not piece.resting:
                piece.advance(min(dt, world.elapsed - piece.release))
                self.settled &= piece.resting
        # 描画が遅れても、気流を進める各時点での破片の位置から煤を放つ。
        if self.hot_panels and len(self.trails) < int(
            min(world.elapsed, TRAIL_TIME) * SMOKE_HZ + 1e-6
        ):
            sources: list[float] = []
            for piece in self.hot_panels:
                age = world.elapsed - piece.release
                power = 0.0 if age <= 0.0 or piece.resting else self.fire * math.exp(-age * 0.67)
                sources.extend((*(piece.pos - self.center), power))
            self.trails.append(tuple(sources))

    def intensity(self, age: float) -> float:
        """金属の火花、ごく短い閃光、燃料がある場合の残り火。"""
        sparks = 0.45 * self.severity * math.exp(-age * 10.5)
        plume = self.plume_at(age)
        hot = 3.24 * plume.heat + 1.45 * plume.pool
        return sparks + hot * (1.0 + 0.054 * math.sin(34 * age)) * (
            1.0 - smooth((age - 16.0) / 8.0)
        )

    def damage_at(self, x: float, z: float) -> float:
        """設備の傷みを衝突位置からの距離に応じて弱める。"""
        d = math.hypot(x - self.center.x, z - self.center.z)
        force = min(1.0, math.sqrt(self.kinetic + 1.25 * self.released))
        return force * (1.0 - smooth((d - 0.55) / (2.82 + 9.97 * self.fire)))

    def draw_hot_fragments(self, scene: Scene, t: float) -> None:
        """高温の外板の実際の軌跡をたどり、薄い煙の筋と橙色の火種を残す。"""
        if not self.trails or t >= TRAIL_TIME:
            return
        weight = 1.0 - smooth((t - 1.44) / (TRAIL_TIME - 1.44))
        gl_blend_func(0x0302, 0x0303)
        for i, track in enumerate(reversed(self.trails[-15:])):
            age = i / SMOKE_HZ
            gl_bind_texture(GL_TEXTURE, scene.cloud_maps[i % 3])
            for j in range(0, len(track), 4):
                x, y, z, power = track[j : j + 4]
                if power < 0.022:
                    continue
                position = self.center + pg.Vector3(
                    x - 0.55 * age, y + 0.91 * age, z + 0.23 * age
                )
                size = (0.71 + age * 1.64) * (0.88 + 0.22 * math.sin(j * 3.19 + i * 0.31))
                scene.billboard(
                    position,
                    size,
                    size,
                    (0.125 + 0.22 * age, 0.122 + 0.19 * age, 0.113 + 0.2 * age),
                    0.79 * weight * power * (1.0 - smooth(i / 15)),
                )
        gl_blend_func(0x0302, 1)
        gl_bind_texture(GL_TEXTURE, scene.soft)
        for j, piece in enumerate(self.hot_panels):
            age = t - piece.release
            if piece.resting or age < 0.0:
                continue
            glow = (
                self.fire
                * weight
                * math.exp(-age * 0.47)
                * (0.85 + 0.15 * math.sin(31.0 * age + j))
            )
            pos = piece.pos - scene.forward * 0.13
            scene.billboard(pos, 0.88, 0.89, (1.0, 0.259, 0.019), glow * 0.71)
            scene.billboard(pos, 0.269, 0.195, (1.0, 0.743, 0.263), glow)

    def draw_explosion(self, world: World, scene: Scene) -> None:
        """破片と一緒に走る短い火花。背後の地面にも同じ時刻の光を当てる。"""
        t = world.elapsed
        power = self.intensity(t)
        if (power < 0.002 and t > 2.35) or t >= self.duration:
            return
        core = self.center + pg.Vector3(0, 0.21 + self.strike * math.exp(-1.8 * t), 0)
        gl_bind_texture(GL_TEXTURE, scene.soft)
        self.draw_hot_fragments(scene, t)
        gl_blend_func(0x0302, 1)
        size = 0.9 + 3.5 * self.fire + 2.1 * self.severity
        flash = power * (1.0 - smooth(t / 0.39))
        if flash > 0.01:
            scene.billboard(
                core - scene.forward * 0.32, size * 1.61, size, (1.0, 0.62, 0.18), flash * 0.61
            )
            scene.billboard(
                core - scene.forward * 0.46, size * 1.9, 0.19, (1.0, 0.79, 0.43), flash * 0.57
            )
        if not scene.lens.available:
            gl_blend_func(0x0302, 0x0303)
            for i in range(14):
                u = t - i * 0.13
                if not 0.0 < u < 5:
                    continue
                scale = (1.1 + u) * (0.3 + self.severity + 0.48 * self.fire)
                gl_bind_texture(GL_TEXTURE, scene.cloud_maps[i % 3])
                centre = core + pg.Vector3(
                    -0.52 * u + math.sin(i) * 0.41, u * 0.86, math.cos(i) * 0.56
                )
                scene.billboard(centre, scale, scale, (0.34, 0.31, 0.29), 0.7 * (1.0 - u / 5))
            gl_bind_texture(GL_TEXTURE, scene.soft)
            gl_blend_func(0x0302, 1)
            scene.billboard(core, size, size, (1.0, 0.33, 0.086), power)
        if t < 2.35:
            gl_disable(GL_TEXTURE)
            gl_begin(GL_QUADS)
            for i in range(38 + int(120 * self.severity + 92 * self.fire)):
                age = t - (i % 13) * 0.017
                life = 0.42 + 0.079 * (i % 18) + 0.35 * self.fire
                if not 0 < age < life:
                    continue
                heading = i * 2.399963
                # 加熱された微片は広い範囲に飛び、金属片より先に冷める。
                flash = 1.0 if i % 7 else 0.56
                vel = (
                    (0.89 + 13.9 * math.sin(i * 17.12) ** 2)
                    * (0.22 + 0.91 * self.severity + 1.1 * self.fire)
                    * flash
                )
                direction = pg.Vector3(
                    math.cos(heading), 0.055 + 0.77 * math.sin(i * 2.04) ** 4, math.sin(heading)
                )
                path = direction * vel
                tip = core + path * (-math.expm1(-1.1 * age) / 1.1)
                tip.y -= 0.5 * GRAVITY * UNIT * age * age
                if tip.y < DECK:
                    continue
                tail = (
                    tip
                    - (path * math.exp(-1.1 * age) - pg.Vector3(0, GRAVITY * UNIT * age, 0))
                    * 0.054
                )
                offset = scene.forward.cross(direction) * (0.008 + 0.006 * (i % 3))
                glow = (1 - smooth(age / life)) * (
                    0.24 + 0.76 * min(1.0, self.fire + self.severity)
                )
                gl_color(1, 0.61 + 0.12 * (i % 4), 0.24, glow)
                gl_vertex(*(tip - offset))
                gl_vertex(*(tip + offset))
                gl_color(1, 0.22, 0.014, glow * 0.18)
                gl_vertex(*(tail + offset * 0.21))
                gl_vertex(*(tail - offset * 0.21))
            gl_end()
            gl_enable(GL_TEXTURE)
        gl_blend_func(0x0302, 0x0303)


# endregion


# region 雲の濃淡と地球への投影


@dataclass
class Weather:
    """飛行中は物理時計を使い、発射待機中や回収後も雲の位置をつなぐ。"""

    drift_time: float = 0.0

    heat: float = 0.0
    cloud_age: float | None = None

    cone: float = 0.0
    cloud_seed: float = 0.0

    jet_heat: float = 0.0
    jet_start: pg.Vector3 = field(default_factory=pg.Vector3)
    jet_end: pg.Vector3 = field(default_factory=pg.Vector3)

    def warm_air(self, w: World, dt: float) -> None:
        """高温の空気が残る区間を記録する。消火すると炎が消え、その場の屈折だけが弱まる。"""
        if w.phase not in (Phase.ASCENT, Phase.RETURN, Phase.DESCENT, Phase.CAPTURED):
            self.jet_heat = 0.0
            return
        if w.thrusting and w.rocket.can_fire and w.rocket.height < 30_000:
            plume = engine_plume(w)
            start, axis = SceneCoordinates.booster_jet(w)
            reach = min(plume.length * 1.06, (start.y - DECK) / max(0.08, -axis.y))
            self.jet_start = start
            self.jet_end = start + axis * max(0.0, reach)
            target = math.sqrt(plume.power) * (1.0 - plume.thin_air) ** 1.6
            self.jet_heat += (target - self.jet_heat) * (1.0 - math.exp(-dt * 18))
        else:
            self.jet_heat *= math.exp(-dt * 8.5)
            if self.jet_heat < 0.008:
                self.jet_heat = 0.0

    def update_airflow(self, w: World, dt: float) -> None:
        """降下時だけ外板を加熱し、空気の力による微振動を描画用の姿勢へ渡す。"""
        r = w.rocket
        self.warm_air(w, dt)
        # 高度ごとの音速を簡略化して、十分に空気のある遷音速域だけを抽出する。
        self.cone = 0.0
        if w.phase in (Phase.ASCENT, Phase.RETURN) and r.height < 12500:
            sound = 340.0 - 45.0 * smooth((r.height - GROUND_HEIGHT + PAD_ELEVATION) / 11000)
            mach = math.hypot(r.vx, r.vy, r.vz) / sound
            window = smooth((mach - 0.914) / 0.080) * (1 - smooth((mach - 1.019) / 0.105))
            self.cone = window * smooth((air_density(r.height) - 0.27) / 0.34)
        inside_cloud = self.cloud_age is not None
        self.cloud_age = None
        if w.phase not in (Phase.RETURN, Phase.DESCENT):
            self.heat = r.shake_roll = r.shake_pitch = 0.0
            return
        if w.phase == Phase.RETURN and w.obstacles.side_view:
            altitude = r.height - GROUND_HEIGHT + PAD_ELEVATION
            self.cloud_age = cloud_rules.cloud_pass(altitude)
            if self.cloud_age is not None and not inside_cloud:
                # 厚い雲の出口で別の層の中心に近づいても、水滴の配置は変えない。
                center, _ = min(
                    cloud_rules.LAYERS, key=lambda layer: abs(altitude - layer[0]) / layer[1]
                )
                self.cloud_seed = 16.65 if center == cloud_rules.CIRRUS_M else 23.05
        speed = max(0.0, -r.vy)
        rho = air_density(r.height)
        # 密度の平方根と速度の3乗を熱の目安にする。実温度ではなく演出用の相対量。
        flux = math.sqrt(rho / 0.1) * (speed / 850.0) ** 3
        target = smooth((flux - 0.10) / 0.92)
        tau = 0.34 if target > self.heat else 1.30
        self.heat += (target - self.heat) * (1 - math.exp(-dt / tau))
        if self.heat < 0.001 and target == 0:
            self.heat = 0.0
        pressure = 0.5 * rho * speed**2
        amplitude = smooth((pressure - 5200) / 46000) * smooth((speed - 230) / 270)
        # カメラ、キー入力、衝突用の姿勢は揺らさない。休止中は時計も止まる。
        t = w.time
        r.shake_roll = amplitude * (0.29 * math.sin(35.7 * t) + 0.13 * math.sin(63.1 * t))
        r.shake_pitch = amplitude * (0.22 * math.sin(31.4 * t) + 0.12 * math.sin(48.7 * t))

    @property
    def exhaust_visibility(self) -> float:
        """手前を雲が覆う間は、炎とその照り返しを一緒に弱める。"""
        mist = self.cloud_age
        return 1.0 if mist is None else smooth((abs(mist) - 0.25) / 0.21)

    @staticmethod
    def layer_heights() -> tuple[float, float]:
        """地球の描画に合わせ、積雲と巻雲の高度をkmに変換する。"""
        return cloud_rules.layer_heights()

    def update_clouds(self, world: World, dt: float) -> None:
        """飛行時計が止まっている間に流れた時間だけを加算する。"""
        self.drift_time = cloud_rules.update_drift(self.drift_time, dt, world.phase.name)

    def cloud_time(self, world: World, scene: Scene) -> float:
        """ホームでは実時間、発射後は飛行時計を使って雲を動かす。"""
        if world is scene.home_flight:
            return world.flight_time + world.time
        if world.phase == Phase.COUNTDOWN:
            return world.elapsed - COUNTDOWN_SECONDS
        return world.flight_time + self.drift_time

    def draw_clouds(self, world: World, scene: Scene) -> None:
        """機体から見たカメラの高さを加え、雲の層を通過する位置を合わせる。"""
        altitude = world.rocket.height - GROUND_HEIGHT
        offset = (scene.eye.y - scene.vehicle_y(world)) / UNIT
        eye_altitude = cloud_rules.camera_height(altitude, PAD_ELEVATION, offset)
        age = self.cloud_time(world, scene)
        draw_cloud_layer(world, scene, eye_altitude, age)


def make_cloud_map(seed: int) -> pg.Surface:
    """発射台の蒸気に使う濃淡を作る。空の雲は地球のシェーダーで描く。"""
    rng = random.Random(seed)
    width, height = 192, 112
    # 同じ乱数の拡大率を変え、雲の輪郭と内部で異なる粒度の揺らぎを使う。
    layers = []
    for cells in (6, 12, 24, 48, 96):
        base = pg.Surface((cells, cells // 2), depth=24)
        for y in range(cells // 2):
            for x in range(cells):
                n = rng.randrange(256)
                base.set_at((x, y), (n, n, n))
        layers.append(
            pg.image.tobytes(pg.transform.smoothscale(base, (width, height)), "RGB")[::3]
        )
    noises = [
        (a - 127) / 400 + (b - 127) / 540 + (c - 127) / 810 + (d - 127) / 1250 + (e - 127) / 1940
        for a, b, c, d, e in zip(*layers)
    ]
    bubbles = [
        (
            i * 0.21,
            rng.uniform(0.18, 0.31),
            rng.uniform(0.19, 0.31),
            rng.uniform(0.20, 0.34) + (1 - abs(i * 0.25)) * rng.uniform(0.12, 0.56),
        )
        for i in range(-3, 4)
    ]
    density = [0.0] * (width * height)
    for y in range(height):
        v = y * 2 / height - 1
        for x in range(width):
            u = x * 2 / width - 1
            i = y * width + x
            body = max(
                1 - ((u - cx) / rx) ** 2 - ((v - cy) / ry) ** 2 for cx, cy, rx, ry in bubbles
            )
            shape = min(body, (0.51 - v) * 4.2, (0.96 - abs(u)) * 6)
            density[i] = smooth(0.30 + 0.77 * shape + 1.32 * noises[i]) * smooth(
                (1 - max(abs(u), abs(v))) * 8
            )
    surface = pg.Surface((width, height), pg.SRCALPHA)
    for y in range(height):
        for x in range(width):
            i = y * width + x
            if density[i] <= 0.0:
                continue
            shadow = density[max(0, y - 9) * width + max(0, x - 5)]
            light = clamp(0.5 - y / height + 0.62 * (1 - shadow) + 0.43 * noises[i] + 0.28, 0, 1)
            surface.set_at(
                (x, y),
                (
                    int(128 + 127 * light),
                    int(152 + 100 * light),
                    int(179 + 73 * light),
                    int(247 * density[i]),
                ),
            )
    return surface


def draw_cloud_layer(world: World, scene: Scene, eye_altitude: float, age: float) -> None:
    """高度（m）と雲の経過時間（秒）から、地表と雲を同じ視線で描く。"""
    forward = scene.forward - scene.up * (scene.framing * math.tan(FOV * 0.5))
    scene.earth.draw(
        (scene.eye.x / UNIT, eye_altitude, scene.eye.z / UNIT),
        forward,
        scene.right,
        scene.up,
        scene.size[0] / scene.size[1],
        FOV,
        world.time,
        cloud_time=age,
        viewport=scene.size,
        dawn=world.sun,
    )


# endregion


# region 自動飛行テスト用の制動距離の計算


def braking_distance(vertical_speed: float, target_speed: float, height: float) -> float:
    """現在の空気密度で最大推力を使った場合の制動距離を計算する。"""
    speed = max(0.0, -vertical_speed)
    delta = max(0.0, speed**2 - target_speed**2)
    coefficient = drag_factor(height)
    acceleration = APPROACH_THRUST - GRAVITY + coefficient * target_speed**2
    return math.log1p(coefficient * delta / acceleration) / (2 * coefficient)


def braking_margin(rocket: Rocket) -> float:
    """目標速度まで減速するために、あと何秒待てるかを概算する。"""
    speed = max(0.0, -rocket.vy)
    distance = braking_distance(rocket.vy, LANDING_SPEED, rocket.height)
    # 落下中は残りの距離が減り、同時に必要な制動距離も増える。
    closing = max(1.0, speed * APPROACH_THRUST / (APPROACH_THRUST - GRAVITY))
    return (rocket.height - distance) / closing


# endregion


# region 計器の描画と姿勢制御


@dataclass
class GasPulse:
    """側面ノズルが開いた時刻と、その反力の向き・強さを機体座標で記録する。"""

    start: float
    push: pg.Vector2
    center: pg.Vector3 = field(default_factory=pg.Vector3)
    velocity: pg.Vector3 = field(default_factory=pg.Vector3)
    roll: float = 0.0
    pitch: float = 0.0

    def advance(self, w: World, dt: float) -> None:
        """噴射中は噴口に追従し、弁を閉じた後は表示座標での慣性を保つ。"""
        age = w.time - self.start
        if age <= 0.35 * GAS_LIFETIME:
            origin = SceneCoordinates.vehicle_center(w)
            if age > 0 and dt > 0:
                self.velocity = (origin - self.center) / dt
            self.center = origin
            self.roll, self.pitch = w.rocket.roll, w.rocket.pitch
        else:
            self.center += self.velocity * dt


@dataclass
class FlightInstruments:
    """飛行計器と姿勢制御。入力の変化を物理更新で拾い、描画は状態を読むだけにする。"""

    command: pg.Vector2 = field(default_factory=pg.Vector2)
    fins: pg.Vector2 = field(default_factory=pg.Vector2)
    gimbal: pg.Vector2 = field(default_factory=pg.Vector2)
    pulses: list[GasPulse] = field(default_factory=list)

    def stop_steering(self) -> None:
        """回収、衝突、空中分解後に噴射を残さない。"""
        self.command.update(0, 0)
        self.fins.update(0, 0)
        self.gimbal.update(0, 0)
        self.pulses.clear()

    def steer(self, w: World, dx: float, dz: float, dt: float) -> float:
        """同じ操縦指令を、上空のガス、空気中の翼、回収時の推力偏向に振り分ける。"""
        r = w.rocket
        target = pg.Vector2(dx, dz)
        change = target - self.command
        self.command = target
        # 空気の薄い高度ではフィンを動かしても効かない。低速の回収時も動圧は小さい。
        pressure = 0.5 * air_density(r.height) * r.vy**2
        authority = smooth((pressure - 130.0) / 3300.0)
        gas = (1.0 - authority) * smooth((r.height - 23000.0) / 12000.0)
        while self.pulses and w.time - self.pulses[0].start >= GAS_LIFETIME:
            self.pulses.pop(0)
        if not r.can_fire:
            self.pulses.clear()
        elif gas > 0.02 and change.length_squared() > 0.16:
            # キーを押し続けても吹き続けない。手を離したときは弱い反対噴射で戻す。
            brake = target.length_squared() < 0.01
            if not self.pulses or w.time - self.pulses[-1].start >= (0.15 if brake else 0.07):
                push = change / max(1.0, change.length()) * gas * (0.53 if brake else 1.0)
                self.pulses.append(GasPulse(w.time, push))

        # 切り返しでは速度差に応じて舵を多めに切り、機体が追いつくと戻す。
        error = target - pg.Vector2(r.vx, r.vz) / MOVE_SPEED
        load = target * 0.82 + error * 0.62
        load /= max(1.0, load.length())
        self.fins = self.fins.lerp(load * (36.0 * authority), 1 - math.exp(-10.0 * dt))
        if w.phase == Phase.DESCENT and w.thrusting and r.can_fire:
            angle = 13.0 - 5.0 * authority
            self.gimbal = self.gimbal.lerp(load * angle, 1 - math.exp(-15.0 * dt))
        else:
            self.gimbal.update(0, 0)

        # 燃料切れではガスもエンジンも使えず、動圧でフィンが効く分だけ操縦できる。
        return 1.0 if r.can_fire else authority

    def fin_angle(self, azimuth: float) -> float:
        """操舵方向を各翼の接線に投影し、向かい合う2枚を逆向きにひねる。"""
        angle = math.radians(azimuth)
        return self.fins.x * math.cos(angle) - self.fins.y * math.sin(angle)

    def update_stabilizer(
        self, rocket: Rocket, target_vx: float, target_vz: float, dt: float
    ) -> tuple[float, float]:
        """キーを離すと横滑りと傾きが滑らかに収まるようにする。"""
        response = 1 - math.exp(-9.5 * dt)
        vx = rocket.vx + (target_vx - rocket.vx) * response
        vz = rocket.vz + (target_vz - rocket.vz) * response
        tilt = 1 - math.exp(-7.0 * dt)
        # 切り返す間だけ少し深く傾ける。上限は担当⑤が決めた角度に従う。
        roll = instrument_rules.target_tilt(target_vx + 0.24 * (target_vx - rocket.vx))
        pitch = instrument_rules.target_tilt(target_vz + 0.24 * (target_vz - rocket.vz))
        rocket.roll += (roll - rocket.roll) * tilt
        rocket.pitch += (pitch - rocket.pitch) * tilt
        return vx, vz

    def get_flight_instruments(self, world: World) -> tuple[float | None, float]:
        """地上からの高度（m）と、上向きを正とする鉛直速度（m/s）を返す。"""
        rocket = world.rocket
        altitude = instrument_rules.altitude(rocket.height, GROUND_HEIGHT)
        return altitude, rocket.vy

    def draw_flight_instruments(self, world: World, hud: FlightHUD) -> None:
        """降下中の低速域では小数1桁まで表示し、回収直前の速度を読み取りやすくする。"""
        altitude, vy = self.get_flight_instruments(world)
        landing = world.phase in (Phase.RETURN, Phase.DESCENT)
        label, value = instrument_rules.speed_reading(vy, landing, landing_rules.CAPTURE_SPEED)
        if altitude is None:
            hud.reading(39, "箸との差", f"{world.rocket.height:,.0f}", "m")
        else:
            hud.reading(39, "高度", f"{altitude:,.0f}", "m")
        hud.reading(201, label, value, "m/s")


# endregion


# region シェーダー（GLSL）

# uv の横軸は外板に沿った長さ、縦軸は機体の高さ。回転しても継ぎ目は機体上に残る。
HULL_VERTEX = """
#version 120
varying vec3 eye, normal, position, material;
varying vec2 uv;
varying float surfaceType;
void main() {
    eye = (gl_ModelViewMatrix * gl_Vertex).xyz;
    normal = gl_NormalMatrix * gl_Normal;
    position = gl_Vertex.xyz;
    material = gl_Color.rgb;
    surfaceType = gl_Color.a;
    uv = gl_MultiTexCoord0.xy;
    gl_Position = ftransform();
}
"""
HULL_FRAGMENT = """
#version 120
uniform sampler2D Steel;
uniform samplerCube Surroundings;
uniform sampler2DShadow ShadowMap;
uniform vec3 Eye,Probe,Light;
uniform vec3 Right, Up, Forward;
uniform float Space, Frost, Thrust, Hardware;
uniform vec3 Damage, Entry;
uniform vec4 Marks[12];
uniform vec3 Dawn;
varying vec3 eye, normal, position, material;
varying vec2 uv;
varying float surfaceType;

float hash(float i) {
    return fract(sin(i*32.146)*4123.27);
}
vec3 world(vec3 v) {
    return Right*v.x + Up*v.y - Forward*v.z;
}
float line(float d, float width, float pixel) {
    return (1.0-smoothstep(width, width+pixel, abs(d))) * width/(width+0.46*pixel);
}
float tileJoints(vec2 p) {
    const vec2 period = vec2(1.,1.73205);
    vec2 a = mod(p, period) - 0.5*period;
    vec2 b = mod(p+0.5*period, period) - 0.5*period;
    vec2 q = abs(dot(a,a) < dot(b,b) ? a : b);
    float edge = .5 - max(q.x, dot(q, vec2(.5,.8660254)));
    float pixel = max(fwidth(p.x), fwidth(p.y));
    return line(edge, .026, pixel) * (1.-smoothstep(.32,.95,pixel));
}
// Parallax-correct the low-altitude reflection with the pad and tower in scene units.
vec3 padReflection(vec3 p, vec3 ray, float micro) {
    vec3 delta = p-Probe;
    // Ground is a plane. Vertical steel reflects the nearby tower in a curved strip.
    float toward = dot(ray.xz, normalize(vec2(-3.625,0.)-Probe.xz));
    float wall = mix(9.3, abs(-3.625-Probe.x), smoothstep(.75,.96,toward));
    float dist = min(wall/max(.12,length(ray.xz)), max(.06,p.y+3.98)/max(.001,-ray.y));
    vec3 v = normalize(delta+dist*ray);
    vec3 blur = vec3(-v.z,.27,v.x)*(.016+.032*abs(micro));
    return .44*textureCube(Surroundings,v,.72).rgb+
           .28*(textureCube(Surroundings,v+blur,1.18).rgb+
                textureCube(Surroundings,v-blur,1.18).rgb);
}
float towerShade(vec3 p, vec3 n) {
    if(Light.x<.5 || p.y>5.0) return 1.;
    vec3 q=p-vec3(-3.,-3.98,0.)+.025*n;
    vec2 st=.5+(q.xz-vec2(.90,-1.44)*q.y)/48.;
    float z=(12.-q.y-.055)/16.;
    vec2 v=vec2(.00039,.00018);
    float k=shadow2D(ShadowMap,vec3(st+v,z)).r+shadow2D(ShadowMap,vec3(st-v,z)).r;
    return mix(k*.5,1.,smoothstep(3.9,5.,p.y));
}
// Heating is strongest on the windward skirt. Keep panel seams visible as it cools.
vec3 hotSteel(vec3 albedo, float height, float facing, float seam, float grain) {
    if(Entry.x<.001) return albedo;
    float d=max(.0,height);
    float angle=atan(position.z,position.x+.0001);
    float stain=texture2D(Steel,vec2(angle*.33+d*.001,d*.014)).r-.68;
    float rolls=.5+.5*sin(angle*9.+1.7*sin(angle*13.)-d*.39+Entry.y*4.);
    float patch=clamp(.80+1.27*stain+.23*grain+.10*rolls,.52,1.10);
    float lengthScale=8.3+6.*Entry.x+1.55*sin(3.*angle)+3.*facing+2.4*Entry.z*cos(angle);
    float skirt=exp(-d/max(1.,lengthScale));
    float edge=exp(-d*.38);
    float h=Entry.x*clamp((.85*skirt+.29*edge)*patch+.10*seam*skirt,0.,1.16);
    vec3 ember=vec3(1.12,.115,.018)*h*h;
    ember+=vec3(.33,.49,.13)*smoothstep(.70,1.19,h);
    return albedo*(1.-vec3(.36,.62,.72)*h)+ember;
}
vec3 hardwareColour() {
    bool bell = surfaceType < .8;
    vec3 normalEye = bell ? normalize(normal) : normalize(cross(dFdx(eye),dFdy(eye)));
    vec3 N = world(normalEye);
    vec3 V = world(normalize(-eye));
    vec3 R = reflect(-V,N);
    float rim = pow(1.-clamp(dot(N,V),0.,1.),3.);
    float key = dot(N,normalize(vec3(.90,1.,-1.44)));
    float fill = dot(N,normalize(vec3(-.77,-.41,-.49)));
    float sun = max(0.,dot(R,normalize(vec3(.90,1.,-1.44))));
    float kick = max(0.,dot(R,normalize(vec3(-.93,.18,-.31))));
    float grain = texture2D(Steel, vec2(position.x+.3*position.z,position.y)*.35).r-.685;
    vec3 col = material * (.612+.682*max(0.,key)+.254*max(0.,fill));
    col *= vec3(.91,.96,1.0) + max(0.,key)*vec3(.12,.066,.012);
    col += (.227*rim+.42*pow(sun,35.)+.208*pow(kick,14.)+grain*.76)*sqrt(material);
    if (bell) {
        float hot = exp(-uv.y*6.);
        float grooves = sin(uv.x*402.124) * (1.-smoothstep(.003,.012,fwidth(uv.x)));
        float stripes = sin(uv.y*158.) * (1.-smoothstep(.005,.037,fwidth(uv.y)));
        col *= .91+.041*grooves+.059*stripes;
        if(surfaceType < .4) {
            col = col*(.24+.76*hot)+vec3(.14,.086,.04)*hot;
            col += vec3(1.,.66,.28)*Thrust*(.58+uv.y);
        } else {
            col += vec3(.16,.105,.036)*pow(sun,8.);
            col += vec3(.42,.15,.032)*Thrust*hot;
        }
    }
    if(Dawn.z<-.5) {
        float glint=pow(max(0.,dot(R,Dawn)),6.);
        col=col*vec3(.84,.92,1.04)+vec3(1.,.55,.205)*(.34*glint+.45*max(dot(N,Dawn),0.)+.085*rim);
    }
    vec3 place=Eye+world(eye);
    col *= mix(vec3(.64,.73,.82),vec3(1.),towerShade(place,N));
    col += vec3(1.,.48,.16)*Light.y*exp(-abs(position.y-6.)*.44)*(.42+.58*max(0.,N.y));
    return hotSteel(col, bell ? 0. : position.y + 60.2, max(.0,-N.y),.0,grain);
}
void main() {
    if (Hardware > .5) {
        gl_FragColor = vec4(clamp(hardwareColour(),.007,1.),1.);
        return;
    }
    bool ship = material.r > .5;
    bool flap = material.g > .5;
    float y = position.y;
    float height = y + (ship ? 0.0 : 60.2);
    float panel = floor(height / 1.82);
    float rand = hash(panel);
    float weld = mod(height,1.82);
    float pixel = max(.001, fwidth(height));
    float ring = line(min(weld,1.82-weld),.024,pixel);
    float lip = line(weld-.049,.014,pixel);
    float grain = texture2D(Steel, uv * vec2(.106, .125)).r - .69;
    float sheet = texture2D(Steel, vec2(uv.x*.160+rand, uv.y*.023)).r - .69;
    vec3 n = normalize(normal);
    vec3 v = normalize(-eye);
    vec3 N = world(n);
    vec3 r = world(reflect(-v,n));
    float rim = pow(1.0-max(0., dot(v,n)), 3.0);
    float ripple = .012*sin(uv.x*7.0+rand*6.0) + .008*sin(y*6.9) + .026*(rand-.5);
    ripple += .004*sin(uv.x*14.+ y*.85) + .018*sin(weld*3.452+rand);
    vec3 p=Eye+world(eye);
    float shadow=towerShade(p,N);
    // Small weld shrinkage, roller ripples, horizontal changes in brushed steel roughness.
    vec2 oval=vec2(uv.x*.194+rand*1.7,y*.467);
    float roll=texture2D(Steel,oval*vec2(.13,.46)).r-.685;
    float patch=texture2D(Steel,uv*vec2(.037,.012)).r-.69;
    float narrow=1.-smoothstep(.06,.55,pixel);
    float buckle=(.0026*sin(y*22.42+uv.x*2.1)+.0016*cos(y*33.0+rand))*narrow;
    float seamPull=exp(-min(weld,1.82-weld)*14.)*(step(.91,weld)-.5);
    vec3 refl=normalize(r+vec3(r.z,0.,-r.x)*(.012*sheet+.016*roll+.008*sin(1.3*uv.x+rand))
                       +vec3(0.,ripple*1.52+buckle+.082*grain+.065*seamPull*narrow,0.));
    float d=length(p-Probe);
    float site=1.-smoothstep(3.0,13.5,d);
    float elev=refl.y+.151*Space;
    float sky=smoothstep(-.082,.073,elev);
    vec3 gold=vec3(1.,.893,.703);
    vec3 sunDir=normalize(vec3(.90,1.,-1.44));
    vec3 ocean=mix(vec3(.145,.283,.345),vec3(.057,.154,.283),Space);
    float clouds=texture2D(Steel,refl.xz*vec2(.86,.71)+vec2(.164,Space*.112)).r;
    ocean+=vec3(.202,.225,.245)*smoothstep(.641,.799,clouds)*(.27+.73*Space);
    vec3 zenith=mix(vec3(.409,.589,.756),vec3(.010,.018,.039),Space);
    float haze=exp(-abs(elev)*7.);
    vec3 env=mix(ocean,zenith,sky)+vec3(.535,.551,.574)*haze;
    if(site>.001) env=mix(env,padReflection(p,refl,roll),.91*site);
    float facing=clamp(dot(N,sunDir),0.,1.);
    vec2 az=normalize(refl.xz+vec2(.0001));
    float streak=clamp(dot(az,normalize(sunDir.xz)),0.,1.);
    float bounce=max(0.,dot(az,normalize(vec2(-.87,.47))));
    float dark=max(0.,dot(az,normalize(vec2(-.88,-.47))));
    float glancing=pow(1.-clamp(dot(v,n),0.,1.),3.);
    float rough=clamp(.47+roll*1.24+grain*.82+.26*(rand-.5),.084,.84);
    float solar=pow(max(0.,dot(refl,sunDir)),mix(297.,43.,rough));
    float spec=pow(streak,79.)*(.24+.76*exp(-abs(elev-.511)*2.7));
    float glint=spec*.91+.285*pow(streak,10.)+.81*solar;
    env+=gold*glint*shadow*(1.-.48*rough);
    env+=vec3(.334,.389,.446)*pow(bounce,13.)-vec3(.087,.092,.111)*pow(dark,11.);
    float luma=dot(env,vec3(.214,.685,.101));
    vec3 steel=mix(env,vec3(luma),.64)*(.846+rand*.141);
    steel+=vec3(.165,.157,.132)*facing*shadow+.032;
    steel+=vec3(.090,.121,.171)*(.66+.34*Space);
    steel+=grain*.442+sheet*.452+roll*.419+patch*.256;
    steel*=mix(vec3(.792,.834,.863),vec3(1.),shadow);
    // Low-angle skylight from the uncovered side of the cylinder.
    float strip=pow(max(0.,dot(az,normalize(vec2(.73,.69)))),21.);
    steel+=vec3(.154,.147,.134)*strip*(1.-.72*Space)*(.82+roll+sheet);
    steel+=vec3(.076,.058,.039)*site*(1.-rough);
    steel+=glancing*vec3(.18,.212,.251);
    steel+=vec3(.155,.137,.111)*lip-vec3(.228,.191,.149)*ring;
    steel+=vec3(.043,.055,.065)*line(weld-.213,.022,pixel);
    steel+=Space*vec3(.077,.104,.146)*(.68+glancing)*(.78+.22*cos(uv.x*1.32));
    // Frost recedes in mottled patches; hot steel takes on an oxide tint near the skirt.
    float chill=smoothstep(2.,6.,height)*(1.-smoothstep(ship?26.:53.,ship?28.:57.,height));
    float drip=texture2D(Steel,uv*vec2(.41,.013)).r-.685;
    float condensate=chill*(.613+patch*1.91+drip*.59+grain*1.08+roll*.96);
    float ice=Frost*smoothstep(.285,.92,condensate);
    vec3 white=vec3(.784,.849,.907)*(.73+.27*facing*shadow+.04*rand+.15*patch);
    steel=mix(steel,white,ice*.71);
    steel+=.026*ice*sin(uv.x*17.+grain)*narrow;
    float skirt=height+grain*3.+drip*3.;
    float soot=1.-smoothstep(.9,ship?3.:7.5,skirt);
    float burn=Light.z*(1.-smoothstep(.5,14.,skirt));
    steel*=mix(vec3(1.),vec3(.61,.486,.397),clamp(soot+.74*burn,0.,1.));
    steel+=vec3(.038,.035,.095)*exp(-abs(skirt-7.25)*1.13)*Light.z;
    if(!ship && Light.z>.001){
        float ashes=texture2D(Steel,uv*vec2(.29,.009)+vec2(.32,.17)).r-.687;
        float trail=smoothstep(-.062,.069,ashes+.61*drip-.47*grain);
        float brush=1.-smoothstep(.6,7.4+11.8*trail,skirt);
        float stain=Light.z*brush*(.23+.77*trail);
        steel*=1.-stain*vec3(.66,.66,.59);
        steel+=Light.z*vec3(.053,.029,.003)*brush*(.19+.74*trail);
        float taper=exp(-abs(skirt-8.4-ashes*13.7)*.8);
        steel+=Light.z*vec3(.063,.022,-.019)*taper;
    }
    steel+=vec3(.97,.37,.098)*Thrust*exp(-max(0.,height)*.69);
    if(!ship) steel+=vec3(1.,.48,.22)*Light.y*exp(-abs(y-6.)*.35)*(.68+.5*rough);
    steel=max(steel,vec3(.028,.035,.044));
    float edge = 0.0;
    if(ship) {
        float radius = max(.1,length(position.xz));
        float wrap = position.z/radius + .147 + .25*smoothstep(38.,50.,y);
        edge = flap ? material.b : smoothstep(-.015,.015,wrap);
        if(!flap) edge = max(edge,smoothstep(49.33,49.5,y));
    }
    float seam = tileJoints(uv / .30);
    float blaze = pow(max(0.,dot(r,normalize(vec3(.90,1.,-1.44)))),9.);
    vec3 tile = vec3(.067,.083,.106) + vec3(.086,.093,.10)*facing;
    tile += vec3(.199,.246,.289)*rim + .34*blaze + .19*grain - seam*.110;
    float fill = max(0.,dot(N,vec3(-.78,.46,-.42)));
    tile += vec3(.13,.15,.18)*fill*fill+vec3(.085,.090,.095)*pow(abs(r.y),3.);
    tile += .067*sheet;
    if(!ship) {
        // Narrow corrugations and the brackets below the grid fins.
        float s=uv.x*2.888889;
        float rib=max(0.,1.-smoothstep(.05,.21,abs(fract(s)-.5)));
        float wide = smoothstep(2.24,2.32,y)*(1.-smoothstep(6.46,6.55,y));
        float waist = 1.-smoothstep(.53,.61,abs(y+17.6));
        float lod = 1.-smoothstep(.40,.89,fwidth(s));
        float factor = max(wide,waist);
        steel *= 1.-factor*(.115+(.37*rib-.13*sin(s*6.283))*lod);
        steel *= .995+.025*sin(s*12.566)*lod;
        steel *= 1.-.12*(1.-smoothstep(.0,.7,abs(y-5.21)));
    }
    if (ship && !flap) {
        float ridge = line(abs(position.z)-.25,.12,pixel);
        float joint = 1.-smoothstep(14.7,15.3,y)+smoothstep(33.3,33.8,y)*(1.-smoothstep(43.,44.,y));
        tile *= 1.-.53*ridge*joint;
        steel *= 1.-.25*ridge*joint;
    }
    if(flap) steel = steel*.83+.025;
    vec3 plate=mix(steel,tile*(.66+.34*shadow),edge);
    if(!ship && Damage.x>0.) {
        // A depleted hull sheds metal along seams. Small soot trails run with the relative wind.
        float scar=0., hot=0., fringe=0., crack=0.;
        float wear=Damage.x;
        for(int i=0;i<12;i++){
            if(float(i)>=Damage.y)break;
            vec4 mark=Marks[i];
            vec3 rel=position-mark.xyz;
            float lift=smoothstep(.01,1.,rel.y/8.);
            float lean=sin(float(i)*3.47)*.7*lift;
            rel.xz+=vec2(lean,0.)+(.36*sheet+.23*roll+.31*grain)*lift;
            float across=length(rel.xz);
            float height=rel.y;
            rel.y*=rel.y>0. ? .69-.38*wear : .84;
            float d=length(rel)/(mark.w*(.77+.28*wear));
            float rough=.58*grain+1.04*sheet+.16*roll;
            float cut=1.-smoothstep(.14,1.43,d+rough);
            scar+=cut;
            float scorch=exp(-.056*max(0.,height)/(wear+.24));
            float trail=(1.-smoothstep(.06,.96,across/mark.w+rough*.82))*scorch*lift;
            fringe+=.89*trail+exp(-3.1*abs(d-.88+rough*.6))*.22;
            float lip=abs(d-.71+rough*.34);
            crack+=1.-smoothstep(.005,.061,lip);
            if(float(i)+1.>=Damage.y)hot=Damage.z*cut;
        }
        float sootMask=clamp(scar,0.,1.);
        vec3 charred=vec3(.057,.052,.052)+vec3(.139,.118,.092)*rim+.072*grain;
        float flake=smoothstep(.104,.235,abs(sheet)+.48*abs(grain)+.63*abs(roll));
        float trail=clamp(fringe*(.50+.66*wear),0.,1.);
        plate=mix(plate,plate*vec3(.29,.225,.197)+.018,trail);
        plate=mix(plate,charred,sootMask*(.94-.24*flake));
        plate+=sootMask*flake*vec3(.23,.21,.197);
        plate=mix(plate,vec3(.69,.62,.52),min(1.,crack)*(.28+.45*flake)*wear);
        plate+=hot*vec3(1.,.36,.09)*(.9+.73*grain+.78*flake);
        plate*=1.-wear*.32*smoothstep(15.,49.,-y+10.*sheet);
    }
    if (Dawn.z<-.5) {
        // Broad brushed highlights and a grazing golden reflection on the sunlit side.
        float NoL=max(0.,dot(N,Dawn));
        float edgeLight=pow(1.-max(0.,dot(n,v)),1.65);
        float sunPath=clamp(dot(r,Dawn)+ripple*.14,0.,1.);
        float shine=pow(sunPath,17.)+.83*pow(sunPath,73.);
        vec3 warm=vec3(1.,.598,.232);
        float copper=(shine*.54+edgeLight*.16+NoL*.43)*(1.-edge*.6);
        float side=dot(N,-Right*.8+Up*.6);
        float streak=pow(max(0.,side),7.);
        plate=plate*vec3(.835,.892,.96);
        plate+=warm*(copper+.50*streak)*(.97+sheet*.6+grain-.16*ring);
        plate+=vec3(.66,.78,1.)*pow(max(0.,-side),8.)*.48;
        plate+=vec3(.98,.26,.056)*Thrust*exp(-height*.46);
    }
    if(!ship)plate=hotSteel(plate,height,max(.0,-N.y),ring,grain);
    gl_FragColor=vec4(clamp(plate,.011,1.),1.);
}
"""


# ノズル側を原点とする立体を通して噴流の発光量を積分する。
# NoiseMap は地球の雲と共通の3次元ノイズ。機体の回転に対して模様が滑らない。
EXHAUST_FRAGMENT = """
#version 120
varying vec3 position;
uniform sampler2D NoiseMap, Backdrop;
uniform vec3 Pixel;
uniform vec3 Origin, Observer, Across, Axis;
uniform float Clock, Power, Rare, Radius, Reach, Flare, Bank;

float vapor(vec3 p) {
    vec3 cell=floor(p), f=fract(p);
    f=f*f*(3.-2.*f);
    vec2 uv=cell.xz+f.xz+vec2(37.,17.)*cell.y;
    vec2 pair=texture2D(NoiseMap,(uv+.5)/512.,-10.).rg;
    return mix(pair.r,pair.g,f.y);
}

// Distance to the nearest bell in a ring of equally spaced engines.
float ring(float radial,float a,float count,float r,float phase) {
    float delta=fract(a*count+phase+.5)-.5;
    return length(vec2(radial-r,delta*(6.2831853/count)*r));
}
float nozzleMask(vec2 p,float h) {
    float r=length(p);
    float a=atan(p.x,p.y+.00001)*.159154943;
    float d;
    if(Bank>1.5) {
        d=ring(r,a,3.,.199,0.);
        d=min(d,ring(r,a,10.,.53,0.));
        d=min(d,ring(r,a,20.,.854,.5));
        d/=.125;
    } else if(Bank>.5) {
        d=min(ring(r,a,3.,.68,0.)/.31,ring(r,a,3.,.23,.5)/.15);
    } else {
        d=ring(r,a,3.,.595,0.)/.376;
    }
    return 1.-smoothstep(.51,1.04+4.7*h,d);
}

void main() {
    vec3 v=position-Origin;
    vec3 start=vec3(dot(v,Across),dot(v,Axis),dot(v,cross(Axis,Across)));
    vec3 ray=normalize(start-Observer);
    // Exit planes of the square frustum, in the local frame of the engines.
    float extent=Radius*1.55+Flare*start.y;
    vec2 d1=(extent-start.xz)/max(vec2(.00001),ray.xz-Flare*ray.y);
    vec2 d2=(extent+start.xz)/max(vec2(.00001),-ray.xz-Flare*ray.y);
    if(ray.x<=Flare*ray.y) d1.x=100.;
    if(ray.z<=Flare*ray.y) d1.y=100.;
    if(-ray.x<=Flare*ray.y) d2.x=100.;
    if(-ray.z<=Flare*ray.y) d2.y=100.;
    float distanceOut=min(min(d1.x,d1.y),min(d2.x,d2.y));
    if(ray.y>.00001) distanceOut=min(distanceOut,(Reach-start.y)/ray.y);
    if(ray.y<-.00001) distanceOut=min(distanceOut,-start.y/ray.y);
    if(distanceOut<.0001) discard;
    float stride=distanceOut/24.;
    float jitter=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711,.00584))));
    vec3 p=start+ray*stride*(.27+.46*jitter);
    float pressure=1.-Rare;
    vec3 light=vec3(0.);
    float opacity=0.;
    float time=Clock*19.;
    float heat=0.;
    vec2 swirl=vec2(0.);
    float lift=step(1.5,Bank);
    for(int i=0;i<24;i++) {
        float h=clamp(p.y/Reach,0.,1.);
        float radius=Radius+Flare*p.y*(.55-.22*h);
        vec2 crossSection=p.xz/radius;
        float r2=dot(crossSection,crossSection);
        if(r2<3.5) {
            // Faster central stream, slower shearing boundary and downstream eddies.
            vec3 q=vec3(crossSection.x*2.8,h*11.5-time,crossSection.y*2.8);
            q.y+=r2*(.33+h*.58);
            float n=vapor(q)-.5;
            float grain=vapor(q*2.62+vec3(3.,Clock*3.,-1.))-.5;
            float fine=vapor(q*6.11+grain*1.4)-.5;
            float noise=n+.59*grain+.335*fine;
            float flow=vapor(q*vec3(3.2,.39,3.2)+vec3(.7,n,grain))-.5;
            // Stagger the shock cells across the clustered bells. Downstream the
            // individual streams coalesce and no longer pulse as a single bright ring.
            float ripple=vapor(vec3(crossSection*4.26,p.y*.44-Clock*2.06))-.5;
            float layer=(.32*grain+.26*fine+ripple+.31*flow);
            float cellPhase=6.283185*(p.y/(Radius*2.31+.11+Rare*.31));
            cellPhase+=layer*(.96+1.41*lift)+(.62+1.39*lift)*crossSection.x;
            cellPhase/=1.+.37*h+Rare*.28;
            float ringWave=sin(cellPhase+noise*.8-Clock*.45);
            float contrast=(1.-smoothstep(.09,.67,h))*(.795-.41*Rare)*(1.-.22*lift);
            float r=length(crossSection)*(1.+.165*ringWave*contrast);
            r=max(0.,r+(noise+.52*flow+.28*ripple)*(.035+.87*h));
            float compression=abs(cos(.5*cellPhase+.12*n));
            float sheet=exp(-19.*abs(r-.055-.62*compression));
            float diamond=exp(-4.5*r*r/(.16+.99*compression*compression));
            float core=1.-smoothstep(.44,1.02,r+h*.36);
            float hot=exp(-2.52*r*r);
            float tail=(1.-smoothstep(.136,1.,h+(noise+.69*flow+.39*ripple)*.42));
            tail*=1.-smoothstep(.865,1.,h);
            float mask=1.;
            if(h<.26) {
                float jets=nozzleMask(crossSection,h);
                mask=mix(.045+1.85*jets,1.,smoothstep(.015,.26,h));
            }
            float shock=pow(max(0.,.5+.5*cos(cellPhase-2.8*r+noise*.82)),3.)*contrast;
            vec3 blue=vec3(.255,.49,1.16);
            vec3 ice=vec3(.86,.937,1.);
            vec3 peach=vec3(1.,.47,.21);
            vec3 gold=vec3(1.,.265,.052);
            vec3 flame=mix(blue,ice,smoothstep(.029,.245,h+layer*.096));
            float heating=smoothstep(.142,.524,h+noise*.16+.094*ripple);
            flame=mix(flame,mix(peach,vec3(.48,.62,1.),Rare*.68),heating);
            float heatingBand=max(.06,.821+.66*noise+.88*flow+.29*grain+.27*fine+.61*ripple);
            float ember=smoothstep(.05,.31,h)*exp(-2.7*(r-.75)*(r-.75));
            vec3 edge=mix(gold,vec3(.43,.34,.95),Rare*.69);
            vec3 color=flame*(1.25*core+hot*.66)*heatingBand;
            color+=ice*hot*(shock*.83+mask*.58*(1.-smoothstep(.017,.158,h)));
            float thread=smoothstep(.045,.22,h)*max(0.,.35+layer+.67*flow-.24*noise);
            color+=mix(ice,peach,.65*heating)*thread*exp(-5.4*r*r)*(.88+.89*lift);
            color+=vec3(.48,.71,1.)*(1.58*sheet+1.03*diamond)*contrast;
            color+=vec3(1.,.84,.61)*max(0.,.55+flow)*diamond*.72;
            float perimeter=exp(-10.*abs(r-.88-.21*noise));
            color+=edge*perimeter*.95*smoothstep(.087,.37,h)*max(.1,.58+flow+grain);
            color+=edge*ember*(.064+.198*pressure+.106*lift)*max(.016,1.+noise*2.68+layer*.84);
            color+=blue*exp(-10.*abs(r-.87))*.69*(1.-smoothstep(.05,.31,h));
            float extinction=mask*tail*(.91+.32*grain)*(1.-smoothstep(1.22,1.78,r));
            float energy=stride/(2.*radius)*extinction;
            float gas=exp(-1.8*r*r)*tail;
            light+=color*energy;
            opacity+=energy*gas;
            float boundary=exp(-3.*(r-.98)*(r-.98))*smoothstep(.026,.30,h)*(1.-smoothstep(.54,.99,h));
            float density=boundary*stride/radius;
            heat+=density;
            swirl+=density*vec2(flow+fine+n,grain-.74*fine);
        }
        p+=ray*stride;
    }
    float flicker=1.+.041*sin(42.3*Clock)+.024*sin(73.5*Clock);
    float gain=sqrt(Power)*flicker;
    // Filmic roll-off keeps the white core and the coloured mixing layer separate.
    vec3 exposed=1.-exp(-light*gain*vec3(1.62,1.65,1.65));
    // Only refract scene pixels in the hot shear layer, before the HUD is drawn.
    if(heat+opacity<.0001 && length(light)<.0001) discard;
    vec2 distortion=clamp(swirl*4.15,vec2(-2.8),vec2(2.8))*pressure*gain;
    vec2 screenUV=(gl_FragCoord.xy+distortion*clamp(.00144/Pixel.y,.74,2.8))*Pixel.xy;
    vec3 back=texture2D(Backdrop,screenUV).rgb;
    vec3 radiant=exposed+back*exp(-opacity*gain*2.58);
    gl_FragColor=vec4(radiant,1.);
}
"""


# 分離時の蒸気と側面の短い噴射で立体ノイズを共有する。
VAPOUR_NOISE = """
float vapour(vec3 p) {
    vec3 i=floor(p),f=fract(p);
    f=f*f*(3.-2.*f);
    vec2 uv=i.xz+f.xz+vec2(37.,17.)*i.y;
    vec2 slice=texture2D(NoiseMap,(uv+.5)/512.,-10.).rg;
    return mix(slice.r,slice.g,f.y);
}
"""


CONE_FRAGMENT = (
    """
#version 120
varying vec3 position;
uniform sampler2D NoiseMap;
uniform vec3 Eye, Front, Axis, Vapor;
"""
    + VAPOUR_NOISE
    + """
void main() {
    vec3 ray=normalize(position-Eye);
    vec3 rel=Eye-Front;
    vec3 q=rel-.85*Axis;
    float nearT=-dot(q,ray);
    float root=nearT*nearT-dot(q,q)+2.89;
    if(root<0.) discard;
    float span=sqrt(root);
    float stride=2.*span/24.;
    float dither=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711,.00584))));
    vec3 p=rel+ray*(nearT-span+stride*(.25+.5*dither));
    float flow=Vapor.x*4.2;
    float alpha=0.;
    vec3 light=vec3(0.);
    vec3 sun=normalize(vec3(.90,1.,-1.44));
    for(int i=0;i<24;i++){
        float d=dot(p,Axis);
        if(d>0. && d<1.97){
            vec3 across=p-d*Axis;
            float r=length(across);
            if(r<.243)break;
            vec3 unit=across/max(.0001,r);
            vec3 advect=p*3.75-Axis*flow;
            float n=vapour(advect+.94*unit)-.5;
            float fine=vapour(advect*2.19+unit*1.72+vec3(n))-.5;
            float curl=vapour(advect*4.72+fine)-.5;
            float turb=n+.54*fine+.27*curl;
            float k=d+(.12+.31*d)*turb;
            float reach=.245+(.43+.28*Vapor.y)*k+.045*sin(k*8.+n*3.);
            float rim=(r-reach)/(.035+.20*d);
            float body=exp(-rim*rim*1.6)+.67*exp(-.38*(rim+.78)*(rim+.78));
            float plume=body*smoothstep(.0,.16,d)*(1.-smoothstep(.58,1.65,k));
            float fade=1.-smoothstep(1.28,1.82,d);
            float amount=clamp((.92+1.9*turb)*plume*fade*stride*2.21*Vapor.y,0.,1.);
            vec3 normal=normalize(unit-Axis*.62);
            float facing=.5+.5*dot(normal,sun);
            vec3 fog=mix(vec3(.52,.66,.78),vec3(1.,.99,.969),.33+.68*facing);
            light+=(1.-alpha)*amount*(fog+.12*turb);
            alpha+=(1.-alpha)*amount;
        }
        p+=ray*stride;
    }
    if(alpha<.005)discard;
    gl_FragColor=vec4(light/max(.005,alpha),alpha*mix(.74,.94,Vapor.z));
}
"""
)


CONDENSATION_FRAGMENT = (
    """
#version 120
varying vec2 uv;
uniform sampler2D NoiseMap;
uniform vec3 Swirl;
"""
    + VAPOUR_NOISE
    + """
void main(){
    float t=Swirl.x;
    float u=uv.x;
    float x=uv.y*2.-1.;
    vec3 p=vec3(7.*u-13.4*t+Swirl.z,2.1*x+Swirl.z,.63*t);
    float eddy=vapour(p)-.5;
    float fine=vapour(p*2.41+eddy)-.5;
    float ribbon=x+.67*u*eddy+.135*fine+.21*u*sin(u*8.9-10.3*t+Swirl.z);
    float opacity=exp(-4.2*ribbon*ribbon)*(.69+eddy*.88+fine*.44);
    opacity*=smoothstep(0.,.048,u)*(1.-smoothstep(.17,1.,u))*(1.-smoothstep(.65,1.,abs(x)));
    gl_FragColor=vec4(.88,.937,1.,opacity*Swirl.y*.83);
}
"""
)

CONTROL_GAS_FRAGMENT = (
    """
#version 120
varying vec3 position;
uniform sampler2D NoiseMap;
uniform vec3 Eye,Port,Axis,Pulse;
"""
    + VAPOUR_NOISE
    + """
void main() {
    float age=Pulse.x, power=Pulse.y;
    vec3 ray=normalize(position-Eye);
    vec3 delta=position-Port;
    // A finite jet with a fast leading edge and a detached, fading tail.
    float head=min(1.12,.028+age*2.43)*(.55+.45*power);
    float tail=max(.0,age-.35)*1.58;
    if(tail>=head) discard;
    vec3 closest=delta-ray*dot(delta,ray);
    float along=dot(closest,Axis);
    float look=dot(ray,Axis);
    float centre=clamp(along/max(.001,1.-look*look),tail,head);
    vec3 crossRay=closest+ray*(look*centre);
    float size=.045+.48*centre+.095*age;
    if(distance(crossRay,Axis*centre)>size+.04) discard;
    float stepSize=size*.125;
    vec3 p=crossRay-ray*(7.5*stepSize);
    float depth=0.;
    for(int i=0;i<16;i++,p+=ray*stepSize){
        float x=dot(p,Axis);
        if(x<0.||x>head)continue;
        float radius=.013+.215*x+.037*age;
        vec3 radial=p-Axis*x;
        vec3 q=radial*18.+Axis*(8.*x-14.*age)+Pulse.z;
        float curl=vapour(q)-.5;
        float fine=vapour(2.67*q+curl+vec3(.0,age*3.4,.0))-.5;
        float n=1.28*curl+.68*fine;
        float r=length(radial)/radius;
        float body=exp(-1.21*r*r)*max(.05,1.+n);
        float flow=(1.-smoothstep(.53*head,head,x+.11*x*n))*
                   smoothstep(tail-.016-.16*age,tail+.004,x+.08*x*n);
        depth+=body*flow*stepSize/(radius*(1.+4.8*x));
    }
    float alpha=(1.-exp(-1.7*depth))*sqrt(power);
    alpha*=smoothstep(0.,.036,age)*(1.-smoothstep(.36,1.,age));
    gl_FragColor=vec4(mix(vec3(.62,.75,.89),vec3(.99,1.,1.),alpha),alpha);
}
"""
)


# 段間リングの排気は上段の噴流と合流し、真空中で短時間だけ横に広がる。
STAGING_FRAGMENT = (
    """
#version 120
varying vec3 position;
uniform sampler2D NoiseMap;
uniform vec3 Eye,Centre,Axis,Stage;

"""
    + VAPOUR_NOISE
    + """
void main(){
    float age=Stage.x;
    float size=Stage.y;
    vec3 ray=normalize(position-Eye);
    vec3 body=position-Centre;
    vec3 nearPt=body-ray*dot(ray,body);
    float r2=size*size-dot(nearPt,nearPt);
    if(r2<=0.)discard;
    float halfSpan=sqrt(r2);
    float camera=dot(ray,Axis);
    float a=dot(nearPt,Axis);
    float b=halfSpan*abs(camera);
    if(abs(a)>b+.51*size)discard;
    float ds=2.*halfSpan/28.;
    float jitter=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711056,.00583715))));
    vec3 p=nearPt+ray*(ds*(.22+.56*jitter)-halfSpan);
    float light=0.;
    float vapor=0.;
    float trans=1.;
    float front=.22+4.37*age;
    for(int i=0;i<28;i++,p+=ray*ds) {
        float y=dot(p,Axis);
        vec3 side=p-y*Axis;
        float radial=length(side);
        if(radial<.216 && y<.105)break;
        float radius=max(.0,radial-.19);
        float height=.024+.23*radius+.05*age;
        float lateral=(y+.18*radius-.075*age)/height;
        if(abs(lateral)>2.75)continue;
        vec3 flow=side/max(.02,radial);
        vec3 q=vec3(flow.x*5.2,lateral*1.12+radius*3.6-age*13.2,flow.z*5.2);
        float n=vapour(q)-.5;
        float fine=vapour(2.37*q+vec3(.71,age*2.,1.48))-.5;
        float jets=.57+.43*cos(24.*atan(side.x,side.z)+.86*n);
        float local=lateral+.75*n+.32*fine;
        float envelope=exp(-1.37*local*local);
        float strength=clamp(1.+2.17*n+1.45*fine,.06,2.);
        float wave=1.-smoothstep(front*.59,front*1.1,radial-.21*n);
        wave*=1.-smoothstep(.62,1.,length(p)/size);
        float density=strength*envelope*wave;
        float gap=max(.0,age-.216)*2.1;
        density*=smoothstep(gap-.18,gap+.22,radial);
        float lum=density*(.09+.08*jets)/(.023+radius*radius);
        light+=lum*trans*ds;
        float cell=1.-exp(-density*ds*.86);
        vapor+=cell*trans*(1.-smoothstep(.51,2.4,radius));
        trans*=1.-cell;
    }
    float ignition=Stage.z;
    vec3 hot=vec3(1.,.554,.24)*light*1.77*ignition;
    vec3 silver=vec3(.74,.871,1.)*vapor*(1.-smoothstep(.38,1.19,age));
    vec3 radiance=1.-exp(-hot-silver*.76);
    gl_FragColor=vec4(radiance,clamp(.27*vapor+.32*light,0.,.91)*ignition);
}
"""
)


# 風向に沿う周期波の勾配・高さ・波頂の曲率を、波長ごとの位相速度で重ねる。
# 近景・球面ともに東と南が正、波の計算は m 単位。ミップマップで遠くのさざ波を平均化する。
PACIFIC_GLSL = """
uniform sampler2D Swell;
const mat2 tiltSea = mat2(.97,.243,-.243,.97);
const mat2 crossSea = mat2(.766,-.643,.643,.766);

vec3 pacific(vec3 tint, vec2 metres, vec3 N, vec3 V, float t, float km, float shore, out float crest) {
    vec3 L=normalize(vec3(.90,1.,-1.44));
    vec2 wind=vec2(.938,-.342);
    vec2 u=metres+vec2(.35,-.11)*t;
    float viewCos=clamp(dot(V,N),.0,1.);
    vec4 bands=texture2D(Swell,tiltSea*u/4360.+t*.0026*wind);
    vec4 sea=texture2D(Swell,u/1540.+t*.0066*wind);
    vec4 large=texture2D(Swell,tiltSea*metres/456.+t*.0121*wind+sea.rg*.045);
    vec4 medium=texture2D(Swell,crossSea*metres/128.+t*.0229*wind+large.rg*.021);
    vec4 ripple=texture2D(Swell,metres/47.+t*.039*wind+medium.rg*.024);
    vec4 small=texture2D(Swell,crossSea*metres/11.41+t*.077*wind+ripple.rg*.026);
    vec4 hairs=texture2D(Swell,tiltSea*metres/3.68+t*.14*wind+small.rg*.018);
    float rough=.68+.44*bands.b+.43*(sea.g-.5);
    vec2 slope=.093*(sea.rg-.5)+.173*vec2(dot(tiltSea[0],large.rg-.5),dot(tiltSea[1],large.rg-.5))
        +.252*vec2(dot(crossSea[0],medium.rg-.5),dot(crossSea[1],medium.rg-.5))
        +.264*(ripple.rg-.5)+.22*(small.rg-.5)+.19*(hairs.rg-.5);
    vec3 n=normalize(N-vec3(slope.x,0.,slope.y)*rough);
    float nv=clamp(dot(n,V),.0,1.);
    vec3 ray=reflect(-V,n);
    float fine=1.-smoothstep(3.,24.,km);
    float grazing=pow(1.-nv,4.6);
    float fresnel=.032+.87*grazing;
    // Broad sky reflection, then the narrower reflection of individual facets.
    float clouds=smoothstep(.34,.73,bands.r+.39*(sea.g-.5));
    vec3 horizon=mix(vec3(.55,.727,.856),vec3(.872,.879,.836),clouds*.65);
    vec3 sky=mix(horizon,vec3(.156,.374,.672),smoothstep(.0,.88,ray.y));
    float light=max(.0, dot(ray,L));
    sky+=vec3(.86,.78,.65)*pow(light,8.)*.51;
    vec3 col=mix(tint,sky,clamp(fresnel*.64+.042,0.,1.));
    float slopeLight=dot(n,L)-dot(N,L);
    col+=vec3(.074,.187,.192)*slopeLight;
    float ridges=.18*(sea.b-.5)+.21*(large.b-.5)+.22*(medium.b-.5)+.29*(ripple.b-.5)+.10*(small.b-.5);
    col+=vec3(.154,.263,.278)*ridges*rough;
    // Slope-dependent highlights. Fine glints merge into a broad path at altitude.
    vec3 halfDir=normalize(L+V);
    float nh=clamp(dot(n,halfDir),0.,1.);
    float variance=mix(.0033,.00062,fine)*(.72+.74*bands.g);
    float denom=1.-nh*nh*(1.-variance);
    float specular=variance*variance/max(.0000001,denom*denom);
    float flicker=smoothstep(.37,.65,.42*small.a+.33*medium.b+.25*ripple.r);
    float glitter=specular*(.41+2.05*flicker)*(1.-.42*shore);
    float spark=glitter+pow(light,942.)*.48+pow(light,123.)*.24;
    float gleam=pow(light,29.)*.049+pow(light,5.)*.019;
    col+=vec3(1.,.957,.87)*(gleam+spark*mix(.59,1.,fine))*(.58+.62*sea.b);
    float steep=.39*medium.a+.29*large.a+.23*ripple.a+.09*small.a;
    float white=smoothstep(.644,.753,steep+.069*(sea.b-.5))*(.42+.58*small.a);
    white+=.49*smoothstep(.732,.89,.61*sea.a+.39*large.a)*(.51+.6*medium.r);
    white+=.31*smoothstep(.73,.872,.68*ripple.a+.32*small.a)*smoothstep(.39,.63,medium.b);
    crest=clamp(white*(.54+.63*rough)*(.68+.4*shore),0.,1.);
    float streaks=smoothstep(.57,.77,.58*sea.a+.42*bands.r);
    col+=vec3(.071,.134,.14)*streaks*(.5+.65*large.a)*fine;
    // A patch of white water breaks into smaller streaks on the downwind face.
    float scour=abs(.55*medium.a+.24*ripple.g+.21*small.r-.57);
    float froth=smoothstep(.64,.80,large.a+.21*(sea.b-.52))*(1.-smoothstep(.01,.16,scour));
    float breaker=smoothstep(.659,.81,.66*medium.a+.34*ripple.a)*rough;
    crest=clamp(crest*1.16+(.35*froth+.44*breaker)*fine,0.,1.);
    col+=vec3(.029,.066,.066)*shore*(1.-grazing)*smoothstep(.43,.66,ridges+.47);
    col=mix(col,vec3(.822,.9,.922),crest*(.72+.19*viewCos));
    return max(col,vec3(0.));
}
"""


# 浅瀬を通る光、風で乱れる反射、遠くの空気のかすみを重ねる。
WATER_VERTEX = """
#version 120
uniform float Clock;
varying vec3 p;
void main() {
    p=gl_Vertex.xyz;
    // Displace the coastal mesh, keeping the far edge below the spherical background.
    vec2 w=p.xz;
    float a=dot(w,vec2(1.361,-.383))+Clock*1.31;
    float b=dot(w,vec2(.998,.669))+Clock*1.17;
    float c=dot(w,vec2(2.943,-1.34))+Clock*1.95;
    float openSea=1.-smoothstep(54.,145.,length(w));
    p.y+=(.043*sin(a)+.025*sin(b)+.013*sin(c)-.004*cos(2.*a))*openSea;
    p.xz+=openSea*(.029*cos(a)*vec2(.96,-.27)+.016*cos(b)*vec2(.83,.56));
    gl_Position=gl_ModelViewProjectionMatrix*vec4(p,1.);
}
"""
WATER_FRAGMENT = (
    """
#version 120
uniform sampler2D Sea,NoiseMap,Chart;
uniform vec3 Eye;
uniform float Clock;
varying vec3 p;
"""
    + PACIFIC_GLSL
    + """
void main(){
    vec2 q=p.xz;
    vec3 delta=Eye-p;
    float d=length(delta);
    float opacity=(1.-smoothstep(78.,163.,length(q)))*(1.-smoothstep(110.,468.,d));
    if (opacity<.001) discard;
    vec3 V=normalize(delta);
    vec2 wind=vec2(.73,-.22)*Clock;
    vec4 chart=texture2D(Chart,.5+q/384.);
    vec4 banks=texture2D(NoiseMap,(q*.173+vec2(23.,3.))/512.);
    vec4 pools=texture2D(NoiseMap,(q*1.27+2.4*banks.ag)/512.);
    vec4 fleck=texture2D(NoiseMap,(q*vec2(6.8,9.41)+wind+.69*pools.ba)/512.);
    vec4 fine=texture2D(NoiseMap,(q*vec2(28.,35.)+wind*3.1)/512.);
    vec4 sea=texture2D(Sea, q*vec2(.083,.126)+.041*wind);
    float edge=(chart.r-.5)*48.+.14*sin(.88*q.x+1.47*q.y)+.055*sin(2.27*q.x-1.1*q.y);
    float sandbar=(chart.g-.5)*121.25;
    opacity*=smoothstep(-.53,.23,edge);
    if(opacity<.001) discard;
    float shoal=max(.0,.52*edge+.48*sandbar);
    float reef=.57*banks.r+.28*pools.g+.15*fleck.a;
    float drift=sin(.71*shoal+.25*edge+2.7*banks.a+1.65*pools.r);
    float shallow=1.-smoothstep(.28,17.4,shoal*(.67+.69*banks.b)+.61*drift+.18*(pools.a-.5));
    float pale=1.-smoothstep(.18,4.1,edge+.71*drift);
    vec3 bed=mix(vec3(.006,.103,.169),vec3(.016,.29,.352),.37+.32*banks.z+.31*banks.r);
    vec3 sand=mix(vec3(.019,.268,.283),vec3(.117,.601,.567),smoothstep(.21,.76,reef+.14*drift));
    sand+=vec3(.245,.141,.087)*pale+.071*(chart.a-.5);
    bed=mix(bed,sand,shallow);
    bed*=.936+.064*drift+.217*(pools.x-.5)*shallow;
    float caps;
    vec3 base=pacific(bed,q*8.,vec3(0.,1.,0.),V,Clock,d*.008,shallow,caps);
    // Wave fronts slow and fold as they approach the beach. Foam lingers behind the lip.
    float bars=2.56*sqrt(.25+max(.0,edge)*1.8)+1.08*sqrt(.1+max(.0,sandbar));
    vec2 along=vec2(q.x-.27*q.y,q.y+.33*q.x);
    float roll=.51*sin(.74*along.x-.26*along.y+Clock*.33);
    float warp=1.33*(banks.g-.5)+1.13*(pools.a-.5)+.41*(fleck.g-.5);
    float waves=2.5*bars+Clock*1.43+roll+warp;
    float second=1.29*bars+Clock*.94-.38*along.y+.42*sin(.35*along.x+Clock*.25);
    float crest=.5+.5*cos(waves);
    float swell=.5+.5*cos(second);
    float trail=.5+.5*cos(waves-1.13);
    float foamF=.29*fleck.g+.28*fine.w+.28*pools.r+.15*banks.x;
    float spray=smoothstep(.21,.62,foamF+.21*(sea.g-.18));
    float rip=smoothstep(.13,.66,.29*pools.g+.31*banks.a+.4*swell);
    float breaker=smoothstep(.77,.997,crest+.16*(foamF-.5))*(.48+.49*spray);
    breaker+=.51*smoothstep(.52,.99,trail)*smoothstep(.32,.70,foamF+.06*sea.r);
    breaker+=.56*smoothstep(.86,1.01,swell+.21*(fleck.b-.43))*spray;
    float reefs=1.-smoothstep(.54,7.01,edge+2.41*(banks.y-.51)-.59*drift);
    float wet=edge-.15+.31*sin(Clock*1.2+q.y*.82)+.49*(fleck.y-.5)+.18*roll;
    float froth=1.-smoothstep(.014,1.31,abs(wet));
    float windward=texture2D(Chart,.5+(q+vec2(1.68,-.54))/384.).r-chart.r;
    float exposure=.39+.61*smoothstep(-.018,.026,windward);
    float bubble=smoothstep(.23,.64,.76*fine.g+.24*fleck.r);
    float lace=(.55+.45*bubble)*(.75+.44*spray);
    float foam=clamp((breaker*reefs*exposure*(.24+.76*rip)+froth*(.44+.36*exposure))*lace,0.,.98);
    float wash=reefs*exposure*spray*(1.-smoothstep(1.2,6.8,edge));
    base+=vec3(.049,.126,.104)*wash*(.3+.7*trail);
    vec3 white=vec3(.837,.948,.966)*(.92+.12*fine.g+.16*(pools.a-.39));
    base=mix(base,white,foam);
    float mist=1.-exp(-.00295*max(.0,d-13.));
    base=mix(base,vec3(.343,.55,.678),mist*.55);
    gl_FragColor=vec4(base,opacity);
}
"""
)

# 逆光でも機体と地面を見分けやすくするため、空から回り込む青い光を残す。
SITE_VERTEX = """
#version 120
uniform vec3 Eye,Right,Up,Forward;
varying vec3 crown;
varying vec3 worldPt,normal;
varying vec4 paint;
vec3 toWorld(vec3 p) {return Right*p.x + Up*p.y - Forward*p.z;}
void main() {
    worldPt=Eye+toWorld((gl_ModelViewMatrix*gl_Vertex).xyz);
    normal=toWorld(gl_NormalMatrix*gl_Normal);
    paint=gl_Color;
    gl_Position=ftransform();
    crown=vec3(0.);
    if (paint.a>.276 && paint.a<.32) {
        vec2 edge=gl_Normal.xy;
        vec2 uv=sign(edge);
        crown=vec3(uv,abs(edge.x));
        worldPt+=Right*edge.x+Up*edge.y;
        normal=gl_Vertex.xyz;
        vec4 pt=gl_ModelViewMatrix*gl_Vertex;
        pt.xy+=edge;
        gl_Position=gl_ProjectionMatrix*pt;
    }
}
"""
SITE_FRAGMENT = """
#version 120
uniform sampler2D Concrete,Steel,NoiseMap;
uniform sampler2D Habitat;
uniform sampler2DShadow Shade;
uniform vec3 Eye,Pad,Flame,Impact,Shock;
uniform float Clock,Power,HasShadows,Wet,ImpactAge,SmokeGridOn;
uniform float LiftTime;
uniform sampler3D SmokeField;
varying vec3 crown;
uniform vec3 Up,Right;
varying vec3 worldPt,normal;
varying vec4 paint;

float servicePath(vec2 p,vec2 a,vec2 b) {
    vec2 d=b-a;
    return length(p-a-d*clamp(dot(p-a,d)/dot(d,d),0.,1.));
}
float band(float v,float width) {
    float w=max(.0006,fwidth(v));
    return 1.-smoothstep(width*.5,width*.5+w,abs(v));
}
float shadow(vec3 p,vec3 n,float d) {
    if(HasShadows<.5) return 1.;
    vec3 point=p-vec3(-3.,Pad.y,0.)+n*.015;
    vec2 uv=.5+(point.xz-vec2(.90,-1.44)*point.y)/48.;
    if(min(uv.x,uv.y)<.002 || max(uv.x,uv.y)>.998) return 1.;
    float depth=(12.-point.y-.026-.017*(1.-d))/16.;
    vec2 q=vec2(.00031,.00018);
    return .25*(shadow2D(Shade,vec3(uv+q,depth)).r + shadow2D(Shade,vec3(uv-q,depth)).r
               +shadow2D(Shade,vec3(uv+vec2(-q.y,q.x),depth)).r
               +shadow2D(Shade,vec3(uv+vec2(q.y,-q.x),depth)).r);
}
void main() {
    vec3 p=worldPt;
    vec3 n=normalize(normal);
    vec3 v=normalize(Eye-p);
    vec3 light=normalize(vec3(.90,1.,-1.44));
    vec3 r=reflect(-v,n);
    vec2 uv=p.xz + p.y*vec2(.64,.87);
    vec2 ground=p.xz;
    vec2 mount=ground-Pad.xz;
    float range=length(Eye-p);
    float key=max(dot(n,light),0.);
    float amb=clamp(.56+.44*n.y,0.,1.);
    float mat=paint.a;
    vec3 c=paint.rgb;
    float shine=0.;
    float occlusion=1.;
    float puddle=0.;
    float damp=0.;
    float a=texture2D(Concrete,uv*.208).r;
    float b=texture2D(Concrete,p.xz*.060+vec2(.42,.12)).r;
    float grain=texture2D(Steel,vec2(p.x*.27+p.z*.31,p.y*.38-p.z*.03)).r-.687;
    if(mat>.77) {
        float metal=step(.93,mat);
        float oxidation=texture2D(Concrete,vec2(p.x+p.z, p.y*.22)*1.223).r-.446;
        c*=1.005 + (a-.445)*.43+grain*.91+oxidation*.42;
        float rim=pow(max(0.,1.-abs(dot(n,v))),3.);
        shine=(.13+.53*metal)*pow(max(0.,dot(r,light)),32.)+.12*rim;
        shine+=metal*.173*smoothstep(-.43,.84,r.y);
        shine+=metal*.087*pow(max(0.,dot(r,normalize(vec3(-.94,.22,-.66)))),11.);
        c=mix(c,c*vec3(.91,.96,1.08),metal*.63);
        float runs=texture2D(Concrete,vec2((p.x-p.z)*2.3,p.y*.113)).r-.454;
        float rust=smoothstep(.075,.281,runs+.44*oxidation+.28*grain);
        rust*=.19+.69*(1.-smoothstep(.11,2.,p.y-Pad.y));
        c=mix(c,vec3(.276,.153,.093),rust*(.78-.27*metal));
        shine*=1.-rust*.67;
        float tower=1.-smoothstep(.54,1.14,length(p.xz-vec2(-3.625,0.)));
        occlusion*=1.-.31*tower*(.52-.48*n.y);
        if(p.y<Pad.y+1.1) {
            float soot=1.-smoothstep(.23,1.21,length(mount)+grain*.69+oxidation*.53);
            c*=1.-soot*.47;
            shine*=1.-soot*.56;
            c+=vec3(.062,.029,.008)*soot;
            occlusion=.71+.29*smoothstep(.0,.23,p.y-Pad.y);
        } else if(metal<.5 && p.x< -9. && p.z< -4.) {
            c*=1.-.16*(1.-smoothstep(.71,2.24,p.y-Pad.y));
        }
    } else if(mat>.62) {
        float dirt=texture2D(Concrete,uv*1.66).r;
        c*=.605+.73*a+.28*(b-.45)+grain*.48+(dirt-.459)*.62;
        occlusion=.73+.27*smoothstep(.0,.35,p.y-Pad.y);
    } else if(mat>.48) {
        float pulse=.36+.64*smoothstep(.21,.69,cos(Clock*3.6));
        gl_FragColor=vec4(c*(c.b<.15?pulse*1.8:1.14),1.);
        return;
    } else if(mat>.32) {
        vec2 slabs=vec2(ground.x+.61,ground.y-.15)/1.17;
        vec2 d=abs(fract(slabs)-.5);
        float joint=max(band(d.x,.009),band(d.y,.009));
        float p1=length(mount);
        float p2=length(ground-vec2(-3.625,0.));
        float p3=length(ground);
        float grit=texture2D(Concrete,ground*.39).r;
        float streak=texture2D(Concrete,ground*vec2(.042,.57)).r;
        float slabTone=fract(41.137*fract(dot(floor(slabs+.5),vec2(.396,.723))));
        float dirt=texture2D(Concrete,ground*.947).r-.445;
        float markings=texture2D(Concrete,ground*vec2(.023,.039)).r-.447;
        c=vec3(.692,.673,.625)*(.476+.61*a+.358*b+.568*(grit-.46)+.39*(streak-.43));
        c*=.927+.129*slabTone+.467*dirt+.51*markings;
        float pits=texture2D(NoiseMap,(ground*12.8+3.)/512.).r-.5;
        float oils=texture2D(NoiseMap,(ground*1.698-19.)/512.).g-.5;
        float coarse=texture2D(Concrete,ground*2.15).r-.46;
        float gritLine=band(max(d.x,d.y)-.012,.014);
        float slabEdge=1.-smoothstep(.018,.066,min(d.x,d.y));
        float edgeDirt=clamp(.164+2.44*dirt+1.18*coarse+.29*pits,.0,.66);
        c*=1.-(.21+.08*pits)*joint-.31*edgeDirt*slabEdge+.055*gritLine;
        // Blast deposits collect along the lee sides of the six mount legs.
        float az=atan(mount.y,mount.x);
        float soot=.71+.26*cos(az*6.+oils*1.96)+.11*sin(az*17.+.8*p1);
        float scorch=(1.-smoothstep(.66,2.5,p1+.42*oils-.23*pits))*soot;
        scorch+=.79*(1.-smoothstep(.09,1.48,p3+.39*pits+.54*oils));
        c*=1.-vec3(.405,.451,.489)*scorch;
        float spread=1.-smoothstep(1.32,6.08,p1+.65*oils+.31*pits);
        float pool=.395+.32*oils+.19*pits+.93*markings+.43*coarse;
        damp=smoothstep(.223,.551,pool)*spread*Wet;
        puddle=smoothstep(.439,.561,pool+.056*slabEdge)*spread*Wet;
        c*=1.-vec3(.347,.318,.29)*damp;
        c*=1.-.57*(1.-smoothstep(.87,1.79,p1+(a-.53)*1.3));
        c*=1.-.19*(1.-smoothstep(.61,1.88,p3+(b-.43)*1.9));
        float pale=band(p1-1.64,.041)+band(abs(ground.y-3.56),.028);
        float yellow=band(p1-1.79,.056);
        float danger=band(ground.y+2.49,.251)*step(0.,sin((ground.x+ground.y)*24.));
        yellow+=danger*step(-8.15,ground.x)*step(ground.x,-3.18);
        float tyre=abs(abs(p1-2.379)-.141);
        float curving=(1.-smoothstep(.013,.083,tyre))*smoothstep(-1.86,1.16,-mount.x);
        float straight=band(abs(ground.x+11.82)-.271,.091)+band(abs(ground.x-8.27)-.268,.116);
        float abrasion=clamp(.81+1.92*dirt+markings,0.,1.);
        c*=1.-.18*curving*abrasion-.118*straight*smoothstep(-2.,3.,ground.y)*abrasion;
        c=mix(c,vec3(.88,.85,.78),clamp(pale*abrasion,0.,1.));
        c=mix(c,vec3(.92,.61,.154),clamp(yellow*abrasion,0.,1.));
        float tracks=abs(abs(ground.y+.183-.174*ground.x+.064*ground.x*ground.x)-.112);
        float arc=smoothstep(-11.,-5.5,ground.x)*(1.-smoothstep(3.42,5.68,ground.x));
        c*=1.-(.078+.27*coarse)*arc*(1.-smoothstep(.015,.082,tracks));
        float tank=length(vec2(mod(ground.x+17.155,1.61)-.805,ground.y+5.08));
        float occ=min(min(p1-1.,p2-.83),tank+.29*max(0.,abs(ground.x+13.13)-3.24));
        occlusion=.58+.42*smoothstep(.01,1.,occ);
        shine=.045*pow(max(0.,dot(r,light)),7.);
    } else if(mat>.276) {
        vec2 leaf=normal.xz*vec2(29.44,30.32)+crown.xy*vec2(3.3,3.87);
        vec4 twig=texture2D(NoiseMap,leaf/512.,-.5);
        vec4 shoot=texture2D(NoiseMap,(leaf*2.916+.67*twig.rg)/512.,-.42);
        vec4 dust=texture2D(NoiseMap,(leaf*7.33+.9*shoot.rb)/512.,-.3);
        float noise=.33*twig.b+.41*shoot.g+.26*dust.x;
        float rim=dot(crown.xy,crown.xy);
        float rough=mat>.295?1.333:.62;
        if (rim>.73+(noise-.5)*rough) discard;
        float cap=sqrt(max(0.,1.-rim));
        n=normalize(Right*crown.x+Up*crown.y+v*cap);
        p+=v*cap*crown.z;
        key=max(.0,dot(n,light));
        r=reflect(-v,n);
        if(mat>.295) {
            c*=.34+1.04*noise+.28*shoot.r+.173*(twig.b-.5);
            c+=vec3(.093,.089,.026)*smoothstep(.4,.73,noise)*key;
            key=max(.0,.899*key+.287*(dust.g-.5)+.423*(shoot.b-.5));
            occlusion=(.79+.21*n.y)*(.85+.15*cap);
        } else {
            c*=.43+.79*noise+.42*shoot.r;
            c*=.41+.59*smoothstep(.0,.24,p.y+6.17);
            shine=.147*pow(max(.0,dot(r,light)),17.);
        }
    } else if(mat>.17) {
        vec2 hUV=.5+p.xz/204.8;
        vec4 habitat=texture2D(Habitat,hUV,-.46);
        vec2 xz=p.xz;
        vec4 grazing=texture2D(NoiseMap,(xz*.73+32.31)/512.);
        vec4 brush=texture2D(NoiseMap,(xz*3.42+.68*grazing.xy)/512.);
        vec4 leaves=texture2D(NoiseMap,(xz*13.56+1.67*brush.zw)/512.,-.31);
        vec4 sand=texture2D(NoiseMap,(xz*47.+.8*leaves.rb)/512.,-.21);
        float grainN=.32*brush.g+.39*leaves.r+.29*sand.b;
        float bed=p.y+6.18;
        float cover=habitat.g+.149*(brush.r-.5)+.091*(leaves.r-.5);
        float luma=habitat.b;
        float foliage=smoothstep(.49,.79,cover);
        float growth=smoothstep(.13,.51,cover);
        float crag=1.-smoothstep(.555,.913,n.y);
        float clearing=max(max(-xz.x-20.,xz.x-14.),abs(xz.y)-8.4);
        clearing=min(clearing,max(abs(xz.x+67.)-14.86,abs(xz.y-1.6)-11.68));
        clearing=min(clearing,max(abs(xz.y-5.8)-1.14,max(-xz.x-82.,xz.x+15.)));
        vec3 forest=mix(vec3(.040,.094,.068),vec3(.21,.276,.118),.46*grazing.r+.34*brush.a+.2*leaves.g);
        vec3 grass=mix(vec3(.175,.242,.096),vec3(.497,.461,.244),smoothstep(.22,.78,.42*grazing.z+.42*luma+.16*brush.g));
        vec3 bare=mix(vec3(.212,.189,.162),vec3(.56,.512,.406),smoothstep(.13,.81,luma+.17*brush.b));
        c=mix(mix(bare,grass,growth),forest,foliage);
        c*=.77+.81*luma+.36*(grazing.g-.5);
        c*=1.+(grainN-.5)*(.9+.65*foliage)+(brush.r-.5)*.23;
        // Break up the wet rock line with slope and grain.
        vec2 rockUV=xz*vec2(3.7,1.5)+p.y*vec2(1.3,7.5)+brush.rb*.14;
        vec4 rock=texture2D(NoiseMap,rockUV/512.);
        float strata=.31*leaves.g+.19*sand.r+.50*rock.x;
        float rockBand=smoothstep(.27,.79,crag+.29*strata+.18*grazing.g)*(1.-.96*foliage);
        float grassy=smoothstep(.52,1.5,bed+.14*brush.x)*(1.-foliage);
        float cut=sin(.36*xz.x+2.77*xz.y);
        float field=smoothstep(.11,.75,.41*grazing.g+.43*luma+.19*brush.b+.071*cut);
        vec3 turf=mix(vec3(.135,.236,.122),vec3(.404,.413,.204),field);
        turf*=.74+.32*grainN+.18*leaves.g+.11*(sand.a-.5);
        c=mix(c,turf,grassy*(.68+.22*(1.-growth)));
        c=mix(c,forest*(.71+.55*grainN+.42*(leaves.b-.5)),.62*foliage);
        vec3 basalt=mix(vec3(.116,.118,.11),vec3(.481,.439,.373),strata);
        basalt*=1.+.46*(sand.a-.5)+.28*(leaves.x-.5);
        float shore=1.-smoothstep(.14,.74,bed+.04*(leaves.g-.5)+.28*(brush.b-.5));
        vec3 dune=vec3(.817,.718,.556)*(.83+.23*grainN+.21*(sand.r-.5));
        c=mix(c,dune,shore*(1.-foliage));
        c=mix(c,basalt,rockBand*smoothstep(.31,2.3,clearing));
        c*=.52+.48*smoothstep(.031,.216,bed+.054*(sand.g-.5));
        // Gravel shoulders and a narrow drainage ditch.
        float path=1.-smoothstep(.29,.50,clearing+.064*(sand.x-.5));
        float gutter=1.-smoothstep(.04,.27,abs(clearing-.96));
        float gravel=.49*sand.r+.21*leaves.r+.30*a;
        c=mix(c,vec3(.437,.421,.372)*(.37+1.29*gravel),path);
        c*=1.-.45*gutter;
        occlusion=(.43+.57*habitat.a)*(.87+.23*leaves.g);
        key=mix(key,max(.0, .47+.31*n.x-.43*n.z),.6*foliage);
        key*=.58+.42*habitat.a;
        c*=.86+.14*smoothstep(.05,.48,clearing);
        // Access loop, narrow shoulders and covered drains around the tank farm.
        if (xz.y<6. && xz.x<13. && xz.x> -63. && xz.y> -26.) {
            float street=servicePath(xz,vec2(-56.,-4.6),vec2(-44.,-4.6));
            street=min(street,servicePath(xz,vec2(-44.,-4.6),vec2(-39.,-9.6)));
            street=min(street,servicePath(xz,vec2(-39.,-9.6),vec2(-39.,-20.4)));
            street=min(street,servicePath(xz,vec2(-39.,-20.4),vec2(-34.6,-24.8)));
            street=min(street,servicePath(xz,vec2(-34.6,-24.8),vec2(-23.,-24.8)));
            street=min(street,servicePath(xz,vec2(-23.,-24.8),vec2(-15.,-16.8)));
            street=min(street,servicePath(xz,vec2(-15.,-16.8),vec2(-15.,-7.9)));
            street=min(street,servicePath(xz,vec2(-27.,-24.8),vec2(-27.,5.7)));
            float verge=street+.034*(sand.r-.5);
            float pix=min(.18,fwidth(street));
            float trail=1.-smoothstep(.31-pix,.324+pix,verge);
            float gravel=1.-smoothstep(.36,.69,verge+.137*(leaves.b-.5));
            c=mix(c,vec3(.42,.415,.337)*(.62+.74*grainN),gravel);
            c=mix(c,vec3(.249,.249,.234)*(.69+.49*grainN+.21*brush.r),trail);
            c+=vec3(.23)*band(street-.27,.028)*trail;
        }

    } else if(mat<.06) {
        occlusion=.82+.28*b;
    } else {
        c*=.94+.32*(a-.44)+.31*(b-.46);
        c*=1.-.24*band(abs(ground.y-5.8)-.31,.11);
    }
    float shade=shadow(p,n,key);
    vec3 skylight=vec3(.433,.513,.601)*(.48+.52*amb);
    vec3 fill=vec3(.165,.15,.114)*(.70-.48*n.y);
    if (LiftTime>.0 && LiftTime<5.9) {
        float t=LiftTime;
        float full=smoothstep(.0,.33,t)*(1.-smoothstep(3.62,5.9,t));
        float rim=2.11+10.5*pow(t,.763);
        float high=.57+4.06*pow(t,.797);
        float offset=high*.46-(p.y-Pad.y);
        vec2 uv=(mount+vec2(.9,-1.44)*offset+vec2(.64,.62)*t)/rim;
        vec4 grooves=texture2D(NoiseMap,(uv*8.4+vec2(t*.54,14.7))/512.);
        float ash=length(uv*vec2(1.02,1.21))+.17*(grooves.z-.5);
        float penumbra=full*(1.-smoothstep(.49,1.19,ash))*smoothstep(-high*.49,high*.5,offset);
        shade*=1.-penumbra*.71;
        skylight*=1.-penumbra*.19;
    }
    vec3 colour=c*(skylight+fill+vec3(1.064,.933,.734)*key*shade);
    colour+=shine*(.26+.74*shade)*vec3(.89,.94,1.);
    colour*=occlusion;
    if(puddle>.002) {
        // Rough water film reflects the sky and the silhouettes of the gantry and vehicle.
        vec2 xr=normalize(r.xz+vec2(.0001));
        vec2 offset=vec2(-3.625,0.)-ground;
        float height=max(.01,r.y)/max(.01,length(r.xz));
        float t=max(.0,dot(offset,xr));
        float column=1.-smoothstep(.35,1.23,length(offset-xr*t)+1.9*grain);
        column*=1.-smoothstep(7.51,9.44,t*height);
        offset=Flame.xz-ground;
        t=max(.0,dot(offset,xr));
        float airframe=1.-smoothstep(.088,.519,length(offset-xr*t)+1.1*grain);
        airframe*=smoothstep(-.28,.24,t*height-Flame.y+Pad.y);
        airframe*=1.-smoothstep(5.78,6.83,t*height-Flame.y+Pad.y);
        vec3 glint=mix(vec3(.75,.827,.901),vec3(.329,.547,.732),smoothstep(.021,.82,r.y));
        glint*=1.-.79*column;
        glint=mix(glint,vec3(.54,.59,.63),airframe);
        float fresnel=.113+.827*pow(1.-clamp(dot(n,v),0.,1.),4.);
        colour=mix(colour,glint,puddle*fresnel);
    }
    if(Power>.001){
        vec3 toFire=Flame-p;
        float splash=.19+max(0.,dot(n,normalize(toFire)));
        float reflection=pow(max(0.,dot(r,normalize(toFire))),mix(10.,41.,puddle));
        float flicker=.967+.062*sin(Clock*41.)-.043*sin(Clock*83.);
        float glow=Power*flicker/(.69+dot(toFire,toFire)*.65);
        vec3 ember=vec3(1.,.435,.151);
        vec3 gleam=vec3(1.,.781,.42)*reflection*(.21+.77*shine+3.1*puddle);
        colour+=(ember*splash*(.73+.46*grain+.34*a)+gleam)*glow;
    }
    if(Impact.z>.0){
        vec2 offset=p.xz-Impact.xy;
        float k=length(offset);
        float radius=Impact.z;
        float normalized=k/max(.001,radius);
        float dirt=texture2D(Concrete,p.xz*.714).r-.46;
        float burns=texture2D(NoiseMap,p.xz*4.56/512.).g-.5;
        float reach=1.-smoothstep(.87,2.67,normalized+.74*dirt+.28*burns);
        float height=max(0.,p.y-Pad.y);
        // The top of the slab opens onto a separate, irregular 3D depression.
        if(mat>.32 && mat<.48 && normalized<.77 && height<.03)discard;
        if(height<.053 && normalized<4.6){
            float az=atan(offset.y,offset.x);
            vec2 cells=texture2D(NoiseMap,p.xz*vec2(9.,12.)/512.).rg;
            float kink=.441*burns+.193*dirt+.296*(cells.x-.51);
            float rift=sin(az*12.+sin(az*7.+.23)*2.3+2.2*kink+sin(k*8.)*.21);
            float line=1.-smoothstep(.018,.089+min(.18,fwidth(rift)*.37),abs(rift)*max(.48,normalized*.68));
            float split=(1.-smoothstep(1.13,3.82,normalized+.69*sin(az*7.)))*smoothstep(.23,.47,cells.y+.19);
            float hot=1.-smoothstep(.21,1.24,normalized+.4*burns);
            float chips=smoothstep(.51,.73,.46*cells.y+.32*cells.x+.22*(burns+.5));
            colour*=1.-line*split*.82;
            colour+=vec3(.216,.19,.153)*chips*reach;
            colour*=1.-.27*hot;
        }
        // Project the drifting smoke along the same sunlight vector as the tower.
        if(SmokeGridOn>.5){
            // Sun transmittance is integrated once for the fluid, not per fragment.
            vec3 u=vec3(offset.x,height,offset.y);
            vec3 ray=vec3(.90,1.,-1.44);
            float enter=max(max(.0,(-15.6-u.x)/.90),(u.z-15.6)/1.44);
            vec3 coord=(u+enter*ray)/32.+vec3(.5,.0,.5);
            float shade=texture3D(SmokeField,coord).a;
            float fade=(1.-smoothstep(.47,.50,max(abs(coord.x-.5),abs(coord.z-.5))));
            colour*=1.-.47*(1.-shade)*fade*(1.-smoothstep(16.,24.,ImpactAge));
        }else if(ImpactAge<19. && Shock.x>.001){
            vec2 shadowRay=vec2(-.90,1.44);
            float plumeTop=min(12.8,.41+3.7*(1.-exp(-3.1*ImpactAge))+1.7*ImpactAge);
            float along=clamp(dot(offset,shadowRay)/dot(shadowRay,shadowRay),0.,max(.0,plumeTop-height));
            vec2 drift=vec2(-.85,.34)*.81*min(ImpactAge,.8*(along+height));
            vec2 ray=offset-shadowRay*along-drift;
            along=clamp(along+dot(ray,shadowRay)/dot(shadowRay,shadowRay),0.,max(.0,plumeTop-height));
            float width=min(3.8,1.14+Shock.x+.24*(along+height))*smoothstep(.0,.44,ImpactAge);
            float edge=length(offset-shadowRay*along-drift)/max(.08,width);
            float shade=1.-smoothstep(.25,1.44,edge+burns*.52+.23*dirt);
            shade*=1.-smoothstep(.66*plumeTop,plumeTop+1.,height+along);
            colour*=1.-.39*shade*Shock.x*(1.-smoothstep(5.,19.,ImpactAge));
        }
        float charred=length(vec3(offset,height*.69));
        float smoke=1.-smoothstep(.47,2.69,charred/max(.2,radius)+.83*dirt+.42*burns);
        float deposit=smoothstep(.14,1.51,ImpactAge)*Shock.x;
        float skirt=1.-smoothstep(.39,.83+1.17*deposit,
                              charred/max(.32,radius*1.77)+.46*dirt+.28*burns);
        colour*=1.-deposit*skirt*(.29+.20*burns);
        // Soot settles over broken metal, strongest on surfaces facing the impact.
        if(mat>.68){
            float soot=1.-smoothstep(1.27,5.8,normalized+.85*burns+.93*dirt);
            colour*=1.-soot*deposit*(.36+.31*burns);
        }
        float flux=exp(-height*.36);
        colour*=1.-(.18+.34*Shock.x)*smoke;
        colour*=1.-reach*flux*(.14+.11*Shock.x);
        colour*=1.-.27*(1.-smoothstep(.2,2.61,normalized))*Shock.y;
        colour+=vec3(.98,.205,.031)*Shock.z*(.23+.34*burns)*smoke*flux;
        if (height<.34) {
            float splatter=burns*.73+dirt*.27;
            float film=1.-smoothstep(.42,3.55,normalized+splatter*2.3);
            float flake=texture2D(NoiseMap,p.xz*.027).g;
            colour*=1.-deposit*film*(.21+.45*flake);
            float ember=1.-smoothstep(.36,1.93,normalized-.79*burns-.66*flake);
            float crack=smoothstep(.53,.89,flake+.48*burns);
            float cooling=(1.-smoothstep(5.,19.,ImpactAge))*smoothstep(2.05,3.21,ImpactAge);
            colour+=vec3(1.,.261,.021)*ember*deposit*cooling*crack*(.37+.27*abs(sin(8.*Clock+flake*32.)));
        }
        if(mat>.46 && mat<.78 && k<2.4*radius)colour*=1.-.39*reach;
    }
    float haze=1.-exp(-max(0.,range-11.)*.00204);
    float aerial=smoothstep(72.,3700.,range);
    vec3 distant=mix(vec3(.515,.671,.789),vec3(.067,.235,.365),aerial);
    colour=mix(colour,distant,min(haze,.248+.258*aerial));
    float landBlend=(mat>.17 && mat<.32)?1.-smoothstep(66.,100.,max(abs(p.x),abs(p.z))):1.;
    if(landBlend<=.001)discard;
    gl_FragColor=vec4(clamp(colour,.0,1.),landBlend);
}
"""


EARTH_VERTEX = """
#version 120
varying vec2 screen;
void main() {
    screen=gl_Vertex.xy;
    gl_Position=vec4(screen,.999998,1.);
}
"""
EARTH_FRAGMENT = (
    """
#version 120
varying vec2 screen;
uniform sampler2D Surface, Japan, Kyushu, Islands, Shore, Clouds, NoiseMap, Banks;
uniform sampler2D ShadowField, CloudImage, Relief;
uniform sampler2D Hills;
uniform float BankMode, CloudPass;
uniform vec3 Forward, Right, Up, Eye, Site;
uniform float Aspect, HalfFov, Time;
uniform vec3 Dawn;
uniform vec3 Layers; // low and high altitudes in km, then elapsed physical seconds

// Local coordinates in km, east/up/south. One sun lights both the ocean and the vehicle.
const vec3 SOL = normalize(vec3(.90,1.,-1.44));
const mat2 ROT = mat2(.8,.6,-.6,.8);
vec4 noise4(vec2 p) { return texture2D(NoiseMap,p*(1./512.)); }
float cloudNoise(vec2 p) {
    float v=.48*noise4(p).x;
    p=ROT*p*2.04;
    v+=.28*noise4(p).y;
    p=ROT*p*2.07;
    v+=.16*noise4(p).z;
    return v+.08*noise4(ROT*p*2.11).w;
}

// The points are fixed in sky coordinates so the camera moves past them.
vec3 nightSky(vec3 ray) {
    vec2 cell=vec2(atan(ray.x,-ray.z),asin(ray.y))*52.;
    vec4 seed=texture2D(NoiseMap,(floor(cell)+.5)/512.,-12.);
    seed.xy=fract(seed.xy*vec2(3.17,5.31)+seed.zw*vec2(2.74,4.91));
    vec2 delta=(fract(cell)-.13-.74*seed.xy)*19.;
    float gain=pow(seed.z,6.);
    float light=exp(-dot(delta,delta)/(0.32+gain*.87));
    float rays=exp(-.57*length(delta)-3.8*min(abs(delta.x),abs(delta.y)));
    float spark=(.08+gain*.92)*light+.45*smoothstep(.964,1.,seed.z)*rays;
    vec3 point=mix(vec3(.48,.74,1.),vec3(.98,.93,.76),seed.w)*spark;
    vec3 black=mix(vec3(.012,.027,.066),vec3(.019,.064,.14),exp(-5.*abs(ray.y+.095)));
    return point + black;
}


// Angular distances are measured from the same light direction as the hull.
vec3 sunrise(vec3 scene,vec3 ray,float edge,float ocean) {
    vec3 tangent=normalize(cross(Dawn,vec3(0.,1.,0.)));
    vec3 up=cross(tangent,Dawn);
    vec2 q=vec2(dot(ray,tangent),dot(ray,up));
    float d=length(q);
    float hot=exp(-3.9*abs(q.x));
    float land=1.-smoothstep(-.029,.011,edge);
    float colour=dot(scene,vec3(.242,.65,.108));
    float horizon=exp(-abs(edge)*34.);
    float depth=max(-edge,0.);
    float clouds=smoothstep(.28,.96,colour);
    float glint=exp(-abs(q.x)*15.-depth*19.);
    float latitude=clamp(.46+dot(ray,tangent)*.64,0.,1.);
    // Twilight on the sphere. Preserve the real coast and the relief of the clouds.
    vec3 night=scene*vec3(.284,.482,.654)+vec3(.0,.015,.034);
    night+=clouds*vec3(.089,.132,.148);
    night+=vec3(.51,.224,.128)*clouds*hot*exp(-depth*5.8);
    night+=vec3(1.,.436,.127)*glint*(ocean*.67+clouds*.53);
    night*=.94+.38*latitude;
    vec3 sky=nightSky(ray);
    vec3 light=mix(night,sky,1.-land);
    vec3 rim=mix(vec3(.06,.32,1.),vec3(1.,.345,.079),smoothstep(.04,.9,hot));
    float band=exp(-abs(edge-.006)*161.);
    float vapour=exp(-abs(edge-.01)*43.);
    light+=rim*(.64*vapour+.32*horizon) + vec3(.68,.84,1.)*band*.60;
    light+=vec3(.052,.115,.248)*exp(-abs(edge-.038)*17.)*smoothstep(0.,.03,edge);
    light+=vec3(.46,.179,.051)*hot*exp(-abs(edge-.015)*12.);
    light+=vec3(1.,.62,.21)*exp(-d*16.);
    float a=atan(q.y,q.x);
    float glimmer=pow(.5+.5*cos(8.*a+.18),47.);
    float corona=pow(.5+.5*cos(14.*a-.31),82.);
    light+=vec3(1.,.715,.366)*(.57*glimmer*exp(-25.*d)+.28*corona*exp(-41.*d));
    light+=vec3(.56,.276,.098)*exp(-abs(q.y)*500.-abs(q.x)*6.);
    light+=vec3(1.17,1.15,.95)*exp(-53.*d)+vec3(1.35)*(1.-smoothstep(.0042,.0065,d));
    return min(light,vec3(.73))+.27*(1.-exp(-max(vec3(.0),light-.73)/.27));
}

// Distance to the sphere at altitude h. A negative distance is a miss.
// Factor the difference of squares to preserve metre-scale precision near sea level.
float hitDistance(float b, float h) {
    float c=(Eye.y-h)*(2.*Site.z+Eye.y+h)+dot(Eye.xz,Eye.xz);
    float disc=b*b-c;
    if (disc<0. || (b>=0. && c>=0.)) return -1.;
    float root=sqrt(disc);
    if (b>0.) return -c/(b+root);
    return c>0. ? c/(root-b) : root-b;
}

// Separate exponential columns for molecules and aerosols on a spherical planet.
vec2 outward(float h, float mu) {
    vec2 scales=vec2(7.95,1.36);
    vec2 chapman=.456*mu+sqrt(.296*mu*mu+.637*scales/Site.z);
    return exp(-max(0.,h)/scales)/chapman;
}
vec2 pathAir(float b, float travel) {
    float mu=abs(b)/(Site.z+Eye.y);
    vec2 upper=outward(Eye.y,mu);
    if (b>=0.) return upper;
    if (travel>0.) return max(vec2(0.),outward(0.,max(0.,-(b+travel)/Site.z))-upper);
    float tangent=(Eye.y*(2.*Site.z+Eye.y)+dot(Eye.xz,Eye.xz)-b*b);
    float h=tangent/(Site.z+sqrt(Site.z*Site.z+max(0.,tangent)));
    return max(vec2(0.),2.*outward(h,0.)-upper);
}
vec3 skylight(vec2 depth, float sun) {
    float haze=1.-exp(-depth.y*.088);
    float rim=1.-exp(-depth.x*.032);
    float day=exp(-Eye.y*.075);
    float facing=.76+.24*sun*sun;
    vec3 dark=vec3(.003,.006,.014);
    vec3 sky=vec3(.264,.457,.792)*(1.-exp(-depth.x*vec3(.133,.294,.507)));
    sky+=vec3(.027,.091,.163)*smoothstep(.06,2.,depth.x)*(1.-rim);
    sky*=facing;
    vec3 blue=mix(vec3(.096,.253,.514),vec3(.251,.519,.721),sun*.5+.5);
    sky=mix(sky,blue*(.67+.33*day),(.89*day)*(1.-exp(-depth.x*3.2)));
    vec3 horizon=mix(vec3(.687,.800,.883),vec3(.976,.922,.826),pow(max(0.,sun),5.));
    sky=mix(sky,horizon,1.-(1.-rim)*(1.-haze));
    float g=pow(max(0.,sun),26.);
    sky+=vec3(.42,.374,.296)*g*(1.-exp(-depth.x*.55));
    float core=pow(max(0.,sun),460.);
    sky+=vec3(.318,.228,.127)*core*(.27+.39*day);
    sky+=vec3(.548,.469,.337)*pow(max(0.,sun),5100.);
    sky+=vec3(1.32,1.21,.96)*smoothstep(.99997,.999995,sun);
    vec3 limb=vec3(.202,.564,.949)*(1.-exp(-depth.x*vec3(.084,.132,.181)));
    float white=pow(1.-exp(-depth.x*.022),1.79);
    limb+=vec3(.773,.361,.025)*white;
    limb+=vec3(.118,.066,.006)*exp(-abs(depth.x-98.)*.048);
    limb*=.901+.097*sun*sun;
    limb+=vec3(.49,.54,.659)*g*(1.-exp(-depth.x*.21));
    limb+=vec3(1.,.903,.772)*(.36*pow(max(0.,sun),525.)+smoothstep(.99997,.999995,sun));
    return mix(sky,limb,smoothstep(7.,29.,Eye.y))+dark;
}
vec3 throughAir(vec3 surface, vec2 air, float sun) {
    float forward=pow(max(0.,sun),6.);
    vec3 atten=air.x*vec3(.054,.096,.148)+air.y*vec3(.048,.044,.043);
    vec3 blue=vec3(.195,.471,.746)+forward*vec3(.079,.081,.059);
    float horizon=1.-exp(-max(0.,air.y-2.)*.038-air.x*.019);
    vec3 tint=mix(blue,vec3(.769,.866,.985)+forward*vec3(.15,.071,.016),horizon);
    // Long slant paths lose coastline contrast much faster than a nadir view.
    atten+=vec3(.037,.034,.024)*smoothstep(2.,7.,air.x)*air.x*smoothstep(9.,33.,Eye.y);
    return mix(tint,surface,exp(-atten));
}

// Convert local Cartesian coordinates to longitude and latitude on the sphere.
vec2 geography(vec3 p) {
    float lat=radians(Site.y);
    vec2 cs=vec2(cos(lat),sin(lat));
    float a=(Site.z+p.y)*cs.x+p.z*cs.y;
    float offset=p.x*p.x/(a+length(vec2(a,p.x)));
    return Site.xy+degrees(vec2(atan(p.x,a),atan(-p.z-cs.y*offset,Site.z+p.y+cs.x*offset)));
}
float feather(vec2 uv, float size) {
    vec2 d=min(uv,1.-uv);
    return smoothstep(.0001,size,min(d.x,d.y));
}
// Land elevations (km) over southern Japan, with the same longitude/latitude
// and the same sphere as the shoreline. Open sea stays on the reference sphere.
vec2 reliefUV(vec2 ll) {return (vec2(ll.x,-ll.y)+vec2(-128.,35.))/vec2(7.,5.);}
float reliefWeight(vec2 uv,float dist) {
    return feather(uv,.035)*smoothstep(1.5,6.5,dist)*(1.-smoothstep(290.,546.,dist));
}
float regionalDistance(vec3 ray,float b,float t,out float heightKm) {
    heightKm=0.;
    if(t<1.5 || t>555. || Eye.y<.45)return t;
    vec3 seaPoint=Eye+t*ray;
    vec2 uv=reliefUV(geography(seaPoint));
    float weight=reliefWeight(uv,t)*smoothstep(.45,1.45,Eye.y);
    if(weight<.001)return t;
    // Cut the view ray at intervals of real altitude. Interpolate the first
    // crossing instead of merely displacing a flat texture by its brightness.
    float span=min(max(.0,Eye.y-.004),1.93*weight);
    if(span<.001)return t;
    float start=hitDistance(b,span);
    if(start<=0. || start>=t)return t;
    vec2 startUV=reliefUV(geography(Eye+ray*start));
    float prev=span;
    float u=1.;
    for(int k=1;k<=10;k++){
        float f=float(k)*.1;
        float h=span*(1.-f);
        float alt=texture2D(Relief,mix(startUV,uv,f),-8.).r*2.04*weight;
        float delta=h-alt;
        if(delta<=0.){
            u=f-.1*clamp(-delta/max(prev-delta,.0001),0.,1.);
            break;
        }
        prev=delta;
    }
    float nearT=mix(start,t,u);
    heightKm=(t-nearT)*max(0.,-(2.*b+t+nearT))/(2.*Site.z);
    return nearT;
}
float reliefDistance(vec3 ray,float b,float t,out float heightKm) {
    // Replace the regional relief with the 10 m survey near the launch site.
    // Use the same tangent frame and surface radius as the sky and the ocean.
    vec2 coast=.5+(Eye.xz+ray.xz*t)/10.24;
    float fade=feather(coast,.105)*(1.-smoothstep(5.4,9.6,t))*smoothstep(.034,.225,-ray.y);
    if(t<.018 || fade<.001) return regionalDistance(ray,b,t,heightKm);
    float region=0., farT=t;
    if(fade<.999)farT=regionalDistance(ray,b,t,region);
    float span=min(.203,max(.002,Eye.y-.001));
    float first=hitDistance(b,span);
    float interval=max(t-first,.0001);
    float prior=span;
    float tr=t;
    for(int i=1; i<=12; i++){
        float u=float(i)/12.;
        float stepT=first+interval*u;
        vec4 relief=texture2D(Hills,.5+(Eye.xz+ray.xz*stepT)/10.24,-8.);
        float h=relief.r*.255+.005*smoothstep(.51,.94,relief.g);
        float gap=span*(1.-u)-h;
        if (gap<=.0) {
            float f=clamp(-gap/max(prior-gap,.00001),.0,1.);
            tr=stepT-interval*f/12.;
            break;
        }
        prior=gap;
    }
    float d=mix(farT,tr,fade);
    heightKm=max(.0,(t-d)*max(.0,-(2.*b+t+d))/(2.*Site.z));
    return d;
}
float hillLight(vec2 uv,float dist,vec3 up) {
    vec2 dx=vec2(1./1680.,0.),dz=vec2(0.,1./1200.);
    float sx=texture2D(Relief,uv+dx).r-texture2D(Relief,uv-dx).r;
    float sz=texture2D(Relief,uv+dz).r-texture2D(Relief,uv-dz).r;
    float line=cos(radians(35.-uv.y*5.));
    vec3 n=normalize(up-vec3(sx/line,0.,sz)*(2.04/.92662));
    float gain=.33+1.32*max(.0,dot(n,SOL));
    return mix(1.,gain,reliefWeight(uv,dist)*smoothstep(.45,1.45,Eye.y));
}
vec3 landMap(vec2 ll) {
    vec2 world=vec2(.5+ll.x/360.,.5-ll.y/180.);
    vec2 japan=(vec2(ll.x,-ll.y)+vec2(-114.,53.))/vec2(45.,32.);
    vec2 kyushu=(vec2(ll.x,-ll.y)+vec2(-128.,34.40))/vec2(5.,5.4);
    vec2 islands=(vec2(ll.x,-ll.y)+vec2(-130.26,31.14))/vec2(1.4,1.32);
    vec2 shore=(vec2(ll.x,-ll.y)+vec2(-130.835,30.50))/vec2(.28,.24);
    vec3 land=mix(texture2D(Surface,world).rgb,texture2D(Japan,japan).rgb,feather(japan,.052));
    float water=max(smoothstep(.0,.051,land.b-land.g),1.-smoothstep(.032,.067,max(land.g,land.r)));
    vec3 relief=pow(max(land,vec3(0.)),vec3(.797,.808,.849))*vec3(1.064,1.13,.934);
    relief+=vec3(.029,.021,.023);
    float shelf=smoothstep(.271,.555,land.g);
    land=mix(relief,vec3(.012,.119,.41)+vec3(.019,.091,.045)*shelf,water);
    land=mix(land,texture2D(Kyushu,kyushu,-.36).rgb,feather(kyushu,.112));
    land=mix(land,texture2D(Islands,islands,-.34).rgb,feather(islands,.094));
    return mix(land,texture2D(Shore,shore,-.72).rgb,feather(shore,.121));
}
"""
    + PACIFIC_GLSL
    + """
vec3 terrain(vec3 p, vec3 view, vec3 up, float dist, float sun) {
    vec2 ll=geography(p);
    vec3 map=landMap(ll);
    float water=smoothstep(.042,.223,map.b-map.r);
    vec2 km=p.xz;
    vec4 textureA=noise4(km*4.09);
    vec4 textureB=noise4(km*13.53+textureA.rg*.36);
    vec3 land=map*vec3(.974,1.02,.974);
    float slope=dot(up,SOL)-SOL.y;
    land*=hillLight(reliefUV(ll),dist,up);
    land*=1.+.6*slope+.046*(textureA.r-.5)+.065*(textureB.a-.5);
    vec2 loc=.5+km/10.24;
    float local=feather(loc,.078)*(1.-smoothstep(6.,13.,dist))*smoothstep(.008,.044,-view.y);
    float swash=0.;
    if (local>.001) {
        vec4 dem=texture2D(Hills,loc,-.72);
        vec2 dx=vec2(.001055,0.);
        vec2 dz=vec2(0.,.001055);
        float reliefX=texture2D(Hills,loc+dx,-.46).r-texture2D(Hills,loc-dx,-.46).r;
        float reliefZ=texture2D(Hills,loc+dz,-.46).r-texture2D(Hills,loc-dz,-.46).r;
        vec3 slopeN=normalize(vec3(-11.82*reliefX,1.,-11.82*reliefZ));
        // Sample ridges along the sunlight direction, plus finer canopy detail.
        vec2 lightStep=SOL.xz/SOL.y/10.24;
        float peak=texture2D(Hills,loc+.014*lightStep,-.5).r-dem.r;
        float rock=texture2D(Hills,loc+.047*lightStep,-.5).r-dem.r;
        float lee=max(smoothstep(.026,.078,peak),smoothstep(.115,.211,rock));
        vec4 thicket=noise4(km*72.+.67*textureB.gb);
        vec4 detail=noise4(ROT*km*213.+thicket.ba*.84);
        vec4 grain=noise4(km*471.+detail.rb*1.26);
        float blades=.33*detail.g+.30*grain.z+.37*thicket.a;
        float canopy=smoothstep(.53,.92,dem.g+.17*(thicket.g-.5));
        float line=(dem.a-.5)*300.+6.*(blades-.5)+3.7*(textureB.a-.5);
        float beach=1.-smoothstep(1.,17.,line);
        float shine=.56+.95*max(.0,dot(slopeN,SOL))-.31*lee;
        vec3 grove=mix(vec3(.042,.102,.077),vec3(.157,.249,.104),.68*thicket.r+.32*detail.a);
        vec3 field=mix(vec3(.178,.286,.126),vec3(.424,.404,.255),.66*dem.b+.24*textureB.g);
        vec3 soil=mix(field,grove,canopy);
        vec3 sand=mix(vec3(.334,.319,.251),vec3(.86,.797,.614),slopeN.y);
        soil=mix(soil,sand,beach*(1.-canopy));
        soil*=.82+.38*blades+.25*(detail.x-.5)+.18*(textureA.g-.5);
        vec3 measured=mix(soil,max(land,vec3(.014)),.21+.30*smoothstep(.55,3.8,length(km)));
        land=mix(land,measured*shine,local);
        water=mix(water,1.-smoothstep(-3.41,2.7,line),local);
        // The coastal distance map guides individual breakers even beyond the detailed mesh.
        float edge=max(0.,-line);
        float band=1.-smoothstep(15.,67.,edge);
        float swell=Time*1.3+3.72*sqrt(edge+.3)+1.69*textureB.x+2.8*detail.g;
        float roll=.5+.5*cos(swell);
        float net=.35*grain.r+.21*thicket.g+.44*detail.g;
        float curl=smoothstep(.69,1.02,roll+.23*(net-.5));
        float trail=(1.-smoothstep(.4,17.,edge))*(.28+.39*net);
        float broken=smoothstep(.2,.73,net+.12*sin(.8*Time+km.y*47.));
        // Blend sub-pixel breakers into a soft band so distant rocks have no concentric rings.
        float clarity=1.-smoothstep(.16,1.7,dist);
        float coverage=mix(.105*broken,curl*(.16+.73*broken),clarity);
        float wash=band*coverage+trail*(.38+.62*clarity);
        swash=local*clamp(wash,0.,.9)*(1.-smoothstep(.8,5.6,dist));
    }
    // The green channel of the local Sentinel tiles stores shallow-water reflectance.
    float shelf=clamp((map.g-.119)*4.32,0.,1.);
    vec2 q=km*.0043+Time*vec2(.000022,-.000008);
    vec2 eddy=q+.83*(noise4(q*.93).rg-.5)+.083*(noise4(ROT*q*7.41).ba-.5);
    float stream=cloudNoise(eddy*vec2(2.9,4.27));
    float filament=smoothstep(.26,.74,stream+.024*sin(stream*28.));
    float openWater=1.-smoothstep(9.,56.,dist);
    vec3 deep=mix(vec3(.005,.066,.166),vec3(.016,.181,.262),.61*filament+.27*stream);
    deep+=vec3(.002,.048,.047)*(textureA.g-.5)*openWater;
    vec3 bed=vec3(.034,.277,.354)+shelf*vec3(.078,.171,.088);
    vec3 ocean=mix(deep,bed,shelf*.86);
    float mu=clamp(-dot(view,up),0.,1.);
    float nearby=1.-smoothstep(18.,47.,dist);
    float spec=max(0.,dot(reflect(view,up),SOL));
    vec3 farSea=ocean+vec3(.042,.129,.224)*pow(1.-mu,4.);
    float sheen=.041*pow(spec,7.)+.17*pow(spec,25.)+.235*pow(spec,73.);
    float path=pow(spec,158.)*(.42+.58*textureA.b)*(.5+.5*textureB.r);
    farSea+=vec3(1.,.926,.815)*(sheen*(.54+.79*stream)+.6*path);
    if (nearby>.0001 && water>.002) {
        float caps;
        vec3 detail=pacific(ocean,km*1000.,up,-view,Time,dist,shelf,caps);
        detail+=vec3(.018,.049,.038)*(filament-.32);
        detail+=vec3(.018,.064,.063)*(textureB.x-.48)*openWater;
        ocean=mix(farSea,detail,nearby);
    } else ocean=farSea;
    ocean=mix(ocean,vec3(.817,.907,.864),swash);
    float fog=exp(-mu*17.)*(1.-exp(-dist*.28))*(1.-smoothstep(.23,5.,Eye.y));
    ocean=mix(ocean,vec3(.563,.692,.782),.73*fog);
    return mix(land,ocean,water);
}

vec2 windBase() { return vec2(-.007,.003)*Layers.z; }
vec2 windHigh() { return vec2(-.023,.005)*Layers.z; }
float bank(vec2 km) {
    vec2 a=km+windBase();
    float whorl=texture2D(Clouds,ROT*a/573.+vec2(.21,.77)).r;
    float field=texture2D(Clouds,a/169.+vec2(.41,.64)).r;
    return .303*whorl+.697*field-.47*(1.-smoothstep(2.1,11.,length(a)));
}
float lowShade(vec2 pos) {
    vec2 shift=SOL.xz/SOL.y;
    vec2 a=pos+Layers.x*shift;
    float base=bank(a);
    float dotlets=texture2D(Clouds,(a+windBase())/128.).b;
    return smoothstep(.566,.732,base*.70+dotlets*.30);
}
float wisps(vec2 km) {
    vec2 a=ROT*(km+windHigh());
    vec2 drift=vec2(cloudNoise(a*.028),cloudNoise(a*.036+14.))-.5;
    a+=drift*9.7+(noise4(a*.425).rg-.5)*1.19+(noise4(a*1.806).gb-.5)*.39;
    a.y+=.81*sin(.13*a.x)+.21*cos(.49*a.x);
    float front=texture2D(Clouds,a/542.+vec2(.705,.114)).r;
    float high=texture2D(Clouds,(a+drift*12.)/327.+vec2(.30,.73)).g;
    float filaments=texture2D(Clouds,(a+drift*9.)/119.).g;
    float weight=smoothstep(.42,.782,front);
    return weight*smoothstep(.24,.769,.445*high+.359*filaments+.196*texture2D(Clouds,a/28.63).g);
}
float edgeOpacity(float distanceKm, float cosine) {
    return smoothstep(.022,.124,abs(cosine)) * (1.-smoothstep(465.,840.,distanceKm));
}
vec3 cumulus(vec3 back, vec3 ray, float t, float sun) {
    vec3 centre=Eye+ray*t;
    vec3 up=normalize(centre+vec3(0.,Site.z,0.));
    float mu=dot(up,ray);
    vec2 a=centre.xz+windBase();
    vec2 wind=vec2(.050,.042);
    vec2 toSun=SOL.xz/SOL.y;
    float spread=mix(.103,.34,smoothstep(.09,.45,abs(mu)))/max(.22,abs(mu));
    vec2 drift=ray.xz*spread;
    float signY=sign(mu);
    vec3 colour=vec3(0.);
    float transmission=1.;
    float clear=.53*(1.-smoothstep(2.9,10.,length(a)));
    float detail=1.-smoothstep(32.,136.,t);
    float nearTops=detail*(1.-smoothstep(13.,36.,Eye.y));
    float upper=texture2D(Clouds,ROT*a/573.+vec2(.21,.77)).r;
    float light=0.;
    float slope=abs(mu);
    // Break up the edge seen from low altitude. The noise moves with the parcel.
    vec2 swell=noise4(a*1.49).xz;
    vec2 shear=noise4(ROT*a*4.39).xy;
    float cuts=.046*(swell.x-.5)+.023*(shear.y-.5);
    float loft=1.+.76*nearTops*(swell.y-.26);
    drift*=loft;
    // Integrate coverage and illumination through seven heights of the sheared cloud.
    for(int i=0; i<7; i++) {
        float u=(float(i)-3.)/3.53;
        float v=u*signY;
        vec2 p=a+drift*u-wind*v;
        float layer=texture2D(Clouds,p/169.+vec2(.41,.64),-.43).r;
        float lobes=texture2D(Clouds,(p+vec2(.087,-.032)*v)/128.).b;
        float fine=texture2D(Clouds,ROT*p/32.+vec2(.027,.39)).b;
        float fray=texture2D(Clouds,ROT*p/7.91+vec2(.397,.129)).b;
        float shape=.41*layer+.191*upper+.247*lobes+.108*fine+.044*fray;
        shape+=detail*(cuts+.056*(fray-.5)+.079*(fine-.51));
        shape-=clear;
        float height=.157*v*v+.021*v+.014*(1.-fine);
        float density=smoothstep(.563,.707,shape-height);
        float sunward=texture2D(Clouds,(p+toSun*.293)/128.).b;
        float incident=.576+.397*v+.673*(lobes-sunward)+.347*(fine-.53)+.273*(fray-.50);
        incident+=nearTops*(.195*(swell.y-.49)+.177*(shear.x-.51)-.061);
        float opacity=1.-exp(-density*min(2.74,.81/max(.12,slope)));
        light+=transmission*opacity*clamp(incident,.07,1.);
        transmission*=1.-opacity;
    }
    float coverage=1.-transmission;
    float brightness=light/max(.0001,coverage);
    float scattering=pow(max(0.,sun),14.);
    if (mu>0.) brightness*=.70;
    colour=mix(vec3(.289,.401,.531),vec3(1.113,1.109,1.096),brightness);
    colour+=vec3(.46,.412,.33)*scattering*(.48+transmission);
    float dz=abs(Eye.y-Layers.x);
    float air=min(32.,t*abs(exp(-Eye.y/8.)-exp(-Layers.x/8.))/max(.1,dz));
    if (dz<.21) air=.125*t*exp(-Layers.x/8.);
    colour=throughAir(colour,vec2(air,.18*air),sun);
    float visible=edgeOpacity(t,mu)*smoothstep(1.2,3.40,t)*(1.-smoothstep(223.,581.,t)*.52);
    visible*=1.-.23*nearTops*(1.-smoothstep(.17,.53,abs(mu)));
    return mix(back,colour,coverage*visible*mix(.54,1.,smoothstep(3.,13.,Eye.y)));
}
vec3 cirrus(vec3 sky, vec3 ray, float t, float sun) {
    vec3 p=Eye+ray*t;
    float mu=dot(normalize(p+vec3(0.,Site.z,0.)),ray);
    // Do not project the fine veils through the eye while crossing their altitude.
    // Use the same air parcel for the sparse filaments and the denser sheet.
    vec2 field=p.xz+windHigh();
    float clear=smoothstep(5.7,17.8,t)*smoothstep(3.2,11.6,length(field));
    if(clear<=.0001)return sky;
    float veil=wisps(p.xz)*edgeOpacity(t,mu)*clear;
    vec3 cloud=mix(vec3(.91,.961,.989),vec3(1.03,1.01,.93),pow(max(0.,sun),4.));
    float haze=1.-smoothstep(55.,526.,t)*.67;
    vec2 fibres=ROT*field;
    fibres.y+=.42*sin(fibres.x*.59)+.76*(cloudNoise(fibres*.76)-.5);
    float fine=texture2D(Clouds,fibres*vec2(.019,.117)+vec2(.14,.63)).g;
    return mix(sky,cloud,veil*haze*(mu>0.?.191:.358)*(.53+.85*fine));
}

// Finite cloud banks, in km. Adjacent noise slices are packed in R and G.
float vapor(vec3 p) {
    vec3 cell=floor(p), f=fract(p);
    f=f*f*(3.-2.*f);
    vec2 uv=cell.xz+f.xz+vec2(37.,17.)*cell.y;
    vec2 pair=texture2D(NoiseMap,(uv+.5)/512.,-10.).rg;
    return mix(pair.r,pair.g,f.y);
}
// Use the same advected coordinates for density, sunlight, shadows and the cache.
// Over the first 50 km the quadratic curvature term is accurate to centimetres.
vec3 cloudFrame(vec3 p) {
    p.y+=dot(p.xz,p.xz)*(.5/Site.z);
    p.xz+=windBase();
    return p;
}
// Wind-borne fair-weather cumulus, distinct from launch-tower vapour.
// Fewer samples over clear sea; a finer integration through each sunlit cap.
float localCover(vec2 p) {
    float radius=dot(p,p);
    float margin=smoothstep(6.76,17.4,radius)*(1.-smoothstep(144.,238.,radius));
    vec2 q=p*vec2(.326,.418)+vec2(66.71,9.83);
    float cells=.654*noise4(q).x+.346*noise4(ROT*q*1.95).y;
    return cells*margin;
}
float localMass(vec3 p, float cover) {
    float height=p.y-1.23;
    vec3 q=p*vec3(1.28,1.43,1.62);
    q.x-=height*.52;
    float billow=vapor(q);
    float edge=vapor(q*2.63+vec3(16.,-2.,5.));
    float fine=vapor(q*6.17);
    float grain=vapor(q*16.28);
    float field=cover*.559+.253*billow+.134*edge+.079*fine+.054*grain;
    float cap=.178*height+.137*height*height;
    float base=smoothstep(-.086,.134,height+.165*(edge-.5)+.068*(fine-.5));
    return base*smoothstep(.595,.704,field-cap);
}
float localShadow(vec3 point) {
    vec3 p=cloudFrame(point+SOL*(1.48/SOL.y));
    if(dot(p.xz,p.xz)>238.)return 0.;
    float cover=localCover(p.xz);
    if(cover<.31)return 0.;
    vec3 q=p+SOL*.44;
    return .69*localMass(p,cover)+.27*localMass(q,localCover(q.xz));
}
vec4 seaClouds(vec4 background, vec3 ray, float maxT, float sun) {
    float mu=ray.y;
    // Clip the ray to the physical layer, never to a plane facing the camera.
    float inv=(mu<0.?-1.:1.)/max(abs(mu),.000001);
    float edge0=(1.01-Eye.y)*inv, edge1=(2.74-Eye.y)*inv;
    float first=max(.28,min(edge0,edge1));
    float last=min(min(maxT,19.6),max(edge0,edge1));
    if (last<=first) return background;
    float dt=min(.109,(last-first)/18.);
    float jitter=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711056,.00583715))));
    float t=first+dt*(.11+.78*jitter);
    float trans=1., meanT=0.;
    vec3 rgb=vec3(0.);
    float glow=pow(max(sun,0.),9.);
    for (int i=0;i<74;i++) {
        if(t>=last || trans<.018) break;
        vec3 p=cloudFrame(Eye+ray*t);
        float cover=localCover(p.xz);
        if(cover<.276) {
            t+=max(dt,.21+(.276-cover)*.99);
            continue;
        }
        float mass=localMass(p,cover);
        if(mass>.006) {
            vec3 q=p+SOL*.245;
            float optical=.71*localMass(q,localCover(q.xz));
            q+=SOL*.372;
            optical+=.52*localMass(q,localCover(q.xz));
            float sky=smoothstep(1.19,1.98,p.y);
            float lit=exp(-optical*2.53);
            float atten=.088+.599*lit+.257*sky+.092*(1.-mass);
            vec3 light=mix(vec3(.343,.444,.595),vec3(1.086,1.065,1.046),atten);
            light+=vec3(.163,.157,.142)*glow*(.46+lit);
            float alpha=1.-exp(-mass*dt*8.68);
            rgb+=trans*alpha*light;
            meanT+=trans*alpha*t;
            trans*=1.-alpha;
        }
        t+=dt*mix(1.,1.87,1.-smoothstep(.298,.491,cover));
    }
    float amount=1.-trans;
    if(amount<.002)return background;
    float distanceKm=meanT/amount;
    float air=.125*distanceKm*exp(-(.51*Eye.y+.74)/8.);
    vec3 radiance=throughAir(rgb/amount,vec2(air,air*.36),sun);
    return mix(background,vec4(radiance,1.),amount);
}

float shapeBank(vec3 p) {
    // Broken line of cumulus behind the coast; not two walls at camera left/right.
    vec3 q=p-vec3(-8.6,1.94,-36.6);
    q.x+=.48*q.y;
    q.z+=.31*q.x;
    float deck=length(q*vec3(.089,.95,.163));
    float tower=length((q-vec3(-6.7,1.55,.75))*vec3(.172,.399,.224));
    float flank=length((q-vec3(1.41,.88,-.63))*vec3(.272,.684,.299));
    float veil=length((q-vec3(14.38,.14,3.72))*vec3(.239,1.53,.487));
    float west=min(min(deck,tower),min(flank,veil));
    q=p-vec3(16.8,2.03,-23.8);
    q.x+=.62*q.y;
    q.z+=.411*q.x;
    float sheet=length(q*vec3(.083,.973,.183));
    float core=length((q-vec3(-1.73,1.31,1.11))*vec3(.228,.377,.234));
    float tail=length((q-vec3(6.17,.65,1.34))*vec3(.206,.494,.268));
    float billow=length((q-vec3(1.57,2.45,2.31))*vec3(.44,.51,.415));
    return min(west,min(min(sheet,core),min(billow,tail)));
}
float cloudMass(vec3 p, float shape) {
    vec3 v=p;
    v.y-=.06*v.x;
    float a=vapor(v*.527);
    float b=vapor(v*1.212+vec3(1.,.84,17.));
    float c=vapor(v*2.991);
    float d=vapor(v*7.71+vec3(4.81,8.31,1.36));
    float rough=.572*a+.398*b+.227*c+.149*d+.109*vapor(v*18.3);
    float density=.662-shape+1.174*(rough-.704);
    float base=1.578+.13*cos(p.x*.48)+.118*sin(p.z*.65)+.34*(a-.5);
    return smoothstep(-.124,.23,density)*smoothstep(base-.118,base+.32,p.y+.34*(b-.5));
}
float cloudLight(vec3 p) {
    vec3 p1=p+SOL*.49;
    vec3 p2=p+SOL*1.281;
    float m1=shapeBank(p1)-.57*(vapor(p1*.527)-.5);
    float m2=shapeBank(p2)-.57*(vapor(p2*.527)-.5);
    float atten=.65*smoothstep(.464,1.1,m1)+.35*smoothstep(.427,1.092,m2);
    atten+=.14*(vapor(p*3.71)-.5)+.116*(vapor(p*8.6)-.5);
    return atten;
}
float bankShadow(vec3 point) {
    vec3 peak=cloudFrame(point+SOL*(2.16/SOL.y));
    if(peak.z< -51. || peak.z> -10. || abs(peak.x)>44.) return 0.;
    // Sample along the direction to the sun, including the base and the high tops.
    float optical=0.;
    for(int i=0;i<3;i++){
        vec3 p=peak+SOL*(float(i)*1.04/SOL.y);
        float shape=shapeBank(p);
        if(shape<1.25) optical+=cloudMass(p,shape);
    }
    return 1.-exp(-optical*1.08);
}
vec4 bankVolume(vec3 ray, float maxT, float sun) {
    vec3 inv=(step(vec3(0.),ray)*2.-1.)/max(vec3(.000001),abs(ray));
    vec3 observer=Eye+vec3(windBase().x,0.,windBase().y);
    vec3 front=(vec3(-43.,.78,-54.)-observer)*inv;
    vec3 back=(vec3(42.,8.8,-8.)-observer)*inv;
    vec3 enter=min(front,back), leave=max(front,back);
    float first=max(0.,max(max(enter.x,enter.z),enter.y));
    float last=min(min(min(leave.x,leave.z),leave.y),maxT);
    if (last<=first) return vec4(0.);
    float dt=min(.242,(last-first)/46.);
    float r=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711056,.00583715))));
    float t=first+dt*(.174+.63*r);
    float transmission=1.;
    vec3 result=vec3(0.);
    float g=pow(max(0.,sun),11.);
    float meanT=0.;
    // Concentrate samples around the visible boundary of each cloud.
    for (int i=0; i<86; ++i) {
        if (t>=last || transmission<.023) break;
        vec3 p=cloudFrame(Eye+ray*t);
        float shape=shapeBank(p);
        if (shape>1.27) {
            t+=max(dt,(shape-1.15)*1.34);
            continue;
        }
        float stride=dt*mix(1.,1.89,smoothstep(.988,1.277,shape));
        float mass=cloudMass(p,shape);
        if (mass>.003) {
            float lit=cloudLight(p);
            float altitude=clamp((p.y-1.52)/5.,0.,1.);
            float edgeLight=pow(max(0.,1.-mass),2.);
            float highlight=-.022+lit*.564+.372*altitude+.098*edgeLight;
            vec3 light=mix(vec3(.281,.359,.487),vec3(1.177,1.138,1.065),highlight);
            light+=vec3(.184,.152,.128)*g*(.43+lit);
            light+=vec3(.061,.069,.075)*(1.-mass);
            float alpha=1.-exp(-mass*stride*2.74);
            float absorb=transmission*alpha;
            result+=light*absorb;
            meanT+=t*absorb;
            transmission*=1.-alpha;
        }
        t+=stride;
    }
    if(transmission>.998) return vec4(0.);
    float weight=1.-transmission;
    float path=meanT/weight;
    float air=path*.125*exp(-(.34*Eye.y+1.76)/8.);
    float close=exp(-Eye.y/8.);
    vec3 radiance=throughAir(result/weight,vec2(air,.22*air),sun);
    radiance=mix(radiance,vec3(.756,.836,.936),.20*close);
    return vec4(radiance*weight,weight);
}

vec4 deepCloud(vec3 ray, float distanceKm, float sun){
    if(Eye.y<.78 && ray.y<=0.)return vec4(0.);
    if(Eye.y>8.8 && ray.y>=0.)return vec4(0.);
    // From the pad the banks are tens of km away. Reproject their preintegrated
    // radiance by wind and camera displacement, then blend to full 3D on ascent.
    float blend=BankMode*(1.-smoothstep(.28,1.02,Eye.y));
    vec4 mass=vec4(0.);
    if(blend>.001){
        float meanRange=mix(37.8,28.7,smoothstep(.14,.49,ray.x));
        vec3 d=normalize(ray+(Eye+vec3(windBase().x,0.,windBase().y))/meanRange);
        float az=atan(d.x,-d.z);
        vec2 uv=vec2(.5+az/2.82,(d.y+.012)/.485);
        blend*=1.-smoothstep(.472,.499,max(abs(uv.x-.5),abs(uv.y-.5)));
        mass=texture2D(Banks,uv);
    }
    if(blend<.999)mass=mix(bankVolume(ray,distanceKm,sun),mass,blend);
    return mass;
}
vec4 weatherRay(vec3 ray, float distanceKm, float sun) {
    vec4 banks=deepCloud(ray,distanceKm,sun);
    return seaClouds(banks,ray,distanceKm,sun);
}

// Cached shadow map in coordinates that travel with the clouds.
const vec2 ShadowOrigin=vec2(0.,-15.);
const vec2 ShadowSpan=vec2(48.,42.);
float cloudShadow(vec3 p) {
    if(BankMode<.5) return max(localShadow(p),bankShadow(p));
    vec2 uv=(p.xz+windBase()-ShadowOrigin)/ShadowSpan;
    return texture2D(ShadowField,uv*.5+.5).r;
}
void main() {
    if(BankMode< -1.5) {
        vec2 q=ShadowOrigin+screen*ShadowSpan;
        vec3 p=vec3(q.x,-dot(q,q)*(.5/Site.z),q.y);
        gl_FragColor=vec4(max(localShadow(p),bankShadow(p)));
        return;
    }
    if(BankMode<-.5) {
        float az=screen.x*1.41;
        float y=(screen.y*.5+.5)*.485-.012;
        vec3 dir=vec3(sin(az),0.,-cos(az))*sqrt(1.-y*y)+vec3(0.,y,0.);
        gl_FragColor=bankVolume(dir,100.,dot(dir,SOL));
        return;
    }
    vec3 ray=normalize(Forward+screen.x*HalfFov*Aspect*Right+screen.y*HalfFov*Up);
    float b=dot(Eye,ray)+Site.z*ray.y;
    float t=hitDistance(b,0.);
    float sun=clamp(dot(ray,SOL),-1.,1.);
    float range=t>0.?t:1500.;
    if (CloudPass>.5) {
        gl_FragColor=weatherRay(ray,range,sun);
        return;
    }
    float groundHeight;
    t=reliefDistance(ray,b,t,groundHeight);
    vec2 air=pathAir(b,t);
    if(groundHeight>.0)air=max(vec2(0.),outward(groundHeight,max(.0,-(b+t)/(Site.z+groundHeight)))-outward(Eye.y,abs(b)/(Site.z+Eye.y)));
    float edge=(b+sqrt(Eye.y*(2.*Site.z+Eye.y)+dot(Eye.xz,Eye.xz)))/Site.z;
    vec3 colour=skylight(air,sun);
    float sea=0.;
    if (t>0.) {
        vec3 p=Eye+t*ray;
        vec3 up=normalize(p+vec3(0.,Site.z,0.));
        vec3 albedo=terrain(p,ray,up,t,sun);
        sea=smoothstep(.036,.17,albedo.b-albedo.r);
        float shadow=max(lowShade(p.xz),cloudShadow(p));
        albedo*=1.-shadow*vec3(.506,.448,.376);
        vec3 ground=throughAir(albedo,air,sun);
        float farCoast=(1.-smoothstep(.21,2.08,Eye.y))*smoothstep(.49,5.9,t);
        ground=mix(ground,vec3(.54,.64,.681),farCoast*.47);
        vec3 limb=skylight(vec2(70.,90.),sun);
        // Moist sea air masks the geometric seam near a very low horizon.
        float mist=exp(min(0.,edge)*24.)*(1.-smoothstep(.2,2.9,Eye.y));
        vec3 haze=vec3(.677,.797,.858)+vec3(.219,.153,.087)*pow(max(0.,sun),5.);
        ground=mix(ground,haze,.89*mist);
        limb=mix(limb,haze,.87*mist);
        colour=mix(limb,ground,smoothstep(.0,mix(.0016,.013,clamp(Eye.y/60.,0.,1.)),-edge));
    }
    // A smooth band of sea haze. Clouds never follow the screen-space horizon.
    float coastal=1.-smoothstep(.29,2.63,Eye.y);
    if(abs(edge)<.098 && coastal>.002) {
        float forward=pow(max(0.,sun),5.);
        vec3 veil=vec3(.695,.777,.828)+vec3(.218,.169,.112)*forward;
        colour=mix(colour,veil,coastal*exp(-abs(edge)*68.));
    }
    float lo=hitDistance(b,Layers.x);
    float hi=hitDistance(b,Layers.y);
    if (t>0. && lo>t) lo=-1.;
    if (t>0. && hi>t) hi=-1.;
    // Composite from back to front. In orbit high wisps sit over the cloud tops;
    // from the pad they are behind those same clouds.
    if (hi>0. && Eye.y<Layers.y) colour=cirrus(colour,ray,hi,sun);
    if (lo>0.) colour=cumulus(colour,ray,lo,sun);
    vec4 nearby=CloudPass<-.5?texture2D(CloudImage,screen*.5+.5):weatherRay(ray,range,sun);
    colour=colour*(1.-nearby.a)+nearby.rgb;
    if (hi>0. && Eye.y>=Layers.y) colour=cirrus(colour,ray,hi,sun);
    if (Dawn.z<-.5) colour=sunrise(colour,ray,edge,sea);
    float grain=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711056,.00583715))))-.5;
    gl_FragColor=vec4(clamp(colour+grain/255.,0.,1.),1.);
}
"""
)


# 流速は描画座標 / 秒。格子は衝突点の周囲に固定し、カメラの移動で煙が流れないようにする。
# 移流・圧力投影・渦度の考え方は Fedkiw ほか Visual Simulation of Smoke を参照。
# https://www.graphics.stanford.edu/papers/smoke/
# 発光と流体計算には同じ火炎の輪郭を使い、冷えた外縁から煙に移す。
IMPACT_SHAPE = """
// Several irregular cells share the expansion and the rise of the gas.
// x = distance to the nearest surface, y = ignition lag of that parcel.
vec2 branch(vec2 a,float b,float delay) {
    float blend=clamp(.5+.5*(b-a.x)/.107,.0,1.);
    vec2 mixAB=mix(vec2(b,delay),a,blend);
    mixAB.x-=.107*blend*(1.-blend);
    return mixAB;
}
vec2 combustion(vec3 u,float t) {
    float pulse=smoothstep(.01,.53,t);
    float heat=smoothstep(.23,.94,t);
    float up=smoothstep(.62,2.61,t);
    float bend=smoothstep(.18,2.21,t);
    vec3 k=u*vec3(.92,1.13,1.);
    vec2 cells=vec2(length(k)-(.74-.173*heat),0.);
    vec3 from=u-vec3(-.46,.07+.33*bend,-.287)*pulse;
    cells=branch(cells,length(from*vec3(1.,.89,1.1))-.608*pulse,.04);
    from=u-vec3(.619,.282+.262*up,.189)*pulse;
    cells=branch(cells,length(from*vec3(.85,1.,1.))-.548*pulse,.136);
    from=u-vec3(.094,.618+.153*up,-.181)*pulse;
    cells=branch(cells,length(from)-(.46+.09*heat)*pulse,.265);
    from=u-vec3(-.25,-.14+.116*bend,.677)*heat;
    cells=branch(cells,length(from*vec3(.93,.96,1.))-.512*heat,.545);
    from=u-vec3(-.872,-.194+.39*up,.23)*heat;
    cells=branch(cells,length(from*vec3(.69,1.,1.))-.328*heat,.452);
    from=u-vec3(.694,-.253+.21*up,-.69)*pulse;
    cells=branch(cells,length(from*vec3(.83,1.19,1.))-.461*pulse,.23);
    return cells;
}
"""

SMOKE_SOLVER = (
    """
#version 430
layout(local_size_x=4,local_size_y=4,local_size_z=4) in;
layout(binding=3) uniform sampler3D Motion;
layout(binding=4) uniform sampler3D Material;
layout(binding=5) uniform sampler3D Pressure;
layout(binding=6) uniform sampler2D Rand;
layout(rgba16f,binding=0) writeonly uniform image3D FlowOut;
layout(rgba16f,binding=1) writeonly uniform image3D GasOut;
layout(rgba16f,binding=2) writeonly uniform image3D Result;
uniform int Pass;
uniform vec3 Clock, Event, Ball, Debris;
uniform vec4 Flakes[HOT_FRAGMENTS];
uniform int TrailOn, TouchCount;
uniform vec4 TouchPoints[5];
const vec3 ex=vec3(1,0,0),ey=vec3(0,1,0),ez=vec3(0,0,1);
const vec3 sun=normalize(vec3(.90,1.,-1.44));
const float span=32.;
"""
    + IMPACT_SHAPE
    + """
float flowNoise(vec3 p){
    vec3 q=floor(p),f=fract(p); f=f*f*(3.-2.*f);
    vec2 z=textureLod(Rand,(q.xz+vec2(37.,17.)*q.y+f.xz+.5)/512.,0.).rg;
    return mix(z.x,z.y,f.y);
}
void main(){
    ivec3 id=ivec3(gl_GlobalInvocationID);
    if(Pass<0){
        imageStore(FlowOut,id,vec4(0.));
        imageStore(GasOut,id,vec4(0.,0.,0.,1.));
        return;
    }
    float size=Clock.z;
    float cell=span/size, dt=Clock.y, t=Clock.x;
    vec3 uv=(vec3(id)+.5)/size;
    vec3 dx=ex/size,dy=ey/size,dz=ez/size;
    if(Pass==0){
        // Trace backward through the previous field. The advected scalars are
        // soot density, excess temperature and mineral dust, in that order.
        vec3 p=(uv-vec3(.5,.0,.5))*span;
        vec3 u=textureLod(Motion,uv,0.).xyz;
        vec3 prev=uv-textureLod(Motion,uv-.5*dt*u/span,0.).xyz*dt/span;
        vec3 flow=textureLod(Motion,prev,0.).xyz;
        vec3 m=textureLod(Material,prev,0.).xyz;
        m.z=textureLod(Material,prev+ey*(dt*.37/span),0.).z;
        m*=exp(-dt*vec3(.202,.849,.69));
        float strength=Event.x, fire=Event.y;
        float h=p.y, r=length(p.xz);
        vec2 dir=p.xz/max(.1,r);
        float edge=1.-smoothstep(.4,.5,max(abs(uv.x-.5),abs(uv.z-.5)));
        edge*=1.-smoothstep(.88,1.,uv.y);
        flow*=exp(-dt*.127);
        vec3 wind=vec3(-1.05,.0,.35)*(.32+1.4*smoothstep(.0,11.,h));
        flow.xz+=dt*.68*(wind.xz-flow.xz);
        vec3 eddy=vec3(sin(.81*p.y-.41*t)+cos(1.24*p.z+.81*t),
                       sin(1.05*p.z-.73*t)+cos(.83*p.x-.59*t),
                       cos(1.39*p.x-.55*t)+sin(1.32*p.y+.53*t));
        flow+=eddy*dt*min(6.74,.24+3.81*m.x+1.99*m.z);
        // Heat drives buoyancy. Entrained particles damp the light gas.
        flow.y+=dt*(min(9.5,4.96*m.y+1.44*m.x)-.23*m.z-.083*flow.y*abs(flow.y));
        // The rising cloud draws clean air in under the rim.
        float entrain=fire*smoothstep(.96,2.65,t)*(1.-smoothstep(1.,5.4,h));
        flow.xz-=entrain*dir*dt*1.28;
        m.x*=exp(-dt*entrain*mix(.72,.19,smoothstep(3.5,6.9,t)));
        if(t<3.24 && h<8.){
            float front=Debris.x;
            float f=max(.1,front);
            float patchiness=flowNoise(vec3(dir*4.16,1.078));
            float rim=r/f+.21*(patchiness-.52);
            float d0=smoothstep(.54,.94,rim)*(1.-smoothstep(.96,1.11,rim));
            float base=1.-smoothstep(.12,1.26+.42*fire,h);
            float impulse=base*d0*(strength+.31*fire)*exp(-t*.95);
            float drag=clamp(impulse*dt*26.,0.,.9);
            flow.xz=mix(flow.xz,dir*min(18.,.54*Debris.y),drag);
            flow.y+=impulse*(.17+.72*patchiness);
            m.z+=impulse*dt*6.5*(.19+1.55*patchiness);
            float powder=exp(-.48*dot(p.xz,p.xz)-.53*h*h-2.*t);
            m.z+=strength*powder*dt*9.1;
            flow.y+=strength*powder*dt*38.;
        }
        if(fire>.001 && h<19.){
            float rad=max(.37,Ball.x);
            vec3 c=p-vec3(-.35*t,Ball.y,.171*t);
            vec3 n=c/max(.13,length(c));
            float blend=flowNoise(c*(1.12/rad)+vec3(7.3,11.,19.));
            float skin=flowNoise(c*(3.28/rad)-vec3(.31,.47,.03)*t);
            vec2 parcel=combustion(c/rad,t);
            float dist=parcel.x-.45*(blend-.5)-.26*(skin-.5);
            float edgeBurn=(1.-smoothstep(-.12,.16,dist))*Ball.z;
            float inward=clamp(dt*9.8*edgeBurn,0.,1.);
            vec3 growing=n*(2.62+min(20.,Debris.z)*.76)+vec3(-.48,4.13,.21);
            growing+=3.16*eddy;
            flow=mix(flow,growing,inward);
            float source=edgeBurn*(.36+1.21*skin);
            m.y+=dt*source*5.08;
            float carbon=smoothstep(-.47,.09,dist)*smoothstep(.21,1.06,t-parcel.y);
            m.x+=dt*source*(.193+2.65*carbon)*(.39+1.66*blend);
            // Residual pockets on the ground keep feeding the column.
            float pocket=flowNoise(vec3(1.55*p.xz,11.23));
            float pool=Event.z*(1.-smoothstep(.13,.72+fire*2.17,r+1.4*(.5-pocket)));
            pool*=1.-smoothstep(.01,1.41,h);
            float sourcePool=pool*(.42+2.08*pocket)*(.81+flowNoise(p*1.7-.79*t));
            m.y+=dt*sourcePool*15.2;
            m.x+=dt*sourcePool*(7.2+8.3*smoothstep(3.1,7.2,t));
            flow.y+=dt*sourcePool*22.2;
            flow.x-=dt*m.x*(1.-smoothstep(.92,4.86,h))*.49;
            // Shear at the upper rim curls the rising front out, then under.
            float tube=length(vec2(r-.72*rad,(h-Ball.y)*.83))/rad;
            float curl=exp(-3.91*tube*tube)*Ball.z;
            flow.xz+=dir*(h-Ball.y)/rad*curl*dt*38.;
            flow.y-=(r-.72*rad)/rad*curl*dt*38.;
        }
        // The hottest moving fragments leave short wakes in the same air.
        // Localised dust kicked up at the actual ground contacts of the falling steel.
        if(TouchCount>0 && h<3.2){
            for(int j=0;j<TouchCount;j++){
                vec4 event=TouchPoints[j];
                vec2 delta=p.xz-event.xy;
                float age=event.w;
                float rad=.54+age*3.1;
                float w=dot(delta,delta)/(rad*rad)+h*h/(.17+1.7*age);
                if(w>2.3)continue;
                float grit=flowNoise(vec3(p.xz*1.37,1.9));
                float weight=event.z*exp(-1.43*w-4.75*age)*(.25+grit*1.77);
                m.z+=dt*weight*32.;
                flow.y+=dt*weight*34.;
                flow.xz+=delta*dt*weight*55.;
            }
        }
        if(TrailOn==1 && h<17.){
            float wake=0.;
            for(int i=0;i<HOT_FRAGMENTS;i++){
                vec3 q=p-Flakes[i].xyz;
                wake+=Flakes[i].w*max(0.,1.-dot(q,q)*2.32);
            }
            m.x+=dt*wake*24.6;
            m.y+=dt*wake*11.6;
            flow.y+=dt*wake*4.11;
        }
        if(h<cell && flow.y<0.)flow.y=0.;
        imageStore(FlowOut,id,vec4(clamp(flow,vec3(-22.),vec3(22.)),0.));
        imageStore(GasOut,id,vec4(min(m,vec3(5.,5.,4.))*edge,1.));
        return;
    }
    if(Pass==1){
        vec3 a=textureLod(Motion,uv+dx,0.).xyz-textureLod(Motion,uv-dx,0.).xyz;
        vec3 b=textureLod(Motion,uv+dy,0.).xyz-textureLod(Motion,uv-dy,0.).xyz;
        vec3 c=textureLod(Motion,uv+dz,0.).xyz-textureLod(Motion,uv-dz,0.).xyz;
        vec3 omega=.5*vec3(b.z-c.y,c.x-a.z,a.y-b.x);
        float divergence=.5*(a.x+b.y+c.z);
        imageStore(Result,id,vec4(0.,divergence,length(omega),0.));
        return;
    }
    vec3 a=textureLod(Pressure,uv+dx,0.).xyz, b=textureLod(Pressure,uv-dx,0.).xyz;
    vec3 c=textureLod(Pressure,uv+dy,0.).xyz, d=textureLod(Pressure,uv-dy,0.).xyz;
    vec3 e=textureLod(Pressure,uv+dz,0.).xyz, f=textureLod(Pressure,uv-dz,0.).xyz;
    if(Pass==2){
        vec4 v=texelFetch(Pressure,id,0);
        v.x=(a.x+b.x+c.x+d.x+e.x+f.x-v.y)/6.;
        imageStore(Result,id,v);
        return;
    }
    // Pressure projection and vorticity confinement on the same grid.
    vec3 flow=texelFetch(Motion,id,0).xyz;
    vec3 m=texelFetch(Material,id,0).xyz;
    vec3 curlX=textureLod(Motion,uv+dx,0.).xyz-textureLod(Motion,uv-dx,0.).xyz;
    vec3 curlY=textureLod(Motion,uv+dy,0.).xyz-textureLod(Motion,uv-dy,0.).xyz;
    vec3 curlZ=textureLod(Motion,uv+dz,0.).xyz-textureLod(Motion,uv-dz,0.).xyz;
    vec3 curl=.5*vec3(curlY.z-curlZ.y,curlZ.x-curlX.z,curlX.y-curlY.x);
    vec3 grad=vec3(a.z-b.z,c.z-d.z,e.z-f.z);
    flow+=min(.328,7.75*dt)*cross(grad/max(.0001,length(grad)),curl);
    flow-=.497*vec3(a.x-b.x,c.x-d.x,e.x-f.x);
    if(id.y==0)flow.y=max(0.,flow.y);
    // Optical depth to the sun, cached per voxel for the view ray.
    float optical=0.;
    if(m.x+m.z>.008 || uv.y<.34){
        for(int j=0;j<10;j++){
            float s=float(j);
            float stepLight=.65+.377*s;
            vec3 x=uv+sun*((.38+.65*s+.1885*s*s)/span);
            vec3 data=textureLod(Material,x,0.).xyz;
            optical+=(.413*data.x+.326*data.z)*stepLight;
        }
    }
    imageStore(FlowOut,id,vec4(flow,0.));
    imageStore(GasOut,id,vec4(m,exp(-optical)));
}
"""
)


# 地面への噴流が巻き上げる蒸気。シーンの深度まで積分して構造物に隠れるようにする。
PAD_CLOUD_FRAGMENT = (
    """
#version 120
varying vec2 screen;
uniform sampler2D NoiseMap, Depth;
uniform vec3 Eye, Forward, Right, Up, Plume, Centre, Span, Jet, JetAxis, JetOffset;
const vec3 sun=normalize(vec3(.90,1.,-1.44));
float gas(vec3 p) {
    vec3 a=floor(p), f=fract(p);
    f=f*f*(3.-2.*f);
    vec2 uv=a.xz+vec2(37.,17.)*a.y+f.xz;
    vec2 v=texture2D(NoiseMap,(uv+.5)/512.,-10.).rg;
    return mix(v.r,v.g,f.y);
}
float detail(vec3 q) {
    vec3 b=q.yzx*2.19+vec3(31.,14.,57.);
    return .52*gas(q)+.255*gas(b)+.149*gas(b.zxy*2.13)+.076*gas(q*10.62);
}
// Ball = expansion radius, centre height and remaining thermal energy.
// Ground = position of the dust front, ground fire and a grid availability flag.
uniform vec3 Ball, Ground;
// A high-pass offset avoids bands without a changing noise pattern.
float rayOffset() {
    vec2 texel=gl_FragCoord.xy/512.;
    vec2 dx=vec2(1./512.,0.);
    vec2 dy=dx.yx;
    float centre=texture2D(NoiseMap,texel,-10.).b;
    float ring=texture2D(NoiseMap,texel+dx,-10.).b+texture2D(NoiseMap,texel-dx,-10.).b;
    ring+=texture2D(NoiseMap,texel+dy,-10.).b+texture2D(NoiseMap,texel-dy,-10.).b;
    return clamp(centre-.19*ring+.38,.001,.999);
}
uniform sampler3D SmokeField;
"""
    + IMPACT_SHAPE
    + """
vec4 impactCloud(vec3 eye, vec3 ray, float stop){
    float t=Plume.x, strength=Plume.y, fuel=Plume.z;
    float fire=Ball.z, radius=Ball.x, top=Ball.y;
    float live=1.-smoothstep(16.,24.,t);
    float powderFade=(1.-smoothstep(.42,7.42,t))*(.05+.92*strength)*exp(-.205*t);
    float front=Ground.x;
    float flame=Ground.y*live;
    float trail=t*(.42+.46*fuel);
    float extent=min(20.,max(1.93+1.54*front,1.63*radius+trail+1.12));
    if(Span.y>.5)extent=max(extent,16.);
    float ceiling=min(32.,max(2.86+strength*(1.2+1.35*t),top+radius*1.62+1.8+2.2*t)+Span.x);
    vec3 bound=vec3(extent,ceiling,extent);
    vec3 a=(vec3(-extent,-.021,-extent)-eye)/ray,b=(bound-eye)/ray;
    vec3 low=min(a,b),high=max(a,b);
    float start=max(.0,max(low.x,max(low.y,low.z)));
    float end=min(stop,min(high.x,min(high.y,high.z)));
    if(end<=start)return vec4(0.);
    float ds=(end-start)/64.;
    float jitter=rayOffset();
    float distance=start+ds*(.156+.688*jitter);
    float visibility=1.;
    vec3 outgoing=vec3(0.);
    float pulse=1.-smoothstep(.71,3.38,t);
    float fuelFog=fuel*(1.-smoothstep(4.,16.,t));
    float scale=max(.52,radius);
    for(int i=0;i<64;i++,distance+=ds){
        vec3 p=eye+distance*ray;
        float h=max(0.,p.y);
        float range=length(p.xz);
        vec2 radial=p.xz/max(.15,range);
        vec3 c=p-vec3(-.35*t,top,.171*t);
        float ball=length(c)/scale;
        float bottom=1.-smoothstep(.28,2.04+.84*strength,h);
        vec3 uv=p/32.+vec3(.5,0.,.5);
        vec4 medium=vec4(0.,0.,0.,1.);
        if(Ground.z>.5)medium=texture3D(SmokeField,uv);
        else {
            // On a legacy context use the same front and heat as the solver.
            vec2 offset=p.xz+vec2(.76,-.29)*min(.45*h,t);
            float d=length(offset);
            float cap=(1.-smoothstep(.54,1.28,ball))*(1.-smoothstep(1.35,4.98,t));
            float width=.28+1.8*fuel+.28*h;
            float wake=(1.-smoothstep(.38,1.31,d/width))*(1.-smoothstep(top,top+scale,h));
            medium.x=(1.35*cap+.77*wake)*fuelFog;
            medium.y=fire*(cap+.88*wake);
            medium.z=powderFade*bottom*(1.-smoothstep(.39,1.17,range/max(.21,front)));
            medium.w=exp(-.86*medium.x-.35*medium.z);
        }
        float edge=range/max(.14,front);
        bool airHot=(fire>.003 && ball<1.81);
        bool atPad=(h<4.67 && range<7.92 && fuel>.0);
        bool sand=powderFade>.001 && h<4.1+2.1*strength && edge<1.63;
        if(!airHot && !atPad && !sand && dot(medium.xyz,vec3(1.))<.005)continue;
        // Anchor the large eddies in the transported smoke. Fine detail is
        // carried upward and to leeward, while grit sweeps along the surface.
        float drift=min(t,h*.56+.2);
        vec3 q=p+vec3(.76*drift,-t*(1.08+1.34*fuel),-.29*drift);
        q.xz-=radial*min(.52*front,.32*range)*bottom;
        q+=vec3(.24,-.49,.13)*t+.29*vec3(sin(p.y*1.43-t*1.44),sin(p.z*2.2+.71*t),sin(p.x*1.54+.6*t));
        q=mix(q,c*(4.39/scale)+vec3(.233,-1.54,.29)*t,fire*.91);
        vec3 eddy=vec3(gas(.66*q),gas(.56*q+16.),gas(.68*q.yzx+38.))-.5;
        q+=1.2*eddy;
        q+=(gas(q*1.38)-.5)*.513;
        float n=detail(1.21*q);
        float strands=gas(7.9*q);
        float mixN=n+.092*(strands-.5);
        float mantle=smoothstep(.287,.67,mixN);
        float roll=gas(.53*q+vec3(.4,3.,.09));
        float curls=mixN-.5+.42*(roll-.5);
        if(Ground.z>.5){
            vec3 curl=vec3(eddy.x,eddy.z,eddy.y)*.043+vec3(.46,-.29,.34)*curls*.072;
            vec4 other=texture3D(SmokeField,uv+curl*mix(1.24,.43,bottom));
            medium=mix(medium,other,.91);
        }
        float dust=medium.z*powderFade*(.17+1.18*mantle)*(.44+.52*roll);
        float pocketDust=gas(p*.91-vec3(-.32*t,.64*t,.13*t)+1.9*eddy);
        if(Span.y>.5 && Ground.z>.5){
            float debris=smoothstep(3.5,5.92,t)*(1.-smoothstep(11.,15.,t));
            dust+=debris*medium.z*(.23+1.21*mantle)*(.41+.86*roll);
        }
        dust*=.26+1.36*smoothstep(.24,.76,pocketDust);
        if(sand){
            float gust=gas(vec3(3.42*radial,2.));
            float lance=gas(vec3(8.54*radial,2.));
            float s=edge*(.68+.63*gust+.37*eddy.z+.13*(pocketDust-.5));
            float ring=exp(-19.*(s-.74)*(s-.74));
            float height=(.07+(.82+.62*strength)*smoothstep(.0,.67,t)+.31*t)*(.41+.69*ring);
            height*=.41+.96*pocketDust+1.26*max(.0,eddy.x);
            float wall=1.-smoothstep(.12,1.16,h/height-1.13*curls);
            float cloud=wall*(1.-smoothstep(.67,1.19,s-.39*curls));
            float spoke=smoothstep(.59,.91,lance)*max(.0,1.-abs(h-range*(.23+.92*gust))*1.04);
            float tier=.17+.61*ring+.87*smoothstep(.54,.83,lance+.33*curls);
            dust+=powderFade*(cloud*(.021+1.35*mantle)*tier+spoke*1.64*(1.-smoothstep(.1,1.15,s)));
            // Powder travels across the apron before the buoyant cloud rises.
            float frontH=(.267+1.71*strength)*smoothstep(.0,.73,t)*(.56+.71*gust+.42*mantle);
            float lip=exp(-40.*pow(abs(edge+.223*(gust-.5)+.164*curls-1.16),2.));
            float soil=smoothstep(.02,.26,t)*(1.-smoothstep(.87,3.36,t));
            dust+=powderFade*lip*soil*(1.81+2.12*mantle)*smoothstep(-.08,.38,frontH-h+.29*curls);
            float plume=length(vec3(p.x+.31*t,(h-.39*t)*.58,p.z-.12*t));
            float core=1.-smoothstep(.06,.54+1.88*strength+min(1.,t),plume-.98*curls);
            dust+=powderFade*core*(.23+1.84*mantle)*smoothstep(.0,.25,t);
        }
        float soot=medium.x*live*(.036+1.74*mantle)*(.29+1.28*roll);
        soot*=.67+.87*smoothstep(.071,.862,pocketDust-.22*eddy.z);
        soot*=.82-.362*smoothstep(2.05,6.02,t);
        float hot=medium.y*(.29+.73*roll+.53*mantle);
        float burn=.0;
        float firelight=.0;
        if(airHot){
            vec3 uvFire=c/scale;
            float pocket=.57*gas(q*1.28+vec3(.47,.81*t,.09))+.43*gas(q*.721+vec3(5.,-.34*t,9.));
            float plume=gas(uvFire*2.29+vec3(11.,5.33-t*.41,12.46));
            vec2 branchData=combustion(uvFire+.193*eddy,t);
            float age=max(.0,t-branchData.y);
            float d=branchData.x-.449*curls-.26*(plume-.5);
            float shell=1.-smoothstep(-.184,.073,d);
            float edgeGas=smoothstep(-.28,.036,d);
            float split=smoothstep(.27,1.21,age);
            float carbon=split*(.37+.41*mantle+.56*roll);
            float coat=smoothstep(-.26,.158,d+.34*(roll-.5));
            float heat=fire*exp(min(1.19,.44*branchData.y*t))*(1.+.28*smoothstep(.73,1.64,t));
            heat*=.764+.536*smoothstep(.29,.75,pocket);
            float torch=smoothstep(.031,.72,.849*pocket+.373*strands-.44*coat);
            burn+=heat*shell*(.38+1.14*torch+.29*strands)*max(.04,1.-carbon*coat);
            soot+=fuel*carbon*(1.-smoothstep(2.01,3.5,t))*shell*(.127+1.18*edgeGas);
            firelight=heat*(1.-smoothstep(.0,.49,d))*(.33+.81*roll);
        }
        if(atPad){
            float pools=gas(vec3(p.xz*1.37,11.23));
            float tongue=range/(.27+3.28*fuel)+h*(.423+.42*(1.-pools));
            float jet=gas(vec3(p.xz*2.91+eddy.xy*.37,h*.61-t*2.26));
            float source=1.-smoothstep(.27,1.28,tongue-1.14*curls-.81*(pools-.5));
            float patches=smoothstep(.15,.76,pools*.61+.54*jet+.3*curls);
            burn+=flame*source*(.29+patches*(1.82+5.52*mantle+1.59*roll));
            // Pockets outside the main impact rekindle as the plume leaves the deck.
            vec3 outUV=p+vec3(.331*h,0.,-.126*h);
            float fuelBed=gas(vec3(outUV.xz*.721,2.63));
            float after=smoothstep(.52,.89,fuelBed+.14*curls);
            after*=1.-smoothstep(.22,1.48,h-.69*mantle-.86*curls);
            after*=1.-smoothstep(.22,6.81*fuel+.73,range);
            burn+=flame*after*(.3+7.71*jet+3.06*roll);
            // Small, hot pockets remain low among the scattered metal.
            vec2 foot=outUV.xz+vec2(.24,-.1)*h+.31*eddy.xy;
            float remnant=gas(vec3(foot*1.46,.93));
            float spark=gas(vec3(foot*4.39,h*1.416-t*2.84));
            float root=(.27+2.81*fuel);
            float depth=range/root+.27*h-.412*remnant-.422*curls;
            float flare=smoothstep(.251,.94,.612*jet+.46*remnant+.25*spark-.12*h);
            float burnt=1.-smoothstep(.13,1.02,depth);
            float embers=smoothstep(1.32,3.45,t)*flame*(.96+.35*sin(4.1*t+5.*remnant));
            burn+=embers*burnt*flare*(3.5+17.39*flare+4.12*strands);
            soot+=embers*2.23*burnt*max(.0,.75-flare)*smoothstep(.11,1.8,h);

        }
        burn+=.259*pulse*max(.0,hot-.48)*(.16+mantle);
        float spots=smoothstep(.49,.837,.44*mixN+.56*roll+.22*eddy.x);
        burn+=.61*spots*max(.0,hot-.374)*fuel;
        float carbon=soot*mix(1.05,.61,smoothstep(.16,.87,burn));
        float density=dust*.94+carbon+burn*2.34;
        if(density<.003)continue;
        float lit=clamp(.43+2.42*(mixN-gas(1.21*q+sun*.51)),.0,1.);
        float ambient=smoothstep(.0,10.,h);
        float reach=medium.a;
        vec3 sandTint=mix(vec3(.19,.157,.13),vec3(.956,.903,.824),
                          clamp(.027+lit*.49+reach*.44+.1*eddy.y,.0,1.));
        float backscatter=.04+.144*ambient+.96*pow(max(.0,reach),.42)*(.186+1.16*lit);
        vec3 charTint=mix(vec3(.041,.041,.046),vec3(.472,.469,.459),clamp(backscatter,.0,1.));
        vec3 scattering=mix(sandTint,charTint,carbon/max(.0001,dust*.89+carbon));
        float glow=fire/(.49+1.43*ball*ball)+flame/(.32+.118*range*range+.173*h*h);
        float ember=min(1.,.158*hot);
        scattering+=vec3(1.,.248,.033)*(glow*.43+ember*.31+.23*firelight)*(.29+.77*mantle);
        float temp=clamp(.712*burn+.045*hot+.115*mantle,0.,1.);
        vec3 radiant=mix(vec3(.607,.063,.006),vec3(1.29,.426,.026),smoothstep(.04,.54,temp));
        radiant=mix(radiant,vec3(1.34,1.13,.739),smoothstep(.41,1.,temp));
        vec3 radiance=mix(scattering,radiant,smoothstep(.031,.57,burn));
        float absorb=1.-exp(-min(10.,density*ds));
        outgoing+=visibility*absorb*radiance;
        visibility*=1.-absorb;
        if(visibility<.009)break;
    }
    return vec4(outgoing,1.-visibility);
}
// Plume.x: age, y: column optical density, z: reflected engine light.
// Span.x: radial front, y: vertical scale, z: loose dust / condensation.
float field(vec3 p, out vec3 q, out float lip) {
    // A jet entrains grains at ground level; a turbulent outer roll lifts them.
    float t=Plume.x;
    vec2 u=p.xz+vec2(.34,-.16)*t;
    float radius=max(.001,length(u));
    vec2 dir=u/radius;
    float gust=gas(vec3(dir*3.1,t*.46))-.5;
    float eddy=gas(vec3(u*.73,t*.5))-.5;
    float fold=.56*dir.x*dir.y+.33*dir.x-.21*dir.y;
    float s=radius/(Span.x*(.91+.38*gust+.13*fold+.12*eddy));
    float h=p.y/Span.y;
    float ridge=exp(-24.*(s-.66)*(s-.66));
    float height=.26+.61*ridge+.32*eddy+.27*gust;
    float shell=min(1.05-s*s,(height-h)*1.52);
    shell=min(shell,(p.y+.075)*5.);
    shell-=.46*(1.-smoothstep(.04,.45,s))+.29*s;
    float roll=2.8*h-4.6*s+2.1*t+1.8*eddy;
    float travel=1.94*t-.94*ridge*h+.19*eddy;
    q=vec3(u-dir*(travel+.43*ridge*sin(roll)), p.y-.36*t+.51*ridge*cos(roll));
    q=q.xzy*vec3(2.02,2.55,2.02)/(1.+t*.15);
    q+=.52*vec3(eddy,gas(q.yzx*.69+19.)-.5,gust);
    lip=s;
    return shell;
}
// Crosswind and the flame deflector feed two lateral wall jets.
// Their fronts roll up while older water vapour collects behind the mount.
float envelope(vec3 p,float t,out vec3 uv,out float rim) {
    vec2 v=p.xz+vec2(.64,.62)*t;
    v.y*=v.y<.0?1.15:1.39;
    float r=max(.001,length(v));
    vec2 d=v/r;
    float angle=gas(vec3(d*2.21,t*.24+39.))-.5;
    float R=Span.x*(.724+.239*d.x*d.x+.352*angle-.092*d.y+.036*d.x);
    float s=r/R;
    rim=s;
    float h=p.y/Span.y;
    float roll=clamp(1.-abs(s-.724)*2.13,0.,1.);
    // The wave rises fastest in the lee of the mount and along the two outlets.
    float rear=1.-smoothstep(-.39,.71,d.y);
    float lift=.42+.16*rear+.39*abs(d.x);
    float jet=1.-smoothstep(.05,.6,abs(d.y+.17));
    float tilt=gas(vec3(v/(.94+.82*t),.37-t*.69));
    float bank=.455+.505*exp(-15.*(s-.59)*(s-.59))+.069*jet+.13*rear*(1.-s);
    float height=bank*lift+.52*(tilt-.5)+.21*angle+.12*sin(5.33*d.x+2.05*d.y+.7*t);
    float edge=1.27-1.24*s*s;
    float density=min(edge,1.43*(height-h));
    density=min(density,(p.y+.154)*3.9);
    // Column below the nozzle, narrow and almost clear at its centre.
    float sleeve=1.-smoothstep(.022,.183,s);
    density-=sleeve*h*(.76-.52*smoothstep(1.39,3.75,t));
    float jetFeed=1.-smoothstep(.04,.6,s+.17*d.y);
    density+=jetFeed*(.32+.21*rear+.16*tilt)*smoothstep(.19,1.36,t);
    float norm=1./(1.+t*.456);
    vec2 torus=d*min(.46*r,(1.93*t-1.42*h*roll+.33*tilt));
    uv=vec3(v-torus,p.y-t*1.22+roll*.85).xzy*(1.46*norm);
    uv+=.64*vec3(tilt,angle,gas(uv*.72+47.));
    float small=gas(uv*1.9+.473*t);
    uv.y+=.23*small;
    uv.xz+=vec2(.36*small,.42*tilt);
    density+=.22*(small-.5);
    return density;
}
vec4 deluge(vec3 eye,vec3 ray,float stop) {
    float t=max(.0,Plume.x);
    vec3 lim=vec3(Span.x*1.4+t,Span.y*1.52,Span.x*1.56+t);
    vec3 low=(vec3(-lim.x,-.073,-lim.z)-eye)/ray;
    vec3 high=(vec3(lim.x,lim.y,.63*lim.z)-eye)/ray;
    vec3 a=min(low,high),b=max(low,high);
    float nearT=max(.01,max(max(a.x,a.y),a.z));
    float farT=min(stop,min(min(b.x,b.y),b.z));
    if(nearT>=farT)return vec4(.0);
    float along=-dot(eye.xz,ray.xz)/max(.0001,dot(ray.xz,ray.xz));
    vec3 jet=eye+ray*along;
    float axial=Jet.x-jet.y;
    float dia=Jet.z+min(3.9,max(0.,axial))*.089;
    float projected=1.-smoothstep(.42,1.52,length(jet.xz)/max(.01,dia));
    projected*=smoothstep(-.23,.03,axial)*(1.-smoothstep(Jet.y*.45,Jet.y,axial));
    projected*=smoothstep(-.023,.18,stop-along)*step(.001,Jet.z);
    farT=mix(farT,clamp(along,nearT,farT),projected);
    float ds=(farT-nearT)/52.;
    float phase=rayOffset();
    vec3 p=eye+ray*(nearT+ds*(.239+.522*phase));
    vec3 light=vec3(0.);
    float trans=1.;
    float forward=pow(max(0.,dot(ray,sun)),5.);
    float stride=.29+.149*t;
    float strength=smoothstep(.0,.16,t);
    float drive=Plume.z*(.99+.058*sin(58.*t)+.035*sin(35.*t));
    for(int j=0;j<52;j++,p+=ds*ray) {
        vec3 q; float rim;
        float boundary=envelope(p,t,q,rim);
        if(boundary<-.48)continue;
        float eddy=detail(q*1.07);
        float fill=boundary+1.365*(eddy-.494)+.15*(gas(12.76*q)-.5);
        if(fill<=.0)continue;
        float rho=smoothstep(.02,.54,fill)*Plume.y*(1.-.943*projected);
        float opacity=1.-exp(-rho*ds);
        // Short and long probes resolve cast shadows and silver linings separately.
        vec3 sq; float edge;
        float nearSun=envelope(p+sun*stride,t,sq,edge);
        nearSun+=1.47*(.72*gas(sq)+.28*gas(sq.yzx*2.19+vec3(31.,14.,57.))-.5);
        float farSun=envelope(p+sun*stride*3.38,t,sq,edge)+.91*(gas(sq)-.5);
        float occl=2.36*max(.0,nearSun+.031)+3.37*max(.0,farSun+.042);
        float self=clamp(.55*fill,.0,1.);
        float h=clamp(p.y/Span.y,0.,1.);
        float high=smoothstep(.0,1.,.79*h+.44*rim+.06);
        float solar=exp(-occl-.54*self);
        float silver=pow(1.-min(1.,fill*2.23),2.)*solar;
        vec3 sky=vec3(.355,.400,.448)*(.72+.56*high-.36*self);
        vec3 c=sky+vec3(.499,.448,.386)*(solar+.19*silver)*(.87+.13*high);
        c+=vec3(.044,.037,.028)*(solar+forward)*high;
        float dust=strength*smoothstep(.19,.84,rim+.25*(eddy-.5))*(1.-smoothstep(.06,.64,h));
        c*=mix(vec3(1.),vec3(1.224,1.032,.836),dust);
        vec3 lamp=p-vec3(0.,min(Jet.x*.61,1.71),0.);
        lamp.y*=1.38;
        float heat=drive*exp(-.057*t)/(1.+.58*dot(lamp,lamp));
        float flicker=.35+.78*eddy+.29*min(1.,occl);
        c+=vec3(.825,.269,.058)*heat*flicker;
        c+=vec3(.153,.039,.006)*drive*exp(-.357*length(lamp))*(1.-h);
        float pool=length(p.xz);
        c+=vec3(.037,.028,.019)*exp(-.096*pool)*high;
        c=mix(c,vec3(.606,.597,.572),.105*(1.-h));
        light+=trans*opacity*c;
        trans*=1.-opacity;
        if(trans<.008)break;
    }
    // The opaque, intensely lit part of the plume masks the far gantry.
    float white=projected*(1.-smoothstep(.22,1.06,axial/Jet.y));
    float kernel=white*exp(-1.41*dot(jet.xz,jet.xz)/max(.004,dia*dia));
    vec3 tint=mix(vec3(.78,.913,1.),vec3(1.,.54,.193),smoothstep(.14,.68,axial/Jet.y));
    light+=trans*tint*kernel*.443;
    return vec4(light,1.-trans);
}
void main(){
    vec3 ray=Forward+screen.x*Right+screen.y*Up;
    float depth=texture2D(Depth,.5*(screen+1.)).r;
    float stop=.11/(1.-depth*(1.-.11/395.))*length(ray);
    ray=normalize(ray);
    vec3 eye=Eye-Centre;
    if(Span.z>1.5){gl_FragColor=impactCloud(eye,ray,stop);return;}
    if(Span.z<.5){gl_FragColor=deluge(eye,ray,stop);return;}
    vec3 bound=vec3(Span.x*1.38+Plume.x*.63,Span.y*1.68,Span.x*1.38+Plume.x*.33);
    vec3 low=(vec3(-bound.x,-.055,-bound.z)-eye)/ray;
    vec3 high=(bound-eye)/ray;
    vec3 a=min(low,high),b=max(low,high);
    float entry=max(.01,max(max(a.x,a.y),a.z));
    float leave=min(stop,min(min(b.x,b.y),b.z));
    if(entry>=leave){gl_FragColor=vec4(0.);return;}
    // A translucent exhaust does not write opaque depth. Clip the medium against
    // the hot core separately, keeping the steam in front of it backlit.
    vec3 across=ray-JetAxis*dot(ray,JetAxis);
    float along=-dot(eye-JetOffset,across)/max(.0001,dot(across,across));
    vec3 nearJet=eye-JetOffset+ray*along;
    float offset=dot(nearJet,JetAxis);
    float axial=Jet.x+offset;
    float radius=Jet.z+min(2.9,max(0.,axial))*.068;
    float projected=1.-smoothstep(.39,1.55,length(nearJet-offset*JetAxis)/max(.001,radius));
    projected*=smoothstep(-.13,.04,axial)*(1.-smoothstep(Jet.y*.45,Jet.y,axial));
    projected*=smoothstep(-.016,.15,stop-along)*step(.001,Jet.z);
    leave=mix(leave,clamp(along,entry,leave),projected);
    float ds=(leave-entry)/42.;
    float phase=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711,.00584))));
    vec3 p=eye+ray*(entry+ds*(.32+.36*phase));
    vec3 scatter=vec3(0.);
    float trans=1.;
    float forward=pow(max(0.,dot(ray,sun)),5.);
    for(int j=0;j<42;j++,p+=ds*ray) {
        vec3 q;float rim;
        float v=field(p,q,rim);
        if(v<-.53) continue;
        float n=detail(q);
        float fill=v+1.63*(n-.49);
        if(fill<=.0) continue;
        float rho=smoothstep(.0,.83,fill)*Plume.y*(1.-.91*projected);
        float opacity=1.-exp(-rho*ds);
        vec3 sq;float sl;
        float shade1=field(p+sun*.41,sq,sl);
        shade1+=1.84*(gas(sq)-.5);
        float shade2=field(p+sun*1.05,sq,sl);
        shade2+=1.25*(gas(sq)-.5);
        float shadow=1.67*max(0.,shade1+.04)+2.53*max(0.,shade2+.1);
        float h=clamp(p.y/Span.y,0.,1.);
        float inCloud=clamp(.65+.39*h-.44*fill+.12*rim,.21,.96);
        float scatterSun=exp(-shadow-.35*fill);
        vec3 c=vec3(.364,.417,.49)*(.45+.66*inCloud);
        c+=vec3(.457,.408,.341)*scatterSun*(.71+.29*inCloud);
        c+=vec3(.087,.094,.103)*h+forward*.039;
        c*=vec3(1.17,1.0,.81);
        c+=vec3(.164,.130,.076)*scatterSun*(.35+.65*rim);
        vec3 lamp=p-JetOffset-vec3(0.,.45,.0);
        float hot=Plume.z/pow(1.+dot(lamp,lamp)*.57,1.49);
        c+=vec3(1.,.335,.075)*hot*(.77+.32*fill+.42*shadow);
        c+=vec3(.213,.064,.009)*Plume.z*exp(-.514*length(lamp))*(1.-h);
        scatter+=trans*opacity*c;
        trans*=1.-opacity;
        if(trans<.016)break;
    }
    gl_FragColor=vec4(scatter,1.-trans);
}
"""
)


CAMERA_FRAGMENT = """
#version 120
varying vec2 screen;
uniform sampler2D Frame,Depth,Mist;
uniform vec3 Sampling,Exposure,Optics,Sun;
uniform vec3 Ripple, Wet;
// A bead of water refracts a small patch of the actual frame; the HUD is drawn later.
vec4 waterBead(vec2 uv, float cells, float density, float seed) {
    float t=Wet.x;
    seed+=Wet.y*.167;
    vec2 grid=vec2(cells*Sampling.y/Sampling.x,cells);
    vec2 p=uv*grid;
    float lane=floor(p.x);
    float drift=fract(sin(lane*1.53+seed)*417.13);
    float slide=(.085+.63*drift)*t*t;
    p.y-=slide*cells;
    vec2 id=floor(p);
    vec3 h=fract(vec3(id.x,id.y,id.x)*vec3(.1031,.11369,.13787)+seed);
    h+=dot(h,h.yzx+19.19);
    h=fract((h.xxy+h.yzz)*h.zyx);
    if(h.z>density)return vec4(0.);
    vec2 v=fract(p)-.5-(h.xy-.5)*vec2(.53,.45);
    float size=.023+.081*h.x*h.x;
    v.x+=.026*sin(t*6.+h.y*15.);
    v.y/=1.+1.43*slide;
    v.x*=1.+(.11+.22*drift)*smoothstep(0.,size,v.y);
    v/=size;
    float r=dot(v,v);
    if(r>1.36)return vec4(0.);
    float soft=1.-smoothstep(.50,1.32,r);
    float bulb=sqrt(max(.0,1.-r));
    float shine=exp(-18.*dot(v-vec2(-.35,.42),v-vec2(-.35,.42)));
    float edge=exp(-12.*(r-.71)*(r-.71));
    return vec4(-v*bulb*size*1.23/grid, .57*shine+.23*edge*max(.0,-v.y), .33*edge+.06)*soft;
}
float linearDepth(vec2 uv){
    return .11/(1.-texture2D(Depth,uv).r*(1.-.11/395.));
}
uniform vec3 AirStart,AirEnd,AirJet;
// Projected mixing layer outside the emissive core, advected away from the bell.
vec2 refractAir(vec2 uv) {
    vec2 aspect=vec2(Sampling.y/Sampling.x,1.);
    vec2 jet=(AirEnd.xy-AirStart.xy)*aspect;
    float l=max(.0001,length(jet));
    vec2 axis=jet/l;
    vec2 side=vec2(-axis.y,axis.x);
    vec2 delta=(uv-AirStart.xy)*aspect;
    float fraction=dot(delta,axis)/l;
    if(fraction<.01 || fraction>1.31)return uv;
    float width=max(AirJet.x,.001);
    float offset=dot(delta,side);
    float radius=width*(1.28+2.36*fraction);
    float r=abs(offset)/radius;
    if(r>1.62)return uv;
    float reach=smoothstep(.01,.17,fraction)*(1.-smoothstep(.76,1.31,fraction));
    float weight=reach*(1.-smoothstep(.52,1.57,r))*smoothstep(.03,.53,r+.14*fraction);
    if(Exposure.x>.001){
        float depth=mix(AirStart.z,AirEnd.z,clamp(fraction,0.,1.));
        weight*=smoothstep(-.81,-.06,linearDepth(uv)-depth);
    }
    float time=AirJet.y;
    float u=offset/width;
    float v=fraction*l/width;
    // Slow rolling plumes and fine counter-rotating eddies share one flow direction.
    float roll=sin(1.56*v-14.*time+.81*u+2.05*sin(1.18*u+.78*v-7.*time));
    float eddy=cos(3.5*u-2.6*v+18.3*time+1.78*roll);
    float ripple=sin(7.37*u+3.94*v-27.*time+1.38*eddy);
    vec2 shift=side*(roll+.67*eddy+.36*ripple)+axis*(.28*ripple+.34*eddy);
    float amount=AirJet.z*weight*min(.0032,width*.39)*smoothstep(.11,.54,l/width);
    return clamp(uv+shift*amount/aspect,.001,.999);
}
// Opposite depths cancel over planar surfaces. Steep silhouettes are excluded.
float cavity(vec2 uv,vec2 stepUV,float z,float radius) {
    float a=(z-linearDepth(uv-stepUV))/radius;
    float b=(z-linearDepth(uv+stepUV))/radius;
    vec2 dz=vec2(a,b);
    vec2 weight=1.-smoothstep(vec2(.65),vec2(2.65),abs(dz));
    return max(0.,dot(clamp(dz,-.67,.67),weight)-.031);
}
vec4 gatherMist(vec2 uv,float z) {
    // Reconstruct the low-resolution medium using full-resolution depth for occlusion.
    vec2 px=Optics.xy;
    vec2 f=uv/px-.5;
    vec2 start=(floor(f)+.5)*px;
    vec2 m=fract(f);
    vec4 fog=vec4(0.);
    float total=0.;
    for(int i=0;i<4;i++){
        vec2 off=vec2(mod(float(i),2.),floor(float(i)*.5));
        vec2 at=start+off*px;
        vec2 w=mix(1.-m,m,off);
        float delta=abs(linearDepth(at)-z)/max(1.,.076*z);
        float k=(w.x*w.y+.035)/(1.+12.*delta*delta);
        fog+=k*texture2D(Mist,at);
        total+=k;
    }
    fog/=max(.0000001,total);
    // A steep depth edge can leave all four neighbours at a different range.
    // Fall back to local transmittance instead of punching holes through smoke.
    fog=mix(texture2D(Mist,uv),fog,smoothstep(.005,.19,total));
    // Smooth integration noise only over uninterrupted fog, never across silhouettes.
    if(total>.94 && fog.a>.011) {
        vec2 r=px*.82;
        vec4 neighbours=texture2D(Mist,uv+vec2(r.x,0.))+texture2D(Mist,uv-vec2(r.x,0.));
        neighbours+=texture2D(Mist,uv+vec2(0.,r.y))+texture2D(Mist,uv-vec2(0.,r.y));
        fog=mix(fog,neighbours*.25,.393);
    }
    return fog;
}

vec3 bloom(vec2 at) {
    vec3 c=texture2D(Frame,at).rgb;
    float y=dot(c,vec3(.34,.52,.14));
    return c*smoothstep(.822,.994,y);
}
void main() {
    vec2 uv=.5*(screen+1.);
    vec2 d=Sampling.xy;
    // Refraction at the expanding front. This displaces the background,
    // while HUD text and controls are composited later.
    if (Ripple.z>.0) {
        vec2 delta=(uv-Ripple.xy)*vec2(d.y/d.x,1.);
        float r=length(delta);
        float x=(r-Ripple.z)/(.023+.064*Ripple.z);
        float front=x*exp(-1.17*x*x);
        uv-=delta/max(.03,r)*front*vec2(d.x/d.y,1.)*.0072*(1.-smoothstep(.4,1.23,r));
    }
    if(AirJet.z>.004)uv=refractAir(uv);
    vec4 bead=vec4(0.);
    if(Wet.z>.001){
        bead=waterBead(uv,8.,.37,9.42)+waterBead(uv,21.,.16,31.8)*.78;
        bead*=Wet.z*(.48+.52*smoothstep(.20,.47,length(screen)));
        uv=clamp(uv+bead.xy,.001,.999);
    }
    vec3 col=texture2D(Frame,uv).rgb;
    vec3 mean=.25*(texture2D(Frame,uv+vec2(d.x,0.)).rgb
                  +texture2D(Frame,uv-vec2(d.x,0.)).rgb
                  +texture2D(Frame,uv+vec2(0.,d.y)).rgb
                  +texture2D(Frame,uv-vec2(0.,d.y)).rgb);
    float exposure=Exposure.z;
    float macro=Exposure.x;
    float occlusion=0.;
    vec4 fog=vec4(0.);
    if(macro>.001){
        float z=linearDepth(uv);
        if(Exposure.y>.5)fog=gatherMist(uv,z)*smoothstep(.005,.96,macro);
        if(z<85.){
            vec2 proj=vec2(d.x/d.y,1.)*.122/max(1.,z);
            occlusion=cavity(uv,proj*vec2(.89,.23),z,.086);
            occlusion+=cavity(uv,proj*vec2(-.28,.72),z,.078);
            occlusion+=cavity(uv,proj*vec2(-1.13,1.58),z,.177);
            occlusion+=cavity(uv,proj*vec2(1.67,1.24),z,.174);
            occlusion=clamp(occlusion*.21,0.,.49)*macro*(1.-smoothstep(45.,85.,z));
        }
    }
    vec2 point=vec2(1.73,.61)*clamp(.00118/d.y,.82,2.9);
    vec3 halo=vec3(0.);
    for(int i=0;i<9;i++) {
        halo+=bloom(uv+point*d);
        point=mat2(-.73737,.67549,-.67549,-.73737)*point*1.237;
    }
    vec3 detail=clamp(col-mean,-.076,.076);
    col+=.16*detail;
    col*=1.-occlusion*vec3(.86,.83,.75);
    col=col*(1.-fog.a)+fog.rgb;
    float y=dot(col,vec3(.2126,.7152,.0722));
    // Keep warm specular shoulders and a small amount of sky fill in the shadows.
    vec3 cool=vec3(-.012,.003,.014);
    vec3 warm=vec3(.039,.014,-.017);
    col=mix(vec3(y),col,.922-.074*Sampling.z);
    col+=mix(cool,warm,smoothstep(.17,.79,y))*clamp(4.*y*(1.-y),0.,1.);
    col+=halo*vec3(.018,.016,.014)*(.98-.72*col)*(1.-.84*fog.a);
    col+=.48*(col-.403)*col*(1.-col);
    col*=1.-.116*exposure*(1.-smoothstep(.61,1.,y));
    col=col*(1.-.31*max(vec3(0.),col-.84))+vec3(.009,.011,.014);
    // Diffraction from a six-blade aperture is visible only on a direct solar highlight.
    if(Sun.z>.001) {
        vec2 v=(uv-Sun.xy)*vec2(d.y/d.x,1.);
        float radius=length(v);
        float brightness=dot(texture2D(Frame,clamp(Sun.xy,.001,.999)).rgb,vec3(.31,.54,.15));
        float source=smoothstep(.765,.99,brightness)*Sun.z;
        float azimuth=atan(v.y,v.x+.000001)+.221;
        float spikes=pow(abs(cos(3.*azimuth)),56.)+pow(abs(sin(3.*azimuth)),153.)*.32;
        float glare=(.34*spikes+.27)*exp(-radius*18.4);
        float ghost=length(v+1.31*(Sun.xy-.5)*vec2(d.y/d.x,1.));
        col+=vec3(1.,.842,.594)*(glare+.053*exp(-radius*2.84))*source;
        col+=vec3(.044,.073,.054)*(1.-smoothstep(.029,.069,ghost))*source;
    }
    col=col*(1.-bead.w)+vec3(.91,.96,1.)*bead.z;
    col*=1.-.078*pow(dot(screen,screen)*.67,1.65);
    float noise=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711056,.00583715))+floor(Optics.z*24.)*.0337))-.5;
    col+=noise*(.006+.009*clamp(1.-abs(2.*y-1.),0.,1.));
    gl_FragColor=vec4(clamp(col,0.,1.),1.);
}
"""


# 撃破時だけ、接炎点からモデル表面を焼き切り、同じ位置に短い火柱を残す。
BURN_FRAGMENT = """
#version 120
varying vec3 eye, material;
varying vec2 uv;
uniform sampler2D NoiseMap;
uniform vec3 Centre;
uniform float Age, Size, Impact, Seed, Mesh;
float gas(vec3 pos) {
    vec3 cell=floor(pos), f=fract(pos);
    f=f*f*(3.-2.*f);
    vec2 tc=cell.xz+f.xz+vec2(37.,17.)*cell.y;
    vec2 pair=texture2D(NoiseMap,(tc+.5)/512.,-10.).rg;
    return mix(pair.r,pair.g,f.y);
}
void main() {
    vec3 ember=vec3(1.,.19,.018);
    vec3 core=vec3(1.,.88,.47);
    if(Mesh>.5) {
        vec3 p=(eye-Centre)/Size;
        float n=gas(p*7.+Seed)+.41*gas(p*23.+Seed);
        float front=8.6*Age+.54*(n-.69)-.65*length(p.xy-vec2(Impact,0.));
        if(front>.95) discard;
        vec3 color=mix(material,vec3(.105,.028,.012),smoothstep(-.15,.27,front));
        color+=ember*smoothstep(.045,.55,front)+core*smoothstep(.55,.89,front);
        gl_FragColor=vec4(color,1.);
        return;
    }
    // Integrate flowing tongues of fire. The first flare follows the contact point.
    float grow=smoothstep(0.,.21,Age);
    vec2 xy=(uv-.5)*vec2(3.45,-2.85);
    xy.x-=Impact*(1.-smoothstep(.0,.15,Age));
    xy.y+=.95*Age;
    float density=0., light=0.;
    for(int i=0;i<12;i++) {
        vec3 p=vec3(xy,(float(i)-5.5)*.145);
        vec3 flow=p*3.95+vec3(Seed,Age*9.5,Seed*.47);
        float n=gas(flow)-.5;
        float fine=gas(flow*2.63+vec3(n,Age*4.,n))-.5;
        float roll=n+.61*fine+.26*(gas(flow*7.22)-.5);
        float d=length(p/vec3(.19+.72*grow,.20+.39*grow,.27+.26*grow));
        float heat=1.04-d+.95*roll-1.9*max(Age-.18,0.);
        float edge=smoothstep(-.32,.34,heat);
        density+=edge;
        light+=max(heat,0.)*(.8+fine*.4);
    }
    float fade=1.-smoothstep(.25,.62,Age);
    float a=(1.-exp(-.42*density))*fade;
    float hot=light*(.70+.56*(1.-grow))*(1.-smoothstep(.16,.49,Age));
    vec3 color=vec3(.136,.076,.054)*a;
    color+=vec3(1.,.22,.014)*(1.-exp(-hot*2.4));
    color+=core*smoothstep(.51,2.75,hot);
    color+=vec3(.92,.79,.94)*smoothstep(1.25,3.8,hot);
    gl_FragColor=vec4(color, a);
}
"""


# 画面の手前を通る積雲。地球と同じ立体ノイズを使い、厚みと日陰を積分する。
MIST_FRAGMENT = """
#version 120
varying vec2 uv;
uniform sampler2D NoiseMap;
uniform vec3 Weather;
float field(vec3 p) {
    vec3 b=floor(p), f=fract(p);
    f=f*f*(3.-2.*f);
    vec2 texel=b.xy+vec2(37.,17.)*b.z+f.xy+.5;
    vec2 layer=texture2D(NoiseMap,texel/512.,-6.).rg;
    return mix(layer.r,layer.g,f.z);
}
float cloud(vec3 p) {
    vec3 pos=vec3(p.x*1.05,p.y,p.z);
    pos+=vec3(7.53*Weather.y-.11*Weather.x,.048*Weather.x,4.3);
    if(Weather.z<0.)pos.y*=1.46;
    float roll=field(pos*1.69);
    float n=.55*roll+.26*field(pos*3.83)+.13*field(pos*8.13)+.06*field(pos*18.7);
    float lobe=.066*sin(3.2*p.x+1.)+.033*cos(p.x*6.2+.31*Weather.x);
    float d=length(vec2(p.y-lobe,p.z))+.68*max(0.,abs(p.x)-1.84);
    return clamp(4.7*(.53-d+.94*(n-.44)),0.,1.);
}
void main(){
    vec2 xy=(uv-.5)*vec2(5.5,-2.);
    if(abs(xy.y)>.987)discard;
    vec3 colour=vec3(0.);
    float alpha=0.;
    vec3 sun=normalize(vec3(1.1,1.45,-.92));
    float jitter=.47+.06*texture2D(NoiseMap,gl_FragCoord.xy/512.).b;
    for(int i=0;i<16;i++) {
        vec3 p=vec3(xy,1.0-(float(i)+jitter)*.125);
        float d=cloud(p);
        if(d<.002)continue;
        float lit=clamp(.52+1.12*(d-cloud(p+.16*sun))+.38*p.y,.0,1.);
        float light=lit*lit*(.78+.20*field(p*3.7+Weather.y));
        vec3 sky=mix(vec3(.29,.408,.559),vec3(.638,.753,.866),clamp(.62+.77*p.y,.0,1.));
        vec3 haze=mix(sky,vec3(1.055,1.033,1.015),light);
        float storm=step(.0,Weather.z);
        haze=mix(haze,.50*haze+vec3(.01,.019,.079)+vec3(.42,.51,.85)*Weather.z*light,storm);
        float a=(1.-alpha)*(1.-exp(-1.43*d));
        colour+=a*haze;
        alpha+=a;
        if(alpha>.998)break;
    }
    float fade=(1.-smoothstep(.8,.991,abs(xy.y)))*(1.-smoothstep(2.23,2.74,abs(xy.x)));
    if(Weather.z>=0.)fade*=smoothstep(-1.35,-1.07,Weather.x)*(1.-smoothstep(.21,.65,Weather.x));
    else {
        // Deep in the bank, extinction covers gaps between the nearest cloud lobes.
        float depth=1.-smoothstep(.25,.59,abs(Weather.x));
        float edge=abs(xy.y)+.032*sin(3.1*xy.x+.6)+.028*cos(6.*xy.x-Weather.x);
        float fill=(1.-alpha)*depth*(1.-smoothstep(.695,.92,edge));
        vec3 scatter=mix(vec3(.405,.513,.632),vec3(.84,.888,.932),
                         smoothstep(-.8,.8,xy.y+.26*(field(vec3(xy*3.,Weather.y))-.5)));
        colour+=fill*scatter;
        alpha+=fill;
        fade*=1.-smoothstep(.79,1.148,abs(Weather.x));
    }
    gl_FragColor=fade*vec4(colour,alpha);
}
"""

# 隕石の運動方向と反対側に伸びる、密度の異なるガスと高温の核。
WAKE_FRAGMENT = """
#version 120
varying vec2 uv;
uniform sampler2D NoiseMap;
uniform float Age;
void main() {
    float u=uv.x;
    float y=uv.y*2.-1.;
    vec2 p=vec2((u-Age*.74)*12.,y*4.+2.);
    float n=texture2D(NoiseMap,(p+.5)/512.,-4.).r;
    float r=texture2D(NoiseMap,(p*3.5+17.)/512.,-4.).g;
    y+=u*(.147*sin(p.x*2.)+.24*(r-.5));
    float w=(.47+.34*u)*(.97-.52*u);
    float x=abs(y)/w;
    float fade=(1.-smoothstep(.05,1.,u))*(1.-smoothstep(.74,.99,abs(y)));
    float hot=exp(-x*x*(1.3+1.8*u))*fade*clamp(1.15+n*.62+r*.5-u*1.6,0.,1.);
    float ember=exp(-abs(x-.56)*6.)*(1.-u)*n;
    vec3 c=vec3(1.,.247,.036)*hot+vec3(.57,.62,.24)*pow(hot,3.)+vec3(.89,.215,.05)*ember;
    gl_FragColor=vec4(c,0.);
}
"""

FLYBY_FRAGMENT = """
#version 120
varying vec3 eye,normal,position,material;
varying vec2 uv;
uniform sampler2D NoiseMap;
uniform vec3 Fly,Jet;
void main() {
    vec3 V=normalize(-eye);
    vec3 N=normalize(cross(dFdx(eye),dFdy(eye)));
    bool rounded=uv.x>1.4;
    if(rounded)N=normalize(normal);
    if(dot(N,V)<0.)N=-N;
    vec3 R=reflect(-V,N);
    vec3 L=normalize(vec3(.90,1.,-1.44));
    float rim=pow(max(.0,1.-dot(N,V)),3.);
    float key=max(0.,dot(N,L));
    float halfTone=.5+.5*N.y;
    float shine=pow(max(.0,dot(R,L)),36.);
    vec3 jetVec=Jet-eye;
    float flicker=Fly.z/(1.47+.72*dot(jetVec,jetVec));
    float reflected=max(0.,dot(normalize(jetVec),N));
    vec3 fire=vec3(1.,.43,.097)*flicker*(.19+1.56*reflected);
    vec3 base=rounded?clamp(material/max(.36,uv.y),0.,1.):material;
    float metal=uv.x>3.2?1.:0.;
    vec3 colour=material;
    float spec=rounded?clamp(uv.x-2.,.0,1.):.0;
    float gloss=max(metal*.77,spec);
    vec3 ambient=mix(vec3(.334,.462,.573),vec3(.876,.927,1.),halfTone);
    vec3 diff=ambient+vec3(.827,.689,.528)*key;
    float height=Fly.y;
    vec3 sky=mix(vec3(.352,.638,.894),vec3(.008,.024,.069),height);
    vec3 earth=mix(vec3(.057,.17,.22),vec3(.055,.168,.341),height);
    vec3 env=mix(earth,sky,smoothstep(-.27,.088,R.y));
    env+=vec3(.719,.774,.819)*exp(-abs(R.y+.067)*11.);
    vec2 st=vec2(position.x+.34*position.z,position.y-.22*position.z);
    vec4 grain=texture2D(NoiseMap,(st*vec2(68.,163.)+3.)/512.);
    vec4 fine=texture2D(NoiseMap,(st*vec2(192.,387.)+29.)/512.);
    if(Fly.x>3.5) {
        // One sun and sky for the moving parts, clear coat and foil.
        vec3 keyLight=normalize(vec3(.54,.85,.49));
        float sunlit=max(0.,dot(N,keyLight));
        vec3 sun=vec3(1.,.889,.759);
        vec3 fill=mix(vec3(.32,.445,.61),vec3(.715,.829,.974),halfTone);
        vec3 enamel=rounded?clamp(material/max(.5,uv.y),0.,1.):material;
        float flash=pow(max(.0,dot(R,keyLight)),49.);
        vec3 paint=enamel*(fill+.83*sun*sunlit);
        paint+=.11*env+.23*rim*vec3(.74,.882,1.)+(.38+.59*spec)*flash*sun;
        if(Fly.x<4.5) {
            float foil=step(enamel.r*.91,enamel.g)*step(enamel.b*.95,enamel.g);
            float patina=.048*(grain.x-.5)+.041*(fine.y-.5);
            paint+=patina+foil*.16*env;
            if(enamel.b>enamel.r*2.2){
                paint+=.38*env+.21*vec3(.06,.28,.56)*rim;
            }
            if(enamel.g>.79 && enamel.r<.20)paint+=vec3(.14,.88,.65);
        } else if(Fly.x<5.5) {
            vec4 pores=texture2D(NoiseMap,st*.042+grain.rg*.002);
            float rind=.3*grain.g+.53*pores.r+.17*fine.z;
            float cracks=smoothstep(.625,.882,rind);
            float lava=smoothstep(.46,.63,pores.g)*(.13+.72*cracks);
            float heat=max(0.,dot(N,normalize(vec3(.35,-.95,.08))));
            vec3 ember=vec3(1.,.223,.043)*(lava+heat*.38+.68*rim+.52*pow(heat,4.));
            paint=vec3(.198,.153,.125)*(.45+rind)*(.55+sunlit)+ember;
            paint+=vec3(.44,.41,.19)*cracks+.133*shine;
        } else if(Fly.x<6.5) {
            // White rescue cross remains bright on the shaded side of the envelope.
            if(position.z>.404 && material.r>.92)paint=vec3(1.);
            else paint+=.22*enamel+.065*vec3(0.,1.,.4);
        }
        gl_FragColor=vec4(paint+fire,1.);
        return;
    }
    if(Fly.x>2.5) {
        // Amber glaze and browned patches follow the mesh as it tumbles.
        vec2 skinUV=vec2(position.x+.53*position.z,position.y-.37*position.z);
        float brown=texture2D(NoiseMap,(skinUV*9.2+3.)/512.).g;
        float crackle=.57*grain.r+.43*fine.b;
        float light=max(0.,dot(N,normalize(vec3(-.35,.77,.53))));
        float flash=pow(max(0.,dot(R,normalize(vec3(-.46,.81,.56)))),19.);
        if(uv.x<2.05) {
            colour=vec3(1.,.956,.833)*(.66+.44*light)+rim*.17;
        } else {
            vec3 glaze=vec3(.947,.362,.064)*clamp(base.r,.48,1.);
            float toast=smoothstep(.39,.84,.54*brown+.46*crackle);
            glaze=mix(glaze,vec3(.428,.084,.016),.73*toast);
            glaze*=.85+.30*crackle;
            colour=glaze*(.51+.585*light+.18*halfTone);
            colour+=vec3(1.,.63,.19)*(.47*flash+.29*rim+.23*shine) + vec3(1.,.84,.615)*.53*pow(flash,3.);
            colour+=vec3(1.,.20,.018)*Fly.y;
        }
        gl_FragColor=vec4(colour,1.);
        return;
    }
    if(Fly.x<.5) {
        // Polished canopy over segmented hardware. Sky stays horizontal as it turns.
        bool canopy=uv.x>2.82 && uv.x<3.2;
        float panel=atan(position.x,position.z)*2.54648;
        float seams=1.-smoothstep(.012,.047,abs(fract(panel+.5)-.5));
        float radius=length(position.xz);
        float vents=smoothstep(.495,.532,radius)*(1.-smoothstep(.664,.693,radius));
        float grooves=1.-smoothstep(.051,.109,abs(fract(radius*26.5+.5)-.5));
        vec3 alloy=(.22+.88*base)*diff+.4*env;
        alloy*=.86-.199*seams-.186*vents*grooves+.092*(grain.r-.5);
        alloy+=vec3(.339,.38,.47)*rim+vec3(1.,.887,.71)*shine*.68;
        alloy+=.49*pow(max(0.,dot(R,normalize(vec3(-.59,.46,.65)))),21.);
        if(base.b>base.r*1.81 || base.r>base.b*1.87)alloy=mix(alloy,base*1.14,.92);
        vec3 glass=mix(vec3(.019,.101,.172),env*.68+vec3(.012,.105,.154),.61+.39*rim);
        glass+=vec3(.185,.448,.765)*pow(1.-max(0.,N.y),3.);
        glass+=vec3(1.,.927,.764)*(1.84*shine+.29*pow(max(.0,dot(R,L)),8.));
        glass+=vec3(.289,.561,.759)*exp(-abs(position.y-.241)*42.);
        colour=canopy?glass:alloy;
    } else {
        bool gull=Fly.x<1.5;
        bool organic=rounded && metal<.5 && base.r<base.b*1.42 && base.b>.176;
        if(organic) {
            float fleck=.58*grain.z+.42*fine.b;
            if(gull) {
                float mantle=smoothstep(.039,.143,position.y+.04*fleck);
                mantle*=1.-smoothstep(.025,.206,position.x);
                base=mix(base,base*vec3(.58,.667,.772),mantle);
                float feathers=sin(234.*position.y+21.*position.x+5.63*grain.g);
                base*=1.+.061*feathers+.11*(fleck-.5);
            } else {
                vec4 mottled=texture2D(NoiseMap,(st*25.92+grain.gr*.61)/512.);
                float spots=smoothstep(.639,.824,mottled.x*.78+grain.b*.22);
                float back=smoothstep(-.21,.19,position.y+.13*(mottled.g-.48));
                base*=1.-.242*back-.398*spots*(.2+.8*back);
                base*=1.+.23*(fleck-.52)+.14*(mottled.r-.52);
            }
            colour=diff*base*(gull?.982:.947);
            colour+=rim*vec3(.231,.243,.249)+shine*.186;
            colour+=.082*pow(max(.0,dot(R,normalize(vec3(-.48,.63,.66)))),15.);
        } else if(rounded) {
            colour=base*diff+env*gloss*.218+gloss*shine;
            colour+=.22*gloss*pow(max(0.,dot(R,normalize(vec3(-.45,.392,.83)))),21.);
        } else colour*=.77+.31*N.y+.32*key;
    }
    gl_FragColor=vec4(clamp(colour+fire,.0,1.),1.);
}
"""

# endregion
