# GamepadUDP-PiReceiver

M5CoreS3 Sender の UDP v3 を Raspberry Pi 5 で受信し、ゲームパッドの状態をブラウザに表示します。既存の Mega 向け UART32 を生成し、普段の起動ではメモリへ模擬送信します。

## rc5 通信処理のワークスペース統合版

Linux、Python 3.11以上。レビュー済みrc5の通信処理とテストを反映しました。配布ZIPは別に固定されています。実機確認には承認済みの固定成果物を用い、ここでの編集やビルドで差し替えないでください。練習・大会で動作を切り替えません。運転許可や非常停止を扱いません。

## 既定の表示・開発用起動

    python3 -B -m gamepad_receiver

MemorySinkのみ。既定は127.0.0.1のUDP 5000、送信元は同一ホストの5001、ACK無効。監視は http://127.0.0.1:8080/ 。停止はSIGTERMまたはCtrl+C。画面、stdin、SSH、Wi-Fiがなくても動作する。ブラウザを閉じても停止しない。

設定形式は全モード共通のTOML。--config 省略で上記の既定値。config.example.toml は文書用アドレス、config.usb.example.toml は書式参照用。config.loopback.toml は従来表示試験用でACK有効。疑似端末では設定を省略するか、ループバック設定のコピーで ack=false を指定する。旧 --real-uart は拒否する。設定ファイルだけで実ポートを開かない。

## 設定と承認

config.local.toml は現地管理のファイルです。自動読込はありません。ACK有効の設定は実USB用の起動条件を満たしません。中立通信の確認には config.usb.example.toml を基に、非公開の別設定で ack=false と確認済みの対象機器を指定します。現地設定や機器IDはコミットしません。

- 設定したby-idがttyACMとcdc_acmを指すこと、open前後のデバイス番号とinodeを検査します。指定先が意図したMegaか、正しいファームかは保証しません。誤ったCDC ACM機器でも開ける可能性があり、open後の検査ではresetを防げません。
- 一般ユーザーのfuserは全利用者の占有を見通せない場合があります。確認からopenまでの競合と既存のopenは、排他設定だけでは排除できません。監督による対象と専有の確認が必要です。

Mega Bの書き込みと中立通信は別々の明示承認が必要です。以下はオプションの説明です。現地試験時は手順票に従い、独立した起動から5秒の上限、終了猶予1秒、現地停止担当を確保します。HTTPは補助記録のみです。

## 受信専用検証の範囲

物理USBは別承認後のみ。対応する受信専用機器とポート専有を確認し、機構・動力・外部電源を物理的に切り離し、非常停止を維持する。USBを開くだけでリセットされ得る。config.usb.example.toml のコピーに検証したCDC ACMのby-id、有線インターフェース、送信元と宛先を指定し、ack=false とする。pySerial 3.5とfuserが必要。指定した有線設定に加え次の3オプションを全て要求する。

    python3 -B -m gamepad_receiver --config /path/to/private.toml --real-usb --ready-protocol arduino-v1 --verify-neutral

このモードでは受信先の準備と中立を確認すると自動送信を開始する。運転許可の機能は持たない。停止まで毎回XInputの厳密な中立を要求し、ボタン、軸の微小変位、トリガー、USER有効を検出すればその入力を送らず停止し、停止理由を標準エラーと監視画面に残す。終了時の自動集計や件数・総時間による打切りはない。受信先が通知以外のログや集計を返すと停止する。正常停止はSIGTERMまたはCtrl+C。

## 無端末のArduinoReady試験

pySerial 3.5を使用。模擬先が os.openpty() で専用の master, slave を作成し、subprocess.Popen の pass_fds=(slave,) で子に継承する。Nは継承したslaveの番号（3以上）。子の起動を確認してからmasterで通知し、出力を観測する。既存の端末を流用しない。

    python3 -B -m gamepad_receiver --arduino-pty-fd N --verify-neutral

疑似端末だけで従来の操作値転送を調べる場合は --verify-neutral を省略する。

