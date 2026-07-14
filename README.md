# WF-1000XM6 motion capture

WF-1000XM6 の Android Head Tracker HID を直接読み取り、姿勢を CSV に保存しながらブラウザでリアルタイム表示します。

通常の起動経路では `sony-head-tracker.exe` を使用しません。以前使用していた EXE はカーネルドライバーではなく、Windows HID を読んで UDP に変換するユーザー空間ブリッジでした。現在は同じ役割を Python と HIDAPI で実装しています。

```text
WF-1000XM6
  -> OS 標準 Bluetooth / HID ドライバー
  -> Python + HIDAPI
  -> HID descriptor に基づくデコード
       -> CSV
       -> 127.0.0.1 の SSE
       -> ブラウザのライブ表示
```

## セットアップ

Python 3.10 以上を使用します。機器の読み取りに必要な外部依存は、Windows・Linux・macOS向けホイールが用意されている `hidapi==0.15.0` のみです。Web表示とCSV処理にはPython標準ライブラリしか使いません。

Windows PowerShell:

```powershell
cd C:\Users\syuma\suzukiyuma\get_imu_from_ear
.\setup.ps1
.\start-live.ps1
```

起動するとブラウザが開きます。手動で開く場合は次のURLです。

```text
http://127.0.0.1:8876/
```

LinuxまたはmacOS（`.venv-posix`を作成します）:

```bash
bash scripts/setup.sh
bash scripts/live.sh
```

LinuxではBlueZ・hidraw・udev権限、macOSではInput Monitoring権限が別途必要になる場合があります。BluetoothをWindowsが所有している通常のWSLでは、WSL内のPythonからHIDは見えません。その場合はPowerShellから直接起動するか、次のtmuxラッパーを使用してください。

## tmux（任意）

tmuxは監視用の任意レイヤーで、取得処理の必須要件ではありません。PowerShellから既定のWSLディストリビューションを使用して起動します。

```powershell
.\start-tmux.ps1
wsl -- tmux attach -t wf1000xm6-live
```

tmux内ではWindows側の `.venv\Scripts\python.exe` を起動するため、Bluetooth HIDもWebサーバーもWindows側で動作します。

- デタッチ: `Ctrl-b d`
- 停止: `Ctrl-c`
- ブラウザ: <http://127.0.0.1:8876/>

## ライブ表示

画面には以下を表示します。

- Quaternionによる3D姿勢
- 直近30秒のYaw・Pitch・Roll
- 直近30秒の受信間隔
- 受信レート、最終受信時刻、reset counter
- 角速度のゼロ埋め検出
- 加速度が公開されていないことの明示
- 現在の姿勢を表示上の0°に設定するボタン

起動後の最初の有効サンプルを正面としてリセンターします。CSVの`rotation_*`、Quaternion、Yaw/Pitch/Rollもこの相対姿勢です。

画面の「現在の姿勢を初期姿勢に設定」を押すと、そのブラウザでは現在の向きがYaw/Pitch/Rollすべて0°になります。3D姿勢・数値・角度グラフへ同じ基準を適用し、旧基準のグラフ履歴は消去します。この表示操作はCSVの値や別のブラウザタブには影響しません。HIDの再接続またはreset counterの変化時には、接続時の表示基準へ戻ります。

表示は外部CDNを使わず、HTTP/SSEとも `127.0.0.1` のみに制限しています。遅いブラウザのためにHID受信やCSV記録が停止しないよう、表示用キューは固定長です。

## CSVリプレイ

イヤホンなしでも保存済みデータで同じ画面を確認できます。リプレイではHIDAPIをimportしないため、Python標準ライブラリだけで動作します。

```powershell
python .\imu_live.py --replay .\imu_samples_20260714T043003_272Z.csv `
  --replay-speed 1 --no-record
```

繰り返す場合は `--replay-loop`、ブラウザを自動で開かない場合は `--no-browser` を付けます。1回の再生終了後も画面は残るため、終了は `Ctrl-c` です。自動テストなどで直ちに終了する場合だけ `--exit-after-replay` を付けます。

## 実機で確認できたデータ

WF-1000XM6のBluetooth Classic HID serviceは、Usage Page `0x20` / Usage `0xE1`、識別文字列 `#AndroidHeadTracker#1.0` を公開しています。入力レポートはID 1の14 bytesです。

| フィールド | HID Usage | 実機結果 |
| --- | --- | --- |
| 姿勢rotation vector | `0x0544` | 約25 Hzで取得可能 |
| 角速度 | `0x0545` | フィールドはあるが実測では全パケットがゼロ |
| reset counter | `0x0546` | 取得可能 |
| 線形加速度 | `0x0452`〜`0x0455` | descriptorに存在しない |

15秒間・362パケットの実測では、姿勢は変化しましたが角速度6 bytesはすべてゼロでした。したがって角速度は静止値ではなく「利用不可」と判定します。生の線形加速度はBluetoothプロファイルに公開されていないため、取得経路を変更しても得られません。姿勢だけから並進加速度を一意に復元することもできません。

これは[AOSP Head Tracker HID protocol](https://source.android.com/docs/core/interaction/sensors/head-tracker-hid-protocol)のorientation中心の構成と整合します。

## HIDの初期化

Python実装は、VID/PIDだけを信頼せず、次を確認してからFeature Reportを書き込みます。

1. top-level usageが `0x20:0xE1`
2. Sensor Descriptionが `#AndroidHeadTracker#` で始まる
3. live report descriptorに必要なusageが存在する
4. 既存Feature Reportの未知ビットを保持する
5. All Events・Full Power・最速対応intervalを書き込み、read-backで検証する

XM6の実descriptorではFeature Reportの先頭が `01 03` になります。Windowsでは標準Microsoft HIDドライバーがHID collectionを公開している必要があります。このOSドライバー依存はHIDAPIでも除去できませんが、機種専用EXEへの実行時依存はなくなっています。

自動修復やドライバー再バインドは移植性と安全性を下げるため、通常起動では行いません。HIDが見つからない場合は、まずイヤホンの再接続・再ペアリングと、デバイスマネージャー上の「Bluetooth HID デバイス」を確認してください。アプリはHIDが現れるまで自動再探索し、接続後も3秒間入力が止まればHIDを開き直します。

## 主なコマンド

記録せずに表示だけ行う:

```powershell
.\start-live.ps1 --no-record
```

ポートを変更する:

```powershell
.\start-live.ps1 --http-port 9000
```

10秒で終了する:

```powershell
.\start-live.ps1 --seconds 10
```

通常はUTC時刻を含む `imu_samples_YYYYMMDDTHHMMSS_mmmZ.csv` を新規作成します。既存ファイルは上書きしません。

`capture_imu.py` は旧UDP JSON v2を読む互換用として残していますが、新しい直接HID起動では使用しません。`vendor/sony-head-tracker/` も実測仕様とライセンスの監査資料として残しており、起動スクリプトからEXEを実行することはありません。

## テスト

```powershell
python -m unittest discover -s tests -v
```

テストには実機descriptorのSHA-256、rawパケットのgolden値、非byte境界のfeature field、`01 03`のFeature Report、fake HID transport、CSV、SSE、HTTPセキュリティ、再生変換が含まれます。
