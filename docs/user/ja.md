# Media Time Guard – ユーザーガイド（日本語）

Media Time Guard は、ある人物の1日のメディア時間をその人物のメディアプレーヤー
（例: Sonos One）上で制限し、1日の予算を使い切ると再生を停止します。カウントされるのは
割り当てたプレーヤーの `playing` 状態のみで、他のデバイスやアプリは対象外です。

## 1. インストール

**HACS 経由（推奨）**
1. HACS を開く → ⋮ メニュー → *カスタムリポジトリ*。
2. リポジトリ URL を追加し、カテゴリは **Integration**。
3. *Media Time Guard* を検索してダウンロード。
4. Home Assistant を再起動。

**手動:** `custom_components/media_time_guard/` フォルダを `<config>/custom_components/` に
コピーして HA を再起動します。

## 2. 人物の設定

*設定 → デバイスとサービス → 統合を追加 → 「Media Time Guard」*。
人物ごとに1つのエントリが作成されます。ウィザードは5ステップです:

1. **人物とプレーヤー**
   - **名前**: 例 `Luke`（重複不可）。
   - **メディアプレーヤー**: 1つ以上。プレーヤーは **1人** にのみ割り当てられます。
2. **1日の予算**: 月曜〜日曜の分数。`0` = 終日禁止。
3. **警告**（任意）: 有効/無効、残り時間のしきい値（分）、方式:
   - **TTS**: TTS エンジンとアナウンス文を選択。`{minutes}` は残り分数に置換されます。
   - **メディア**: 再生するメディア URL / コンテンツ ID。
4. **リセット**: カウンターをリセットする時刻（既定 `00:00`）。
5. **アクセス**: *管理者と選択したユーザーのみ変更可能*（既定はオフ）、および任意で追加で許可する管理者以外のユーザー。

後でエントリの **設定** ボタンから変更できます。

## 3. 動作

- 割り当てられたプレーヤーの少なくとも1つが **再生中**（`playing`）のときのみ時間が加算されます。
- 複数のスピーカーで同時に再生しても **二重には** 加算されません。
- 予算を使い切ると、すべてのプレーヤーが **停止** され、その日の残りはロックされます。
  スピーカーの電源を入れ直しても HA を再起動してもロックは **解除されません**。
- 終了の少し前に1回限りの警告が出ます（有効な場合）。

## 4. 人物ごとのエンティティ

| エンティティ | 意味 |
|---|---|
| `sensor.media_time_<person>_remaining` | 本日の残り分数 |
| `sensor.media_time_<person>_used` | 本日の使用分数（長期統計あり） |
| `sensor.media_time_<person>_status` | `available`、`playing`、`used_up`、`suspended`、`blocked` のいずれか |
| `switch.media_time_<person>_suspend_today` | 本日の強制を一時停止（例: 病気） |
| `switch.media_time_<person>_blocked` | block all of the person's speakers until further notice |
| `number.media_time_<person>_extend` | 本日の追加分（絶対値） |
| `button.media_time_<person>_extend_15` / `_extend_30` | +15 / +30 分 |

センサーの属性: `budget_minutes`, `used_minutes`, `remaining_minutes`, `is_locked`,
`is_suspended`, `is_blocked`, `extra_minutes_today`, `warned_today`。

## 5. よくある操作

- **時間を増やす:** +15/+30 ボタンを押す、number エンティティを設定する、または
  `media_time_guard.extend_time` を `person` と `minutes` で呼び出す。
- **本日は制限なし（子供が病気）:** *Suspend Today* スイッチをオンにするか、
  `media_time_guard.suspend_today` を `suspended: true` で呼び出す。
- **Block the speakers until further notice:** turn on the *Blocked* switch or call
  `media_time_guard.set_blocked` with `blocked: true`.
- **手動リセット:** `media_time_guard.reset_person` を呼び出す。

## 6. 既知の制限

カウントは `playing` 状態に基づきます。**ミュートや非常に小さい音量での再生も加算されます**。
プレーヤーが依然として「再生中」だからです。

## 7. 誰が変更できますか？

**アクセス**ステップで制限をオンにすると、この人のメディア時間を変更（延長、追加時間、今日は一時停止、
ブロック/解除、リセット）できるのは**管理者**、**選択したユーザー**、**オートメーション**だけになります。
それ以外（例：子どもが使う壁掛けタブレットのアカウント）は、ダッシュボード、Assist、APIのいずれでも
「Unauthorized」になります。残り時間は全員に表示されたままです。

重要：オートメーションはユーザーなしで実行されるため、常に許可されます。子どもが（ヘルパーやボタンなどで）
起動でき、時間を延長するようなオートメーションは作らないでください。エンティティを音声サテライトや
HomeKitに公開しないでください。
