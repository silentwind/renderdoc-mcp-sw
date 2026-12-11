# RenderDoc MCP Server

RenderDoc UI拡張機能として動作するMCPサーバー。AIアシスタントがRenderDocのキャプチャデータにアクセスし、DirectX 11/12のグラフィックスデバッグを支援する。

## アーキテクチャ

**ハイブリッドプロセス分離方式**:

```
Claude/AI Client (stdio)
        │
        ▼
MCP Server Process (標準Python + FastMCP 2.x / MCP spec 2025-11-25)
        │ File-based IPC (%TEMP%/renderdoc_mcp/)
        ▼
RenderDoc Process (Extension + File Polling)
```

## プロジェクト構成

```
RenderDocMCP/
├── mcp_server/                        # MCPサーバー
│   ├── server.py                      # FastMCPエントリーポイント
│   ├── config.py                      # 設定
│   └── bridge/
│       └── client.py                  # ファイルベースIPCクライアント
│
├── renderdoc_extension/               # RenderDoc拡張機能
│   ├── __init__.py                    # register()/unregister()
│   ├── extension.json                 # マニフェスト
│   ├── socket_server.py               # ファイルベースIPCサーバー
│   ├── request_handler.py             # リクエスト処理
│   └── renderdoc_facade.py            # RenderDoc APIラッパー
│
└── scripts/
    └── install_extension.py           # 拡張機能インストール
```

## MCPツール

| ツール名 | 説明 |
|---------|------|
| `list_captures` | 指定ディレクトリ内の.rdcファイル一覧を取得 |
| `open_capture` | キャプチャファイルを開く（既存キャプチャは自動で閉じる） |
| `launch` | アプリを起動する（キャプチャはしない） |
| `capture` | 起動済みアプリのフレームをキャプチャ |
| `get_launch_status` | 起動中ターゲットの確認 |
| `get_capture_status` | キャプチャ読込状態確認 |
| `get_draw_calls` | ドローコール一覧（階層構造、フィルタリング対応） |
| `get_frame_summary` | フレーム全体の統計情報（ドローコール数、マーカー一覧等） |
| `find_draws_by_shader` | シェーダー名でドローコールを逆引き検索 |
| `find_draws_by_texture` | テクスチャ名でドローコールを逆引き検索 |
| `find_draws_by_resource` | リソースIDでドローコールを逆引き検索 |
| `get_draw_call_details` | 特定ドローコールの詳細 |
| `get_action_timings` | アクションのGPU実行時間を取得 |
| `get_shader_info` | シェーダーソース/定数バッファ |
| `get_buffer_contents` | バッファデータ取得（オフセット/長さ指定可） |
| `get_texture_info` | テクスチャメタデータ |
| `get_texture_data` | テクスチャピクセルデータ取得（mip/slice/3Dスライス対応） |
| `get_pipeline_state` | パイプライン状態全体 |
| `export_mesh` | ドローの VS 入力/出力・インデックスを CSV + meta.json に書き出す |
| `pick_triangle` | ピクセルを覆う三角形（app の頂点 index、重心座標、補間値）を手前から返す |
| `get_sampling_state` | 各ステージのテクスチャ/サンプラー状態、GL 完全性、Mali 等で (0,0,0,1) になる組合せの `risks` |
| `get_device_info` | 現在の replay の API プロパティ/ドライバ |

### get_draw_calls フィルタリングオプション

```python
get_draw_calls(
    include_children=True,      # 子アクションを含める
    marker_filter="Camera.Render",  # このマーカー配下のみ取得
    exclude_markers=["GUI.Repaint", "UIR.DrawChain"],  # 除外するマーカー
    event_id_min=7372,          # event_id範囲の開始
    event_id_max=7600,          # event_id範囲の終了
    only_actions=True,          # マーカーを除外（ドローコールのみ）
    flags_filter=["Drawcall", "Dispatch"],  # 特定フラグのみ
)
```

### キャプチャ管理ツール

```python
# ディレクトリ内のキャプチャファイルを列挙
list_captures(directory="D:\\captures")
# → {"count": 3, "captures": [{"filename": "game.rdc", "path": "...", "size_bytes": 12345, "modified_time": "..."}, ...]}

# キャプチャファイルを開く（既存キャプチャは自動で閉じられる）
open_capture(capture_path="D:\\captures\\game.rdc")
# → {"success": true, "filename": "game.rdc", "api": "D3D11"}
```

### 逆引き検索ツール

```python
# シェーダー名で検索（部分一致）
find_draws_by_shader(shader_name="Toon", stage="pixel")

# テクスチャ名で検索（部分一致）
find_draws_by_texture(texture_name="CharacterSkin")

# リソースIDで検索（完全一致）
find_draws_by_resource(resource_id="ResourceId::12345")
```

### GPU タイミング取得

```python
# 全アクションのタイミングを取得
get_action_timings()
# → {"available": true, "unit": "CounterUnit.Seconds", "timings": [...], "total_duration_ms": 12.5, "count": 150}

# 特定のイベントIDのみ取得
get_action_timings(event_ids=[100, 200, 300])

# マーカーでフィルタリング
get_action_timings(marker_filter="Camera.Render", exclude_markers=["GUI.Repaint"])
```

**注意**: GPUタイミングカウンターはハードウェア/ドライバーによっては利用できない場合があります。
`available: false` が返された場合、そのキャプチャではタイミング情報を取得できません。

## 通信プロトコル

