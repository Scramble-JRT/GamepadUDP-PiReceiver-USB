# GamepadUDP-PiReceiver-USB

M5CoreS3 Sender の UDP v3 を Raspberry Pi 5 で受信し、ゲームパッドの状態をブラウザに表示します。既存の Mega 向け UART32 を生成し、普段の起動ではメモリへ模擬送信します。

## USBデバッグ候補の注意点（実機未確認）

VS Code の「PiReceiver（USB候補）」でターミナルを開いた場合、以下の cd は不要です。従来のReceiverと同じポートで並行起動しないでください。実機デバッグは監督が担当します。

- レビュー配布時の送信実装を維持しています。対象確認と排他は未解決です。USB機器の指定は uart_device だけです。別の機器台帳や自動探索はありません。uart_transport は通信方式の選択です。
- 設定したby-idがttyACMとcdc_acmを指すこと、open前後のデバイス番号とinodeを検査します。指定先が意図したMegaか、正しいファームかは保証しません。誤ったCDC ACM機器でも開ける可能性があり、open後の検査ではresetを防げません。
- 一般ユーザーのfuserは全利用者の占有を見通せない場合があります。確認からopenまでの競合と既存のopenは、排他設定だけでは排除できません。監督による対象と専有の確認が必要です。
- Pi側の全長書込み成功はArduino受理の証明になりません。片方向のため受理はUNKNOWNです。実ポート、実受理、切断復帰、動力運転は未検証です。
- 参照ZIPを含めていません。末尾の全試験には参照資料が別途必要です。認証情報、現場設定、過去ログも同梱しません。

## ケーブルをつながずに試す

Pi 上の VS Code ターミナルから起動します。

```sh
cd /srv/GamepadUDP-PiReceiver-USB
python3 -m gamepad_receiver --config config.loopback.toml
```

Pi の GNOME でブラウザを開き、`http://127.0.0.1:8080/` を表示します。手元の PC から見るときは、PC のターミナルで SSH ポート転送を開き、同じ URL を表示します。 `PI_SSH_HOST` は普段 VS Code で使う SSH 接続先です。

```sh
ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 PI_SSH_HOST
```

UDP が来るまでは画面が `UDP WAIT` になります。入力を見たい場合は、Pi の別ターミナルから合成データを送ります。この例はローカル模擬専用です。

```sh
cd /srv/GamepadUDP-PiReceiver-USB
PYTHONPATH=.:tests python3 - <<'PY'
import socket
import time
from support import packet, xinput

with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
    sender.bind(("127.0.0.1", 5001))
    for seq in range(150):
        raw = xinput(high=0x10, axes=(-8000, 0, 0, 0))
        sender.sendto(packet(seq=seq, reports=seq, raw=raw), ("127.0.0.1", 5000))
        time.sleep(0.04)
PY
```

Pi で停止するときは、受信機を起動したターミナルで **Ctrl+C**。ブラウザだけ閉じても Pi 側は動き続けます。SSH ポート転送は、そのコマンドを起動した手元のターミナルで **Ctrl+C**。同梱の [デスクトップ起動ファイル](GamepadUDP-PiReceiver.desktop) は模擬起動用のテンプレートです。使用する場合は `Path` をクローン先の絶対パスに変更してください。

## 画面の見方

| 表示 | 確認すること |
|---|---|
| LAN / UDP | `LAN DOWN` は有線リンクなし。 `UDP WAIT` は受信待ち、`UDP TIMEOUT` は受信が途切れた状態 |
| PAD | `OFF` はパッド未接続。 `WAIT INPUT` はデコードできる新しい入力待ち。 `HID STALE` は HID 入力の期限切れ。 `LAST` は以前のデコード結果を保持した状態。操作の有効性は UART の `controls` 欄で確認 |
| BUTTONS / RAW | `ON` / `OFF` と数値は有効な値。 `—` は値を使えない状態。RAW は最後に受理したバイト列と経過時間 |
| NETWORK | `Bind` は Pi の受信先、`Expected peer` は Sender の期待アドレス。 `SRC` は送信元違い、`BAD` は書式不正、`REJ` はデコードまたは endpoint 不一致。 `RX` は受理数、`IN` は input、`DEC` は成功したデコード数 |
| USER | `VALID`、`STALE`、`WAIT` で判定。USER の有効性はパッドの接続と独立 |
| UART | `SIMULATION` はメモリへの送信。 `UART TX ACTIVE` と TX カウンタは Pi 側の送信状態。Mega の受信は現地の測定とログで確認 |
| Recovery | `DRAINING` はキュー排出中、`WAIT INPUT` は新しい有効な入力待ち。UART の `UART gaps ≥ 100 ms` と理由欄で通信異常を確認できます |
| MONITOR OFFLINE | ブラウザへの状態更新が停止。ターミナルと SSH ポート転送を確認 |

