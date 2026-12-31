# ブラウザ用リモートデスクトップ

Windows 11 / 10 と Linux Mint の PC の画面を、Chrome や iPad / iPhone の Safari から見て操作できるリモートデスクトップです。
PC 側で Python のサーバーを動かし、ほかの端末ではブラウザで URL を開くだけで使えます。アプリのインストールは要りません。

## できること

- 画面の表示と、マウス・キーボード・タッチでの操作
- 複数モニターの切り替え（「すべて」でまとめて表示もできる）
- Chrome の「またぐ」モード：手元のマウスで複数のモニターを行き来できる
- PC の音声をブラウザで再生
- 画質（低〜最高）とフレームレート（15 / 30 / 60fps）の切り替え
- 映像は H.264 で送るので、動画やスクロールでも通信量が少ない（GPU の圧縮機能があれば GPU、なければ CPU。H.264 を再生できないブラウザには、変わった部分だけを JPEG で送る）
- Windows では、画面を GPU（Desktop Duplication）で撮影し、使えないときは自動で CPU に切り替わる
- 日本語入力（iPad / iPhone のキーボードで変換した文字をそのまま送れる）
- iPad 向けの操作：ピンチで拡大、2 本指スクロール、長押しで右クリック、余白なしの「いっぱい」表示
- よく使う操作のメニュー：Alt+F4、Win+Tab、スクリーンショット、タスクマネージャー、Esc など
- 4 桁の PIN によるロック（任意）
- Tailscale の証明書を使った https 接続（Chrome で Esc や Ctrl+W なども PC に送れる）
- ブラウザからのサーバーの再起動・終了

## 必要なもの