ファイルベースIPC:
- IPCディレクトリ: `%TEMP%/renderdoc_mcp/`
- `request.json`: リクエスト（MCPサーバー → RenderDoc）
- `response.json`: レスポンス（RenderDoc → MCPサーバー）
- `lock`: 書き込み中ロックファイル
- ポーリング間隔: 100ms（RenderDoc側）

## Claude Code 連携

- transport は stdio。`.mcp.json` の `renderdoc` エントリで `uv run --directory <repo>` 起動。
- サーバーは `initialize` で `instructions` を返し、`get_frame_summary` →
  `get_draw_calls` → 詳細取得、という探索順序をモデルに伝える。
- 各ツールに `title` と `ToolAnnotations` を付与済み。読み取り系は `readOnlyHint=True`、
  `open_capture` のみ `destructiveHint=True`（開いているキャプチャを閉じるため）。
- ツールは `mcp__renderdoc__<name>` として見える。
- 初回は `.mcp.json` の承認が必要（`claude` を対話起動して承認）。
- タイムアウト: ブリッジ側は `RENDERDOC_MCP_TIMEOUT`（既定60秒）、
  `.mcp.json` 側は `timeout: 120000` ms。

## 開発時の確認方法

MCP ハンドシェイクとツール一覧は stdio クライアントで確認できる:

```python
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
# StdioServerParameters(command="uv",
#   args=["run","--directory","~/renderdoc-mcp","renderdoc-mcp"])
```

RenderDoc 未起動時は `get_capture_status` などが `isError: true` と
「拡張機能を有効化してください」というメッセージを返すのが正しい挙動。

## 開発ノート

- 起動とキャプチャは分離している（`launch` / `android_launch` / `capture`）。実装は
  `rd.ExecuteAndInject(...)` / `remote.ExecuteAndInject(...)` → `result.ident` を保持 →
  `capture` で `rd.CreateTargetControl(url, ident, ...)` → `TriggerCapture`/`QueueCapture`
  → `ReceiveMessage` ポーリング → `msg.newCapture.path`。
- **Android の起動はパッケージ名 + インテント引数**。`ExecuteAndInject(packageAndActivity,
  workingDir, intentArgs, ...)` は内部で `adb shell am start -S -n pkg/activity <intentArgs>`
  を実行する（`renderdoc/android/android.cpp`）。activity 省略時は既定のランチャー activity を
  解決する。renderdoccmd.apk は `qrenderdoc.RemoteHost(url).Launch()` →
  `IDeviceProtocolController::StartRemoteServer` が用意する。
- **replay はデバイス側で実行する**。`ctx.ConnectToRemoteServer(RemoteHost(url))` で replay
  マネージャをリモートに向けてから `ctx.LoadCapture(path, opts, path, temporary, local=False)`。
  `ReplayManager::run()` は `m_Remote` があれば `m_Remote->OpenCapture(...)` を使う。
  ローカルにコピーして replay すると GPU/ドライバ差で開けないことがあるため、既定では
  コピーしない（`save_capture_path` 指定時のみ控えをコピー）。
- 接続は 5 秒でアイドルタイムアウトする。`socket_server` の 100ms タイマーから
  `handler.tick()` → `DeviceManager.tick()` を呼び、2 秒ごとに `Ping()`、失敗時は
  指数バックオフ（5s→60s）で再接続する。tick は `_busy` 判定より前に置く。
- `CaptureDialog` は起動とキャプチャが一体で、リリース版（1.47 まで）には後から
  キャプチャを撃つハンドルが無い（`CaptureConnection` は master のみ）。

- 大きなデータはファイルへ: `get_shader_source` / `get_post_vs_data` / `get_buffer_contents`
  は `out_path` を受け取りパスだけ返す。レスポンスファイルは `.tmp` に書いて `os.replace`
  （大きな JSON を MCP 側が書き込み途中で読む不具合の対策）。
- `replace_shader` は `source` / `source_path` / `patch` のいずれか 1 つ。`patch` は常に
  元ソース（`_base_source`）から `[{find, replace, count}]` を適用し、マッチ数が違えば失敗。
- `open_capture(replay_on_device=True)` は `ctx.Replay().CopyCaptureToRemote()` でデバイスへ
  コピーしてから `LoadCapture(remote, opts, orig, False, local=False)`。
- `disconnect_device(stop_server=True)` は MCP サーバー側で `adb shell am force-stop
  org.renderdoc.renderdoccmd.arm64/arm32`（adb は `ADB` 環境変数 → SDK → PATH）。
- GL の `access.index` は `refl.readOnlyResources` の添字（`fixedBindNumber` ではない）。
  `textureCompleteness` はドライバの判定ではない（Mali-G71 で RGBA32F+LINEAR を回放しても空）。
  判定は `risks` と対象端末での回放比較で行う。
- 拡張機能の更新: `python -I scripts/install_extension.py` → `reload_extension`。
  MCP サーバー側（`mcp_server/`）の変更は Claude Code 側で MCP を再起動するまで反映されない。

- RenderDoc内蔵Pythonにはsocket/QtNetworkモジュールがないため、ファイルベースIPCを採用
- RenderDoc拡張機能はPython 3.6標準ライブラリのみ使用
- ReplayControllerへのアクセスは`BlockInvoke`経由で行う

## 参考リンク

- [FastMCP](https://github.com/jlowin/fastmcp)
- [RenderDoc Python API](https://renderdoc.org/docs/python_api/index.html)
- [RenderDoc Extension Registration](https://renderdoc.org/docs/how/how_python_extension.html)
