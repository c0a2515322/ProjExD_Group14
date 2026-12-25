"""ロケット箸つかみ

Game.update で飛行の各段階を進め、着陸時は④の回収条件で判定する。
通常プレイは SideGame、各担当のルールは features/、描画や物理演算は engine.py が担当する。
"""

from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass, field

import pygame as pg

import engine
from engine import (
    Controls,
    DamageEffects,
    FlightInstruments,
    Obstacles,
    Phase,
    Rocket,
    SkyCourse,
    Weather,
)

os.chdir(os.path.dirname(os.path.abspath(__file__)))


@dataclass
class World(engine.FlightState):
    """1回の飛行で使う担当機能。再挑戦時には各機能の状態を作り直す。"""

    obstacles: Obstacles = field(default_factory=Obstacles)  # ① 障害物・得点
    damage: DamageEffects = field(default_factory=DamageEffects)  # ② 耐久度・爆発
    weather: Weather = field(default_factory=Weather)  # ③ 雲
    instruments: FlightInstruments = field(
        default_factory=FlightInstruments
    )  # ⑤ 計器・スタビライザー

    @property
    def course(self) -> SkyCourse:
        """通常プレイの編隊、得点と降下の進み具合を返す。"""
        if not isinstance(self.obstacles, SkyCourse):
            raise TypeError("横視点のコースは通常プレイでのみ使用できます。")
        return self.obstacles


class Game(engine.Flight):
    """発射台での待機、打ち上げ、分離、降下、回収と失敗を管理する。"""

    def reset(self, round_number: int = 1) -> None:
        """前の挑戦の状態を破棄し、タイトル画面に戻す。"""
        initial = Rocket(x=engine.LAUNCH_X, z=engine.LAUNCH_Z, height=engine.LAUNCH_HEIGHT)
        self.world = World(rocket=initial, round_number=round_number)

    def check_contacts(self, dt: float) -> None:
        """①が検出した接触を②に渡す。耐久度だけが減り、位置と速度を保つ。"""
        w = self.world
        for hit in w.obstacles.update_obstacles(w, dt):
            w.damage.apply_damage(w, hit)

    def update(self, dt: float, controls: Controls, yaw: float) -> None:
        """dt 秒だけ飛行を進める。降下中の操作補正は⑤、回収の判定は④が担当する。"""
        w = self.world
        if w.paused:
            return
        w.time += dt
        w.elapsed += dt
        w.weather.update_clouds(w, dt)

        if w.phase in (Phase.RETURN, Phase.DESCENT) and w.rocket.broken:
            w.damage.break_apart(w)
        if w.phase == Phase.BREAKUP:
            if isinstance(w.obstacles, SkyCourse):
                w.obstacles.progress += dt * max(0.7, w.obstacles.progress_rate)
                w.obstacles.update_obstacles(w, dt)
            if w.damage.air is not None and w.damage.air.advance(w, dt):
                self.crash("空中分解")
        elif w.phase in engine.PRELAUNCH:
            if w.elapsed - dt < engine.COUNTDOWN_SECONDS - engine.DELUGE_LEAD <= w.elapsed:
                w.sound_events.append("spray")
            if w.phase == Phase.COUNTDOWN and w.elapsed >= engine.COUNTDOWN_SECONDS - 1e-9:
                self.ignite()
        elif w.phase in (Phase.ASCENT, Phase.SEPARATION, Phase.RETURN):
            self.update_launch(dt, controls, yaw)
        elif w.phase == Phase.DESCENT:
            self.update_descent(dt, controls, yaw)
        elif w.phase == Phase.CAPTURED:
            w.recovery.settle(w, dt)
        elif w.phase == Phase.CRASH:
            w.damage.update_explosion(w, dt)

        w.weather.update_airflow(w, dt)
        if w.phase in (Phase.DESCENT, Phase.CAPTURED):
            w.dust.advance(w, dt)


