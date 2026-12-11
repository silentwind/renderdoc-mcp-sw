# RenderDoc MCP Server

RenderDoc UI拡張機能として動作するMCPサーバー。AIアシスタントがRenderDocのキャプチャデータにアクセスし、DirectX 11/12のグラフィックスデバッグを支援する。

## アーキテクチャ

```
Claude Code / AI Client (stdio)
        │
        ▼
MCP Server Process (Python + FastMCP 2.x / MCP spec 2025-11-25)
        │ File-based IPC (%TEMP%/renderdoc_mcp/)
        ▼
RenderDoc Process (Extension + File Polling)
```

RenderDoc内蔵のPython (3.6) にはsocketモジュールがないため、ファイルベースのIPCで通信を行う。
MCPサーバー側は通常のPython 3.10+で動作する。

## セットアップ

### 1. RenderDoc拡張機能のインストール

```bash
python scripts/install_extension.py
```

拡張機能は `%APPDATA%\qrenderdoc\extensions\renderdoc_mcp_bridge` にインストールされる。

### 2. RenderDocで拡張機能を有効化

1. RenderDocを起動
2. Tools > Manage Extensions
3. "RenderDoc MCP Bridge" を有効化

### 3. MCPサーバーの依存関係をインストール

```bash
uv sync
```

> グローバルに `renderdoc-mcp` コマンドを使いたい場合は `uv tool install .` でもよいが、
> このリポジトリの `.mcp.json` は `uv run --directory <このディレクトリ>` で起動するため必須ではない。

### 4. Claude Code への登録

このリポジトリには `.mcp.json` が含まれている。**このディレクトリで Claude Code を起動**すると
`renderdoc` サーバーが検出される。

初回のみ承認が必要（リポジトリ由来の設定を勝手に有効化しないための仕様）:

```bash
cd ~/renderdoc-mcp
claude
# 起動時のダイアログで renderdoc を承認 → /mcp で接続状態を確認
```

`⏸ Pending approval` のままの場合は未承認。`claude mcp list` で状態を確認できる。
`claude mcp reset-project-choices` で承認をやり直せる。

#### 他のプロジェクトからも使いたい場合（任意）

RenderDoc はプロジェクトをまたいで使うことが多いので、ユーザースコープに登録すると
どのディレクトリからでも利用できる:

```bash
claude mcp add --scope user renderdoc -- uv run --directory ~/renderdoc-mcp renderdoc-mcp
```

`~/.claude.json` に保存され、全プロジェクトで有効になる。

#### Claude Desktop

`claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "renderdoc": {
      "command": "uv",
      "args": ["run", "--directory", "~/renderdoc-mcp", "renderdoc-mcp"]
    }
  }
}
```

## 環境変数

| 変数 | 既定値 | 説明 |
|------|--------|------|
| `RENDERDOC_MCP_TIMEOUT` | `60` | RenderDoc拡張機能の応答を待つ秒数 |
| `RENDERDOC_MCP_HOST` / `RENDERDOC_MCP_PORT` | `127.0.0.1` / `19876` | 互換性のため残している未使用値（IPCはファイルベース） |

## 使い方

1. RenderDocを起動し、キャプチャファイル (.rdc) を開く
2. MCPクライアント (Claude Code 等) から RenderDoc のデータにアクセス

## MCPツール一覧

すべてのツールは `mcp__renderdoc__<name>` として公開される。読み取り系には
`readOnlyHint` を付与しているため、Claude Code 側で権限プロンプトが抑制される。

| ツール | 説明 | 種別 |
|--------|------|------|
| `list_captures` | 指定ディレクトリ内の .rdc 一覧 | 読み取り |
| `open_capture` | キャプチャを開く（既存キャプチャは閉じる） | 状態変更 |
| `launch` | アプリを RenderDoc 配下で起動（キャプチャはしない） | 状態変更 |
| `android_launch` | Android パッケージを起動（renderdoccmd.apk を自動準備） | 状態変更 |
| `capture` | 起動済みアプリのフレームをキャプチャ | 状態変更 |
| `get_launch_status` | 起動中のターゲット確認 | 読み取り |
| `list_devices` | デバイス / リモートホスト一覧 | 読み取り |
| `connect_device` | デバイス接続（キープアライブ + 自動再接続） | 状態変更 |
| `disconnect_device` | デバイス切断 | 状態変更 |
| `get_device_status` | デバイス接続状態 | 読み取り |
| `get_capture_status` | キャプチャ読込状態の確認 | 読み取り |
| `get_frame_summary` | フレーム統計・トップレベルマーカー一覧 | 読み取り |
| `get_draw_calls` | ドローコール一覧（階層構造、フィルタ対応） | 読み取り |
| `find_draws_by_shader` | シェーダー名でドローコールを逆引き | 読み取り |
| `find_draws_by_texture` | テクスチャ名でドローコールを逆引き | 読み取り |
| `find_draws_by_resource` | リソースIDでドローコールを逆引き | 読み取り |
| `get_draw_call_details` | 特定ドローコールの詳細 | 読み取り |
| `get_action_timings` | アクションのGPU実行時間 | 読み取り |
| `get_shader_info` | シェーダー/定数バッファ | 読み取り |
| `get_buffer_contents` | バッファ内容（Base64、範囲指定可） | 読み取り |
| `get_texture_info` | テクスチャのメタデータ | 読み取り |
| `get_texture_data` | テクスチャのピクセルデータ（Base64） | 読み取り |
| `get_pipeline_state` | パイプライン状態全体 | 読み取り |

## 使用例

### アプリを起動してキャプチャする（.rdc がまだ無い場合）

