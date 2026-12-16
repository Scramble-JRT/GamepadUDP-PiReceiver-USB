# 参照ソースと出典

検証で使った ZIP は、作業責任者が配置した読み取り専用の入力。2026-11-22 JST に `sha256sum -- *.zip` を実行し、指示書の値と全件一致した。

| ファイル | SHA-256 |
|---|---|
| `01_M5CoreS3_Sender_UART32_20261114.zip` | `22b2a3bde405b0725d9390eac2aa4cd6c77d4a0a77447369cc6c09b8c4dac75f` |
| `02_M5CoreS3_Receiver_UART32_20261114.zip` | `04a2424cd2b73a236bfdd41b9576100bd3e1c760a0c9b4bd438ed7634893dfc7` |
| `03_ArduinoMega_Receiver_UART32_20261114.zip` | `1547805145b199fe83072539bc4350160c177888bc7ccf2ee20dc3b740547607` |
| `20261122.zip` | `4e62658c9c7147ef4fcfc85019ed481d62eb769243516b97332be3ba84c10c0f` |

- M5 Receiver の `GamepadPacket.h`、`ReceiverState.h`、`GamepadReport.h`、`UartForwarder.h`、`GamepadUartFrame.h`、`PeerAck.h`、`ReceiverScreen.h` とメインの `.ino` を互換仕様の根拠に使用。v3 のみを採用。HEX は C++ が受け入れる大文字と小文字の ASCII 数字を許容し、空白、接頭辞、エスケープ、奇数桁を拒否する。
- M5 Sender の `CoreS3_GamepadUDP.ino`、`GamepadTxPacket.h`、`PeerAck.h`、`receiver.py` で送信元 5001、宛先 5000、status 500ms、USER と ACK のワイヤ仕様を確認。
- Arduino サンプル、M5 Receiver、Cielo2026 の `GamepadUartFrame.h` は `cmp` で同一。Cielo2026 の `Cielo_2026_01.ino` と `controller_gamepad.ino` で `Serial1` を 250000 8N1 で初期化すること、UART watchdog と `RxController()` の復帰条件を確認。
- QUESTiX PR #271 の `refs/pull/271/head` と `refs/heads/feat/udp-joy-driver` は `git ls-remote` で共に `d8fa654cde2e4b11aee24d832e9f163fa743f3ed`。固定 SHA の `LICENSE`（MIT、Copyright 2026 Scramble）、`packet.py`、`report.py`、`link_state.py` と対応する試験を参照した。v3 の検証、ACK、軸丸めと互換ヘッダーの照合に使用。reports 進行の 100ms 猶予や有効化・停止処理は M5 と異なり、Pi では M5 の状態遷移を実装した。QUESTiX のコードのコピーは行っていない。 [PR #271](https://github.com/scramble-robot/questix/pull/271) · [固定コミット](https://github.com/scramble-robot/questix/commit/d8fa654cde2e4b11aee24d832e9f163fa743f3ed)

M5 ZIP の利用と今回の Python 移植版の公開は許可を確認済み。参照 ZIP に明示ライセンスの記載はない。ZIP と抽出ソースはアプリに同梱せず、テストは検証済み ZIP から原本ヘッダーを一時ディレクトリに抽出してコンパイルする。
