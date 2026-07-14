# Linuxでの利用

## 前提

- Python 3.10以上
- BlueZでWF-1000XM6が接続済み
- カーネルの`hidraw`サポート

Debian/Ubuntuでは、Bluetooth hidraw対応のPythonモジュールをビルドするため、次のパッケージが必要です。

```bash
sudo apt install python3-venv build-essential python3-dev libudev-dev pkg-config
```

セットアップと起動はリポジトリのルートで実行します。

```bash
bash scripts/linux/setup.sh
bash scripts/linux/live.sh
```

ブラウザが自動で開かない環境では`--no-browser`を付け、別途
<http://127.0.0.1:8876/>を開きます。

## デバイスが見つからない場合

まずLinuxからSonyのHIDが列挙されているか確認します。

```bash
grep -H . /sys/class/hidraw/hidraw*/device/uevent 2>/dev/null
```

`054C`（Sony）と`0F86`（WF-1000XM6）が見えるのに一般ユーザーで開けない場合は、udevルールをインストールします。

```bash
sudo bash scripts/linux/install-udev-rules.sh
```

ルールは対象VID/PIDのhidrawだけに`uaccess`タグを設定します。`0666`にはしません。インストール後はイヤホンを切断・再接続してから、sudoを付けずにアプリを起動してください。

WF-1000XM6がHID Serviceを公開しているのにSonyのhidrawが生成されない場合、BlueZのuserspace HIDを有効にします。

```ini
# /etc/bluetooth/input.conf
[General]
UserspaceHID=true
```

設定後に`sudo systemctl restart bluetooth`を実行します。再起動直後はアダプターがまだNotReadyの場合があるため、`bluetoothctl show`の`Powered: yes`を確認してから接続してください。必要なら`bluetoothctl power on`を実行します。

Ubuntu 22.04のBlueZ 5.64では、Feature Report自体は適用されても成功通知がLinux UHIDへ返らず、hidapiに`EIO`が返る既知の挙動があります。本アプリは直後のFeature Report read-backが要求値と完全一致した場合だけ処理を継続します。システム側で恒久修正する場合はBlueZ 5.74以降が必要ですが、アプリの通常利用には更新不要です。

デバイス自体が表示されない場合は、Bluetooth設定で再接続または再ペアリングし、`bluetoothctl info`で接続状態を確認します。WSLでは、Windows所有のBluetooth HIDは通常見えません。その場合はWindowsのPowerShellから`start-live.ps1`を使います。

## ヘッドレス運用

```bash
bash scripts/linux/start-tmux.sh
tmux attach -t wf1000xm6-live
```

CSVは既定で`data/captures/`へ保存されます。保存先を変える場合は`--output /path/to/file.csv`を指定します。

通常のLinuxランチャーは、Bluetooth切断後に音声だけが戻ってHIDノードが戻らない状態を監視し、自動的に接続を作り直します。無効化する場合は`IMU_SKIP_BLUETOOTH_WATCHDOG=1`を指定します。同じワークスペースからの多重起動はロックファイルで拒否します。

再接続は最短1秒から最長15秒の指数バックオフです。最初の有効サンプルを受信すると待ち時間をリセットします。画面の「プロセスを終了」、`Ctrl-c`、SIGTERMはいずれも正常終了として扱い、CSVを同期してHIDと監視プロセスを閉じます。

状態をまとめて確認するには次を実行します。

```bash
bash scripts/linux/diagnose.sh
```
