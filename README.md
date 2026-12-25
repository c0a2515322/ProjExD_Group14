# ロケット箸つかみ

プロジェクト演習D　14班　[共通リポジトリ](https://github.com/c0a2515322/ProjExD_Group14)

## ゲームの概要

種子島の発射場からロケットを打ち上げ、分離したブースターを2本のアーム「箸」でつかむ3Dゲームです。降下中に障害物をかわし、残った燃料で減速してアームの中央を目指します。

## 実行環境の必要条件

Python 3.10以上、Pygame 2.6.1、OpenGL互換プロファイル（GLSL 1.20対応）が必要です。Windows、Python 3.13.12で動作を確認しています。`fig` と `sound` も一緒に使います。

`ex5` で次のコマンドを実行します。Pygameが入っている場合は2行目だけで起動できます。

```powershell
python -m pip install pygame==2.6.1
python -B main.py
```

## 遊び方

1. ホームで「ゲーム開始」を選び、発射台で `Space` を押します。約15秒で高度約70 kmに達し、上段が分離します。
2. 横からの視点で `A` / `D` または左右キーを使って移動します。`Space` を押している間は逆噴射して燃料を消費します。
3. 視点が斜め上に移ったら `WASD` または方向キーで前後左右を調整します。地上32 mのアームに達する前に逆噴射して減速します。

`R` で降下から再挑戦、`P` で一時停止します。描画が重い場合はホーム右上の「軽」をクリックします。

## ゲームの実装

### 共通基本機能

[main.py](main.py) が発射待機、上昇、分離、降下、回収、再挑戦を管理します。[engine.py](engine.py) が飛行の物理演算、接触の検出、3D描画、効果音、画面と入力を担当します。

共通版では、障害物を2組4体と気球を1個だけ出します。接触しても耐久度と得点は変化しません。雲は背景に見えます。計器は箸との高低差と上向きを正とする鉛直速度を表示します。簡易回収の条件は、アーム通過時の中心からの距離が4 m以内、全方向を合わせた速さが6 m/s以下です。

共通コードと `features` のひな型には生成AIを使用しました。下の表は実装予定です。各自の機能ブランチで担当の処理を自分で実装し、担当欄に実装内容と確認結果を追記します。

### 分担追加機能

| 機能 | 担当者 | 開くファイル | 実装と確認のポイント |
| --- | --- | --- | --- |
| ① 障害物・得点 | 未定 | [obstacles.py](features/obstacles.py) | 編隊の出現、接触と極限回避の区別、撃破・連続成功・回収の得点。接触後に連続加点が切れるか試す。 |
| ② 耐久度・爆発 | 未定 | [damage.py](features/damage.py) | 被弾、無敵時間、修理、地上で燃える燃料の量。最初の編隊に当たり、次の気球で回復を試す。耐久度0と100も確認する。 |
| ③ 雲 | 未定 | [clouds.py](features/clouds.py) | 2層の高さ、視点と雲の流れ、雲の中で機体を隠す範囲。上下の雲を抜けるたびに再び機体が見え、雲の中でも動かせるか試す。 |
| ④ 回収判定 | 未定 | [landing.py](features/landing.py) | タワーとの接触、左右・前後・降下速度・水平速度による回収と失敗理由。各上限ちょうどと、少し超えた場合を試す。 |
| ⑤ 計器・スタビライザー | 未定 | [instruments.py](features/instruments.py) | 地面基準の高度、速度の向きと表示精度、機体の傾き。上昇から降下に移る瞬間と左右に切り返す動作を試す。 |

### 実装時のメモ

- ひな型の仮の戻り値を自分の処理に置き換えます。関数名、引数の順と単位は共有します。必要に応じて担当ファイルに補助関数を追加できます。
- ①の `should_spawn` と `pass_result`、④の `miss_reason`、⑤の `altitude` は、`None` を返す間だけ共通版の仮処理が動きます。実装したら戻り値の型ヒントも合わせます。③の `cloud_pass` は雲の外で `None` を返します。
- 変数と関数は `snake_case`、定数は `UPPER_CASE`、インデントは半角スペース4つ。型ヒント、docstring、判断の理由や単位が伝わるコメントを添えます。
- ゲームを起動せずに関数を試す場合は `ex5` で `python -B` を起動します。例として `from features import damage` の後に `damage.repair(95)` と入力し、気球の効果を確認できます。
- `python -B main.py --headless --resolution 864x512` で、画面を出さずに打ち上げから回収まで試せます。OpenGL環境は必要です。成功すると `CAPTURED`、失敗すると `CRASH` が表示されます。

## 参考資料・素材

- ゲームの参考作品は [SpaceX Starship The Game](https://starshipthegame.spacex.com/) です。空気密度の計算には [NASA の標準大気表 4.1.1](https://ntrs.nasa.gov/api/citations/20070032693/downloads/20070032693.pdf#page=16) を参照しました。
- 広域の地表は [NASA Blue Marble Next Generation](https://science.nasa.gov/earth/earth-observatory/blue-marble-next-generation/base-topography-bathymetry/)、九州周辺の標高は [NOAA NCEI ETOPO 2022](https://doi.org/10.25921/fd45-gt74) を加工しました。
- 種子島の標高は [国土地理院の標高タイル（DEM5A・DEM10B）](https://maps.gsi.go.jp/development/demtile.html) を加工しました。
- 九州・大隅諸島・発射場沿岸は [ESA WorldCover Sentinel-2 2021](https://esa-worldcover.org/en/data-access) の反射率データを切り出し、水域判定と色変換を行いました。© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium. [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
- 環境音と効果音は Sound で制作した音源を編集しました。

### 地表データの加工と出典

種子島南東部の起伏は地理院タイル「標高タイル（DEM5A・DEM10B）」を加工して作成。
出典：国土地理院 https://maps.gsi.go.jp/development/demtile.html
海岸・植生は衛星の反射率と標高から推定し、発射場付近はゲーム用に造成。樹冠や道路は演出。
九州・大隅諸島・発射場沿岸の地表と汀線は ESA WorldCover Sentinel-2 2021 の反射率から作成（切り出し・水域判定・色変換）。
© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021)
processed by ESA WorldCover consortium. CC BY 4.0 https://creativecommons.org/licenses/by/4.0/
https://esa-worldcover.org/en/data-access  https://doi.org/10.5281/zenodo.7254221
https://registry.opendata.aws/esa-worldcover-vito-composites/ （日本域の取得日 2026-12-25）
九州周辺の地形は NOAA NCEI, ETOPO 2022 15 Arc-Second Global Relief Model
（doi:10.25921/fd45-gt74、2026-12-25 取得）から海面より高い部分を切り出し標高を量子化したもの。
https://www.ncei.noaa.gov/products/etopo-global-relief-model
日本列島と広域の地表は NASA Earth Observatory の Blue Marble Next Generation
（2004年8月の D1 タイルおよび全世界の観測合成、陸上地形・海底地形の陰影付き）。
https://science.nasa.gov/earth/earth-observatory/blue-marble-next-generation/base-topography-bathymetry/