class SideGame(Game):
    """通常プレイ。横視点の回避、箸での回収、得点と再挑戦を管理する。"""

    def reset(self, round_number: int = 1) -> None:
        """通常プレイでは、最高点を引き継いで編隊を組み直す。"""
        previous = getattr(self, "world", None)
        best = max(previous.course.best, previous.course.score) if previous else 0
        super().reset(round_number)
        self.world.obstacles = SkyCourse(best=best)
        if previous and previous.course.seed is not None:
            self.world.course.seed = previous.course.seed + 1

    def begin_descent(self, *, from_return: bool = False) -> None:
        """手動回収からの動作確認でも、飛行中と同じカメラと計器を引き継ぐ。"""
        super().begin_descent(from_return=from_return)
        if not from_return:
            w = self.world
            w.course.progress = engine.fall_progress(w.rocket.height)
            w.liftoff_time = engine.COUNTDOWN_SECONDS
            w.time = w.liftoff_time + engine.APOGEE_AT + w.course.progress

    def retry(self) -> None:
        """再挑戦は軌道の最高点から始める。"""
        self.reset()
        w = self.world
        w.phase = Phase.RETURN
        w.flight_time = engine.SEPARATION_END
        w.flight_rate = engine.COAST_RATE
        w.rocket = Rocket(x=0, z=0, height=engine.APOGEE_HEIGHT, fuel=engine.STAGING_FUEL)
        w.liftoff_time = engine.COUNTDOWN_SECONDS
        w.time = w.liftoff_time + engine.ASCENT_SECONDS + engine.COAST_SECONDS

    def update_launch(self, dt: float, controls: Controls, yaw: float) -> None:
        """分離後の慣性上昇中に、降下用の平面へ滑らかにそろえる。"""
        if self.world.phase == Phase.RETURN:
            self.update_freefall(dt, controls, yaw)
            return
        super().update_launch(dt, controls, yaw)
        w = self.world
        if w.phase == Phase.SEPARATION:
            self.align_for_return()

    def capture(self) -> None:
        """アームがつかむと最後のボーナスを追加する。"""
        super().capture()
        course = self.world.course
        course.score += course.catch_bonus

    def update(self, dt: float, controls: Controls, yaw: float = 0.0) -> None:
        """通常の飛行を進め、回収や衝突が確定したら最高得点を更新する。"""
        super().update(dt, controls, yaw)
        c = self.world.course
        if not self.world.rocket.can_fire:
            c.burn_age = 0.0
        elif not self.world.paused and self.world.phase != Phase.RETURN:
            c.burn_age = c.burn_age + dt if self.world.thrusting else 0.0
        if self.world.phase in (Phase.CAPTURED, Phase.CRASH):
            c.best = max(c.best, c.score)


class HomeFlight(World):
    """ホームで見せる上昇中の機体。プレイ中の位置や得点は変えない。"""

    def __init__(self) -> None:
        """本編と同じ上段・下段、地球のシェーダー、噴射を利用する。"""
        super().__init__(
            phase=Phase.ASCENT,
            rocket=Rocket(x=0, z=0, height=66200),
            flight_time=engine.ASCENT_END - 1.0,
            thrusting=True,
            throttle=1.0,
        )
        self.look = pg.Vector2()

    def track(self, aim: tuple[float, float], dt: float) -> None:
        """ポインターをゆっくり追い、機体と遠景の間にわずかな視差をつける。"""
        self.look += (pg.Vector2(aim) - self.look) * (1 - math.exp(-4.7 * dt))

    @property
    def sun(self) -> engine.Point:
        """球面の接線よりわずかに高い位置を太陽の方向にする。"""
        return engine.home_sun(self)

    def view(self) -> tuple[pg.Vector3, float, float, float, float]:
        """カメラを緩やかに周回させ、傾いた画面の右側に機体を収める。"""
        return engine.home_view(self)


def main() -> int:
    """引数なしで通常プレイを開始する。"""
    if "--classic" in sys.argv or "--cinema" in sys.argv:
        if "--classic" in sys.argv:
            sys.argv.remove("--classic")
        return engine.run_classic(Game(), HomeFlight())
    return engine.run(SideGame(), HomeFlight())


if __name__ == "__main__":
    raise SystemExit(main())