stdinを閉じて起動する模擬先を含む実行例は tests/test_arduino.py に収録。

    PYTHONPATH=.:tests python3 -B -m unittest test_arduino.ArduinoTests.test_no_stdin_http_lifecycle

1. 同一接続で ASCII の `ArduinoReady 1\r\n` を1回だけ待つ。末尾は実バイト0D 0A。通知は受信処理の準備を示す。本人性、フレーム受理、運転許可を証明しない。通知待ち10秒、通知後の中立待ち10秒は終了期限。時間経過で送信しない。余分なデータや再通知でも停止する。
2. 通知の完全一致まではUDPソケットを作らない。通知後に新規bindし、完了時点以前の入力と時刻不明の入力を拒否する。bind競合、初回を含むカーネルの受信欠落や送信元の欠落カウンター非ゼロでも停止する。Linuxの受信時刻と同じ実時間で境界を比較し、経過時間は単調時計CLOCK_BOOTTIMEに換算。送信元・時刻・連番・復号・32 ms未満の滞留を確認。キューの空きは不要。
3. 新着の有効中立を最初に送る。ボタン0、軸128、トリガー0、USER無効。XInputでは丸め前の軸も0を要求する。操作値転送の模擬モードに限り中立まで待機し、開始後のSTARTとBACKを通常のボタンとして転送する。旧 --bench-pty-fd はrc2専用の独立した模擬試験。
4. 最新の未送信入力だけを使い、目標は8 ms。完了から次の期限を計算し追い付きを行わない。最後の有効な操縦入力から100 ms以上で停止。statusでは延長しない。送信間隔監視100 msも維持。切断、部分write、例外、終了要求で追送しない。
5. 異常時は開いたUDPとシリアルを閉じ、停止時のスナップショットだけをHTTPで保持。SIGTERMでプロセスを終了（異常終了コード1）。正常停止は0。自動再接続なし。再開には新しいセッションで通知、新規bindと新着中立が再度必要。

## /state.json

既存キーは維持。以下は追加項目と関連項目の抜粋。

```json
{"communication":{"state":"準備待ち","reason":"新着中立待ち"},"uart":{"tx_enabled":false,"ok":0,"skip":0}}
```

|state|reason の例|
|---|---|
|準備待ち|通知待ち、新着中立待ち|
|通信中|全長write成功|
|送信停止|input expired、終了要求、表示専用、その他の停止理由|

ArduinoReady経路の network.udp_bound はポートの使用状態。receiver は neutral_only、kernel_drop と観測済みの ready_ns、bound_ns、first_rx_ns（単調時計、ns）を示す。通信中は最初の全長write成功後。運転許可や受信側の受理を示さない。LIVEやcontrols_validだけで送信可能とは判定しない。pi_writesはPi側の全長write、mega_acceptedは不明。停止後の表示は最終値。旧rc2試験経路では従来のuart・recoveryを使う。UI描画は変更していない。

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
2. UDP WAIT や SRC が増えるときは、送信元と受信先、ポート、インターフェースを確認します。サンプルのアドレスは文書用です。
3. `IN` が増え、`DEC` が増えない場合は、`REJ`、パッド種別、接続と endpoint を確認します。HID は M5 の PS4 仮定プロファイルです。
4. 起動時に `Address already in use` と表示されたら、同じ受信機が別ターミナルで起動中か確認します。既存サービスの停止は担当者に確認してください。UART 送信エラーでは端末の TX カウンタを控えて担当者に知らせます。実 UART の接続と通電は担当者の承認を待ちます。

## 回帰試験

    python3 -B -m unittest discover -s tests -v
    PYTHONPATH=. python3 -B tests/benchmark.py --seconds 30
    PYTHONPATH=.:tests python3 -B tests/browser/check.py --output /path/to/new-directory

既存C++照合にはg++と tests/support.py のハッシュに一致する外部ZIP 2件が必要。展開先直下に別途用意し、不足時のスキップは合格に含めない。ブラウザ試験にはChromiumとwebsocketsが必要。

外部ZIPの識別情報は [参照ソース](docs/REFERENCES.md) を参照してください。現地の作業ツリーに外部ZIPを追加せず、同じソースとテストの作業コピーで照合することもできます。