**起動とキャプチャは別の操作**。起動は1回だけでよく、キャプチャは好きなタイミングで
何度でも実行できる。ロード画面を避けたいゲームや、メニュー/ゲームプレイなど
「決まったフレーム番号では表せない瞬間」を撮るときはこの分離が効く。

```
# 1. 起動する（この時点ではキャプチャしない）
launch(
    executable="D:/Game/Bin/Game.exe",
    working_directory="D:/Game/Bin",
    command_line="-windowed -novsync",
)

# 2. 撮りたいタイミングでキャプチャ（何度でも）
capture(save_capture_path="D:/captures/game_01.rdc")

# 3. もう1枚
capture(save_capture_path="D:/captures/game_02.rdc")
```

#### launch の引数

| 引数 | 既定値 | 説明 |
|------|--------|------|
| `executable` | 必須 | 起動するプログラムのフルパス |
| `working_directory` | 実行ファイルのフォルダ | 作業ディレクトリ |
| `command_line` | 空 | コマンドライン引数 |
| `capture_file` | `%TEMP%\RenderDoc\mcp_<app>_<日時>.rdc` | このプログラムのキャプチャ出力先 |

戻り値の `ident` が `capture` の接続先。別のプログラムを `launch` すると
ターゲットは置き換わる（前のプログラムは終了しない）。

#### capture の引数

| 引数 | 既定値 | 説明 |
|------|--------|------|
| `num_frames` | `1` | 連続してキャプチャするフレーム数 |
| `frame_number` | なし | この通しフレーム番号でキャプチャ。**省略時は「すぐ次のフレーム」** |
| `save_capture_path` | なし | .rdc のコピー先。未指定だと一時ディレクトリのまま |
| `timeout_seconds` | `60` | キャプチャが書かれるまで待つ秒数 |
| `open_in_ui` | `true` | キャプチャ後に RenderDoc で開く（他のツールで解析するため） |

`launch` していない状態で `capture` を呼ぶとエラーになる。プログラムが終了していた場合も
エラーになるので、その場合は `launch` し直す。`timeout_seconds` を 90 秒より大きくする
場合は `.mcp.json` の `timeout`（既定 600000 ms）も合わせて確認すること。

> **Note**: この経路は UI の Live Capture ウィンドウを使わず、`ExecuteAndInject` +
> `TargetControl` で直接制御する。UI の Launch ダイアログは「起動とキャプチャが
> 一体」で、リリース版（1.47 まで）には後からキャプチャを撃つハンドルが無いため。

### Android でキャプチャする

```python
# 1. デバイスを見つけて接続（以降は 2 秒ごとに Ping、切れたら指数バックオフで再接続）
list_devices()                       # -> url: "adb://338c3cfb"
connect_device("adb://338c3cfb")

# 2. パッケージを起動。renderdoccmd.apk は自動で用意される
android_launch(
    package="com.example.game",
    intent_args="--es level 3",      # am start に渡すインテント引数
)

# 3. 好きなタイミングでキャプチャ（何度でも）
capture()
```

Android の「起動引数」はプロセスの argv ではなく **インテント引数**（`am start` の後ろに
付く `--es key value` 形式）であることに注意。デスクトップの `launch` は `command_line`
がそのままプロセス引数になる。

キャプチャ後の **replay はデバイス上で実行**され、RenderDoc 側はプロキシとして表示する
（UI と同じ挙動）。`save_capture_path` を指定した場合だけ、ローカルに `.rdc` の控えも
コピーする。デバイスのキャプチャはローカルの GPU/ドライバで replay できるとは限らないため、
既定ではコピーしない。

> **Note**: RenderDoc のドキュメントは「Android のスクリプト利用は公式サポート外」と
> 明記している。動作はするが、Android 固有の問題は自己責任になる。

### 探索の推奨順序

```
1. get_frame_summary()                       # 全体像とマーカーのevent_idを把握
2. get_draw_calls(marker_filter="Camera.Render", exclude_markers=[...])
3. find_draws_by_shader(shader_name="Toon", stage="pixel")
4. get_pipeline_state(event_id=7538)
```

### ドローコール一覧の取得

```
get_draw_calls(include_children=true)
```

### シェーダー情報の取得

```
get_shader_info(event_id=123, stage="pixel")
```

### テクスチャデータの取得

```
# 2Dテクスチャのmip 0を取得
get_texture_data(resource_id="ResourceId::123")

# キューブマップの特定の面を取得 (0=X+, 1=X-, 2=Y+, 3=Y-, 4=Z+, 5=Z-)
get_texture_data(resource_id="ResourceId::456", slice=3)

# 3Dテクスチャの特定の深度スライスを取得
get_texture_data(resource_id="ResourceId::789", depth_slice=5)
```

### バッファデータの部分取得

```
get_buffer_contents(resource_id="ResourceId::123", offset=256, length=512)
```

## エラー時の挙動

RenderDoc が起動していない / 拡張機能が未有効化の場合、各ツールは
`isError: true` とともに、何をすればよいかを示すメッセージを返す。
タイムアウト時は `RENDERDOC_MCP_TIMEOUT` を上げる。

## 要件

- Python 3.10+
- [uv](https://docs.astral.sh/uv/)
- RenderDoc 1.20+（拡張機能は RenderDoc 内蔵の Python 3.6 + PySide2 で動作）
- Claude Code 2.x（MCP spec 2025-11-25 / stdio transport）

> **Note**: 動作確認はWindows + DirectX 11環境でのみ行っている。
> Linux/macOS + Vulkan/OpenGL環境でも動作する可能性があるが、未検証。

## ライセンス

MIT