- 操作される側の PC：Windows 10 / 11、または Linux Mint（X11 のセッション）
- Python 3.10 以上（Windows では Microsoft Store の「Python install manager」で入れるのが簡単です。Linux Mint には最初から入っています）
- 操作する側：Chrome、Edge、iPad / iPhone の Safari など
- 外から使う場合：[Tailscale](https://tailscale.com/)（PC と操作する端末の両方に入れる）

## 対応している環境と制限

**操作される側（サーバー）**

- Windows 10 / 11 と、Linux Mint（X11）に対応しています。Windows から Mint、Mint から Windows のどちらの向きでも操作できます。

| 機能 | Windows 10 / 11 | Linux Mint |
| --- | --- | --- |
| 画面の撮影 | GPU（だめなら CPU） | CPU |
| H.264 の圧縮 | GPU（NVIDIA / Intel / AMD）または CPU | NVIDIA の GPU または CPU |
| PC の音声 | ○ | ○（PipeWire / PulseAudio） |
| Wayland のセッション | － | ×（ログイン画面で、Wayland と書かれていないほうを選ぶ） |

**操作する側（ブラウザ）**

最近のブラウザなら、Windows、Mac、Android、iPad、iPhone、Chromebook のどれからでも使えます。ただし、ブラウザによって使えない機能があります。

| 機能 | Chrome / Edge（パソコン） | Safari / Firefox（パソコン） | iPad / iPhone / Android |
| --- | --- | --- | --- |
| 画面の表示・操作・音声 | ○ | ○ | ○ |
| 「またぐ」モード（マウスの固定） | ○ | ○ | ×（マウス操作向けの機能） |
| 全画面で Esc や Ctrl+W なども PC に送る | ○（https の URL のみ） | × | × |
| ピンチで拡大・2 本指スクロール | － | － | ○ |
| H.264 での再生（軽い） | ○ | ○（Safari 16.4 以降 / Firefox 130 以降） | ○（iOS 16.4 以降） |

- 音は、どのブラウザでも 🔊 ボタンを一度押してからでないと鳴りません。
- H.264 を再生できないブラウザでは、自動で JPEG に切り替わります（動作は少し重くなります）。
- H.264 の再生（WebCodecs）は、ブラウザの決まりで https の安全な接続のページでしか使えません。`http://192.168.x.x` などで開くと JPEG になります。https の URL（Tailscale）で開くか、操作する側のブラウザの設定で、Windows PC のアドレスを安全扱いにしてください。
  - 下の例の `<PCのIP>` は、サーバーを起動したときに黒い画面に表示される URL（`http://<PCのIP>:8765/?token=…`）の IP アドレスに置き換えてください（例：`192.168.1.10`）。ポート番号を変えている場合は `8765` も置き換えます。
  - Firefox：`about:config` を開き、`dom.securecontext.allowlist`（なければ「文字列」で新しく作る）に `<PCのIP>` を入れる。ポート番号は付けない。複数あるときはカンマ区切り。入れたあと Firefox を再起動する
  - Chrome / Edge：`chrome://flags/#unsafely-treat-insecure-origin-as-secure` を「Enabled」にし、入力欄に `http://<PCのIP>:8765,ws://<PCのIP>:8765` を入れて、「Relaunch」で再起動する
  - 設定が効いたかは、そのページで F12 → コンソールに `isSecureContext` と入れて `true` になるかで確かめられます
- 数年以上前のブラウザや、テレビ・ゲーム機・電子書籍リーダーなどの簡易的なブラウザでは、うまく動かないことがあります。

**つなぎ方**

- 同じ Wi-Fi / LAN の中なら、ブラウザだけで使えます。
- 外から使うときは、操作する端末にも Tailscale が必要です。会社や学校の PC など、Tailscale を入れられない端末からは、家の中でしか使えません。

## インストールと起動

### Windows

1. このリポジトリをダウンロードして、好きなフォルダに置きます。
2. `start.bat` をダブルクリックします。必要なライブラリが自動で入り、サーバーが起動します。
3. 黒い画面に表示された URL を、操作する端末のブラウザで開きます。

```
http://192.168.x.x:8765/?token=xxxxxxxx
```

- 最初の起動で `token.txt` が作られ、次からは同じトークン（同じ URL）が使われます。`token.txt` を消すと、次の起動で新しいトークンになります。
- 初回はファイアウォールの確認が出ます。「プライベート ネットワーク」だけを許可してください。
- 管理者権限のアプリ（タスクマネージャーなど）も操作したい場合は、`start.bat` を右クリックして「管理者として実行」で起動します。

### Linux Mint

1. 必要な部品を入れます（最初の 1 回だけ。もう入っていれば何も起きません）。

   ```bash
   sudo apt install python3-venv pulseaudio-utils
   ```

2. このリポジトリのフォルダで端末を開き、起動します。ライブラリは、フォルダの中の `.venv` に自動で入ります。

   ```bash
   bash start.sh
   ```

3. 表示された URL を、操作する端末のブラウザで開きます。

- ファイアウォール（ufw）をオンにしている場合は、使う範囲だけを許可してください（例：`sudo ufw allow from 192.168.0.0/16 to any port 8765 proto tcp`）。
- ログイン時に自動で起動するには `bash start.sh --autostart-on`、やめるには `bash start.sh --autostart-off` を実行します。
- https（Tailscale）を使う場合は、証明書を取得できるように、一度だけ `sudo tailscale set --operator=$USER` を実行します。
- ⌨ からの文字入力は、PC 側の日本語入力をオフにした状態で使ってください（オンだと、英字が変換の対象になります）。
- ログイン画面は、まだサーバーが動いていないため操作できません。

### PIN を設定する（任意）

`set_pin.bat`（Linux Mint では `bash start.sh --set-pin`）を実行して数字 4 桁を入力し、サーバーを起動し直します。ページを開くたびに PIN を聞かれるようになります。5 回続けて間違えると、その端末からは 5 分間入力できなくなります。PIN をやめるときは `pin.txt` を消して起動し直します。

### ログイン時に自動で起動する（Windows、管理者として）

管理者のターミナル（PowerShell）で、`$dir` を `start.bat` のあるフォルダに書き換えてから実行します。

```powershell
$dir = "C:\path\to\remote-desktop"; $a = New-ScheduledTaskAction -Execute "$dir\start.bat" -WorkingDirectory $dir; $t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; $p = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest; $s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero); Register-ScheduledTask -TaskName "RemoteDesktop" -Action $a -Trigger $t -Principal $p -Settings $s
```

やめるときは `Unregister-ScheduledTask -TaskName "RemoteDesktop" -Confirm:$false` を実行します。

## 外から使う（Tailscale）

ルーターのポート開放はせず、必ず Tailscale などの VPN を通して使ってください。

1. PC と操作する端末の両方に Tailscale を入れ、同じアカウントでログインします。
2. PC の管理者のターミナルで、Tailscale からの接続だけを許可します。

   ```powershell
   New-NetFirewallRule -DisplayName "RemoteDesktop (Tailscale)" -Direction Inbound -Protocol TCP -LocalPort 8765 -RemoteAddress 100.64.0.0/10 -Action Allow
   New-NetFirewallRule -DisplayName "RemoteDesktop https (Tailscale)" -Direction Inbound -Protocol TCP -LocalPort 8443 -RemoteAddress 100.64.0.0/10 -Action Allow
   ```

3. 操作する端末の Tailscale をオンにして、`http://100.x.x.x:8765/?token=…`（PC の Tailscale の IP アドレス）を開きます。

### https で使う（Chrome で Esc などを PC に送る）

Chrome の全画面＋キーボード固定（Esc や Ctrl+W なども PC に送れる機能）は、https のページでしか使えません。

1. Tailscale の管理画面の DNS ページで、「MagicDNS」と「HTTPS Certificates」をオンにします。
2. PC の Tailscale を読み込み直します（管理者のターミナルで `tailscale down` → `tailscale up`）。
3. サーバーを起動すると、自動で証明書が取得され、`https://PC名.xxxx.ts.net:8443/?token=…` の URL が表示されます。

証明書は半日ごとに自動で更新されます。なお、この仕組みでは PC 名と tailnet 名が公開の証明書記録（Certificate Transparency）に載ります。

## iPad などを 2 画面目（拡張ディスプレイ）として使う

このアプリは、PC にすでにあるモニターを映す仕組みです。モニターが 1 台しかない PC で、iPad などを 2 画面目として使いたい場合は、先に PC 側のモニターを増やしておく必要があります。

このアプリだけでは、仮想ディスプレイ（実物のないモニター）を作れません。Windows でモニターを増やすには、ディスプレイドライバーという特別な部品が必要で、Windows にはドライバーなしで仮想モニターを作る機能がないためです。自分でドライバーを作ることもできますが、Microsoft の署名が必要になるので現実的ではありません。

モニターを増やすには、次のどちらかを使ってください。

- **[Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver)（ソフト）**：無料・オープンソースの仮想ディスプレイドライバーです。解像度を iPad の画面に合わせられるので、余白が出ません。

  ```powershell
  winget install --id=VirtualDrivers.Virtual-Display-Driver -e
  ```

  インストール後、付属の設定アプリ（Virtual Driver Control）で台数や解像度を変えられます。設定アプリは管理者権限で動くので、その画面が前面にある間は、このアプリからは操作できません。設定が終わったら閉じてください。

- **HDMI ダミープラグ（ハードウェア）**：空いている HDMI 端子に挿すだけで、Windows からは本物のモニターに見えます。ソフトを入れる必要はありません。ただし、選べる解像度はプラグに書き込まれたものだけです。iPad の比率（4:3 に近い）の解像度がないと、上下か左右に余白が出ます。

モニターを増やしたら、iPad 側のモニター選択メニューで、増えたモニターを選ぶだけで使えます。モニターの構成の変化は自動で読み込まれるので、サーバーの再起動は要りません。

### サブディスプレイモード

ノート PC や iPad を、Windows の隣に置くサブディスプレイとして使うためのモードです。「⋯」メニューの「サブディスプレイモード」で切り替えます。

- PC のカーソルを画面に描くので、Windows 側のマウスで仮想ディスプレイに入ると、その端末の画面にカーソルが映る
- その端末のマウス・キーボード・タッチからは操作しない（うっかり触ってもカーソルが飛ばない）
- ツールバーを隠す（画面をタップ／クリックすると 5 秒だけ出る）
- 画面が消えないようにする（https の URL で開いたときのみ。http の場合は端末の自動ロックをオフにしてください）
- 端末ごとに覚えるので、次に開いたときもサブディスプレイモードのまま

Windows の「設定 → システム → ディスプレイ」で、仮想ディスプレイを実際に端末を置く側（左右）に並べておくと、マウスが自然に行き来できます。

## 使い方

画面の右下にツールバーがあります（▾ で隠せます）。

| ボタン | 内容 |
| --- | --- |
| モニター選択 | 映すモニター（モニターが 2 台以上のとき） |
| 画質 / fps | 低画質〜最高画質、15〜60fps |
| 🔇 / 🔊 | PC の音を流す |
| あ/A | PC 側の日本語入力の切り替え |
| またぐ | Chrome のマウスで複数モニターを行き来する（Esc または Esc 長押しで解除） |
| ⌨ | 文字入力（iPad / iPhone のキーボードを出す） |
| 右 | 次のタップを右クリックにする |
| いっぱい | 余白なしで画面いっぱいに表示 |
| ⛶ | 全画面 |
| ⋯ | そのほかの操作（スクリーンショット、Alt+F4、Win+Tab、再読み込み、再起動など） |

iPad / iPhone の操作：

- タップ：左クリック
- 長押し：右クリック
- なぞる：ドラッグ
- 2 本指で上下：スクロール
- 2 本指でつまむ / 広げる：拡大・縮小

## 設定（環境変数）

Windows では `start.bat` の `python server.py` の行の前に `set 名前=値`、Linux Mint では `start.sh` の「設定」の欄に `export 名前=値` を書くと変えられます。

| 名前 | 既定 | 内容 |
| --- | --- | --- |
| `RD_PORT` | 8765 | http のポート |
| `RD_HTTPS_PORT` | 8443 | https のポート |
| `RD_TOKEN` | （token.txt） | 接続用トークンを固定する |
| `RD_MONITOR` | 1 | 最初に映すモニター（0 = すべて） |
| `RD_FPS` | 30 | 最初のフレームレート（1〜60） |
| `RD_CAPTURE` | （GPU） | `mss` にすると、いつも CPU で撮影する |
| `RD_H264` | （自動） | H.264 の圧縮方式を指定する（例：`libx264`、`h264_qsv`）。カンマ区切りで順番も指定できる |

映像の方式（H.264 / JPEG）は、「⋯」メニューの「映像の方式」で端末ごとに切り替えられます。H.264 には PyAV（`pip install av`）が必要で、`start.bat` / `start.sh` が自動で入れます。入れられなかったときは JPEG だけになります。

## セキュリティについて

このプログラムは、URL を知っている人に PC を丸ごと操作させる道具です。次の点を必ず守ってください。

- ルーターのポート開放で、インターネットに直接公開しない。外から使うときは Tailscale などの VPN を通す。
- `token.txt`、`pin.txt`、`cert.pem`、`key.pem` は人に渡さない。Git にも入れない（`.gitignore` で除外済み）。
- URL（トークン入り）をスクリーンショットなどで人に見せない。見られたかもしれないときは `token.txt` を消して起動し直す。
- 管理者として起動すると、管理者権限のアプリも操作できるようになる。そのぶん、トークンが漏れたときの影響も大きくなる。
- Tailscale のアカウントには二段階認証を設定する。

Windows のロック画面と UAC の確認画面は、Windows の仕組み上、撮影も操作もできません。

## 困ったとき

- **映像が出ない・固まる**：黒い画面のメッセージを確認してください。「ロック画面や UAC の確認画面」と出ていれば、PC 側で解除すると戻ります。GPU での撮影に問題があるときは `RD_CAPTURE=mss` を試してください。
- **外から開けない**：操作する端末の Tailscale がオンか確認してください。
- **https の URL が出ない**：Tailscale の管理画面で MagicDNS と HTTPS Certificates がオンか確認し、`tailscale down` → `tailscale up` を実行してください。
- **重い・遅れる**：「⋯」メニューの「統計を表示」で、どこに時間がかかっているかを確認できます。映像の方式が H.264 になっているか確認し、画質やフレームレートを下げてください。`tailscale status` で `relay` と出ている端末は、中継サーバー経由のため遅くなりやすいです。

## ライセンス

[MIT License](LICENSE)

使っている主なライブラリ（各自のライセンスに従います）：
aiohttp（Apache-2.0）、mss（MIT）、Pillow（MIT-CMU）、pynput（LGPL-3.0）、numpy（BSD-3-Clause）、PyAudioWPatch（MIT）、dxcam（MIT）、PyAV（BSD-3-Clause。同梱の FFmpeg / x264 は LGPL / GPL）