## 有線で受信できないとき

1. `LAN DOWN` なら Pi と Sender の有線接続、ケーブル、リンクランプを確認します。
2. `UDP WAIT` または `SRC` が増えるときは、`NETWORK` と Sender の設定を確認します。Pi の受信先 IP・ポートと、Sender の送信元 IP・ポートを現地の割り当てと照合します。練習 LAN の設定は、下の「開発候補の送信先選択」に従って用意し、`--config config.local.toml` を指定します。
3. `IN` が増え、`DEC` が増えない場合は、`REJ`、パッド種別、接続と endpoint を確認します。HID は M5 の PS4 仮定プロファイルです。
4. 起動時に `Address already in use` と表示されたら、同じ受信機が別ターミナルで起動中か確認します。既存サービスの停止は担当者に確認してください。UART 送信エラーでは端末の TX カウンタを控えて担当者に知らせます。実 UART の接続と通電は担当者の承認を待ちます。

## 開発と引き継ぎ

```sh
python3 -m unittest discover -s tests -v
PYTHONPATH=. python3 tests/benchmark.py --seconds 30
```

C++ 互換試験には、権利者から入手した M5 Receiver と Cielo2026 の参照 ZIP をリポジトリのルートに配置してください。ファイル名と SHA-256 は [参照ソース](docs/REFERENCES.md) に記載しています。

Gate A P1 の模擬検証では、31件のテストが通過し、参照C++と1,248件のUARTフレームが一致しました。実UART、物理波形、Megaでの受信と機械の復帰動作は現地の検証対象です。

## 開発候補の送信先選択

標準UART32を1フレーム50バイト、250000 bps、8N1で片方向送信します。MemberKitの外枠は付けません。Pi Receiverだけがポートを開き、UIは既存の /state.json を読みます。両ポート同時送信、探索、自動切替、USB返信待ちはありません。

| 設定 | 送信先 | Arduino側 |
|---|---|---|
| uart_transport 省略または "gpio" | 従来の uart_device、既定 /dev/ttyAMA0 | CIELO_USB_INPUT 0 |
| uart_transport が "usb" | uart_device で指定した /dev/serial/by-id/usb-… の1台 | CIELO_USB_INPUT 1 |

GPIO のひな形は [config.example.toml](config.example.toml)、USB のひな形は [config.usb.example.toml](config.usb.example.toml) です。新規セットアップで `config.local.toml` がない場合に限り、選んだひな形をその名前でコピーします。既存の設定は上書きしません。USB のひな形は、[CoRE公式ガイド「練習で2台だけをつなぐ」](https://core.scramble-robot.org/core-robotkit-guide/network.html)の受信側設定に合わせています。直結時は Pi の有線インターフェースに `192.168.3.100/24` を設定し、送信側 M5 は `192.168.3.50/24`、送信相手は `192.168.3.100` にします。直結用の有線設定ではゲートウェイと DNS は不要です。サブネット等は OS 側の設定で、TOML を編集するだけでは Pi の IP は変わりません。共有 LAN では割り当てられたアドレスを使ってください。有線インターフェース名と承認済みの検証機の正確な by-id パスはローカル設定で指定します。`config.local.toml` は Git 管理外とし、実機の識別情報は公開しません。

USBはLinuxのttyACMとcdc_acmに限定し、番号指定や他方式は拒否します。開く前後にリンク先とデバイスを照合し、fuser、pySerial排他、TIOCEXCLを使用します。他ユーザーの既存openや自動openの排除は別途管理者が確認してください。

従来どおり --real-uart のない起動はメモリー送信だけです。実ポートには明示した有線設定ファイルと --real-uart の両方が必要です。実機は未検証です。別途判断があるまで実ポートを開かないでください。ポートを開くとMegaが再起動し、初期化中の入力が失われる可能性があります。

USBモードは REAL USB。uart.ok と uart.pi_writes はPiが全長を書き込んだ回数です。uart.mega_accepted は null、終了ログでは UNKNOWN です。UDPのstatus ACKはMegaの受理確認ではありません。保留バイト、部分書込み、EAGAIN、切断などでは送信失敗を報告し、出力キューの破棄を試み、ポートを閉じて終了します。終端の追送や自動再試行はありません。再起動時は新しい受信状態から始まります。すでに下流へ渡ったバイトの撤回や旧断片の消去は保証できません。

切り戻す際は起動中の候補を終了し、元の設定コピーで gpio と元のuart_deviceを使います。ArduinoのSerial1選択も確認してください。変更前のアプリ一式は原本に残しています。
