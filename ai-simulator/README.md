# AI育成シミュレーター

PDF仕様書をもとにした、SQLite保存のWebアプリです。標準ライブラリ中心で、元の `SimpleHTTPRequestHandler` 構成を引き継いでいます。

## 起動

```bash
cd ai育成シミュレーター
python server.py
```

ブラウザで `http://localhost:8000` を開きます。

OpenAI APIを使う場合:

```bash
export OPENAI_API_KEY="..."   # Windows cmd: set OPENAI_API_KEY=...
python server.py
```

APIキーなしでも、SQLiteに保存した学習内容を使う簡易検索モードで動作します。

HTTPSで起動する場合は同梱 `server.pem` を使い、`USE_HTTPS=1 python server.py` とします。

## 実装機能
- 生徒ID/パスワードの新規登録・ログイン
- 振り返りシート（Q1〜Q7）によるAI学習
- 学習済み情報に限定したAIチャット
- 回答評価（正しい・誤り・わからない）
- 誤回答の再学習と情報源登録
- 学習日を選ぶ確認テスト
- 学習・チャット・再学習・テストの育成履歴
- AI名・見た目・口調の設定
- 10段階の成長レベル表示

## DB
初回起動時に `user.db` が自動生成されます。主なテーブル: `users`, `profiles`, `lessons`, `chats`, `evaluations`, `relearnings`, `quizzes`。

## 注意
仕様書で「今後決定」とされている成長数値化は、試作としてポイント式を実装しています。確認テストは登録知識から記述問題を生成し、現段階では自己評価方式です。


## ファイル名
トップページは `index.html`、データベースは `user.db` です。既存のデータを保持するため、同梱の `user.db` を使用してください。
