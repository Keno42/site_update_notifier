# site_update_notifier

Discord（と Slack）の bot。機能:

- **サイト更新の通知**: `CHECK_URL` の記事一覧を `CHECK_INTERVAL` 秒ごとに確認し、新しい記事を `CHANNEL_ID` に投稿する
- **会話**: bot へのメンション（またはロール）に ChatGPT（`GPT_MODEL`）で返事をする。その会話のメッセージ（自分の発言か bot の返事）に同じチャンネルで返信すると会話が続き、それ以外への返信は新しい会話になる（`src/chat.py`）
- **PDF を読ませる**: メンションに PDF を添付すると、その内容を踏まえて答える（本文が空なら要約）。PDF は OpenAI の Files API に上げて会話の履歴は `file_id` だけを持つので、返信で会話を続けても PDF を送り直さない。上げた PDF は 1 日で OpenAI 側から自動で消え、それより古い PDF は会話から外れる。PDF は 1 つの会話で合わせて 32MB まで（会話は毎回すべての PDF を送るため）。断られた発言は会話に残さない（`src/chat_files.py`）。`GPT_MODEL` は PDF 入力に対応したモデルであること。長い返事は 2000 字ずつに分けて送る
- **音声の書き起こし**: メンションに音声を添付すると Whisper で書き起こす（Slack では音声を投稿したスレッドに返す）。長い音声は約 12 分ずつに分けて処理する（`src/transcribe.py`）
- **語学レッスン**: `/lesson` ほか（以下）

## /lesson（language-learning-audio）

[language-learning-audio](https://github.com/Keno42/language-learning-audio) を
submodule (`external/language-learning-audio`) として取り込み、Discord から語学レッスンを回す。

`/lesson` を実行すると:

1. 振り返りキューから最大 `LESSON_REVIEW_LIMIT` 問を 1 問ずつ出す（問い → 「答えを見る」→
   「言えた / 迷った / 言えなかった」。答えはスポイラーにしない: PC 版 Discord は一度開いた
   スポイラーを、編集で次の問いに変わっても開いたままにするため）。直前のレッスンの新出は上限を
   超えても全部出し、全部に答えるまで次のレッスンは生成しない（答えのない項目は音声レッスン側で
   「言えた」とみなされるため）。振り返らずに生成したいときは `/lesson-auto`。
   続けて場面カードと読みカードを数枚ずつ出す（下の「場面カード」「読みカード」）
2. 答えた結果を `audiolesson report --recalled … --hesitated … --failed …` で送る
3. 次のレッスンを生成し、その問いをキューに足して、音声と transcript をチャンネルに投稿する
   （「Discord 振り返り: 次回 15問（確認待ち 43件: 未出題 …・1回 …・言えた×2+ …）」のように次回の見通しと、
   確認待ちの内訳も添える。内訳は `/lesson-week` と、レッスンの記録の `review_backlog.json` にも残る。#123）
4. 生成物を消す（残るのは `learner.json`、振り返りキュー `pending_review.json`、場面カード・読みカードの
   予定 `scene_queue.json` / `reading_queue.json`、聞き取りカードの記録 `listen_log.jsonl`、フィードバック用のレッスンの記録 `lesson_manifests/` と
   `lesson_feedback.jsonl`）

**生成に失敗したとき**（#110, #111, #116）:

- 音声合成のサービスが断った（403 など）ときは一文で知らせ、トレースバックやサーバのパスはチャンネルに出さない（全文はログへ）。
  生成中の表示には「音声合成 120/450・再試行中（403、2/4）」のように再試行の様子が出る
- 失敗の知らせに「もう一度生成」ボタンが付く（本人だけ）。振り返りはやり直さず、同じ長さで生成だけをやり直す
- ボタンを使わずに `/lesson` を打っても、**終わった振り返りのあとにレッスンがまだできていなければ**（振り返りのログ
  `review_log.jsonl` の最後の終わった振り返りが、最後に生成したレッスンより新しく、2 日以内なら）、振り返りを飛ばして生成だけを
  やり直す。振り返りが一度でも二度でも、何日またいでも同じ。途中で閉じた振り返りは数えない

### 振り返りキュー

音声レッスンの間隔反復（`learner.json`）とは別に、「いつ Discord で自己申告を求めるか」を
`pending_review.json` で管理する（`src/review_queue.py`）。

- 単位は**問い**。«Ég vil fara heim.» のように複数の項目を一度に言う問いは 1 件で、その結果は
  含まれる項目すべてに当てはめる（どちらで詰まったかは分けられないため）。同じ項目が別の問いに
  入ることもある

- 問いは原則として消えない（例外は下の、答えないまま次のレッスンに進んだ新出）。上限で出せなかった
  問い、時間切れで答えなかった問いは未回答（unseen）のまま次回に回る。答えた問いは、その問いの
  状態と次の期限だけが変わる
- 新出項目の問いはすぐ（同じ日の次の `/lesson` でも）出す。復習した項目の問いは、その項目が
  まだキューにないときだけ入る（翌日から）
- 出す順: 新出の未回答（新しいレッスンのものから）→ 期限の来た「言えなかった」→「迷った」→
  その他の未回答 →「言えた」→（上限に余りがあれば）期限前のもの。同じ順位では期限の早いもの、
  最後に答えたのが古いものから。答えのない項目は音声レッスン側で「言えた」とみなされるので、
  前回の新出は必ず先に確かめる。期限を 7 日以上過ぎた問いは「言えなかった」と同じ順位に上がる
- 直前より前のレッスンの新出で、答えないまま次のレッスンに進んだもの（`/lesson-auto` を挟んだ
  ときなど）は、次の `/lesson` の開始時にキューから外す（音声レッスン側では「言えた」扱い済み）。
  その項目が後の復習でまた出れば、通常の問いとして入り直す
- 次の確認まで: 言えなかった 1 日 / 迷った 1→3→7 日 / 言えた 1→3→7→14→30 日
  （同じ結果が続くたびに伸びる。`INTERVALS` で変えられる）
  場面カードを初めて見て「言えた」ときだけは、最初の 1 日を飛ばして 3 日後から始まる（翌朝また出ると繰り返しに感じるため。
  「迷った」「言えなかった」、読みカード、項目の問いは変わらない）
- 結果はすべて音声レッスン側にも伝わる: 「言えなかった」は `report --failed`（段階が下がり、
  翌日に復習、次のレッスンで 1 秒長く待つ）、「迷った」は `--hesitated`（復習の間隔が半分に
  縮む）、「言えた」は `--recalled`（予定どおり。確認済みとして数える）。答えのない項目は
  音声レッスン側で「言えた」とみなされる
- 報告は出題元のレッスンごとに `report --lesson <出題元>` で送る。最新のレッスンが「報告済み」に
  なる（手動モードのペースに効く）のは、そのレッスンの問いに答えたときだけ
- 報告が失敗しても答えは失われない。届いていない報告はキューに残り、次の `/lesson` の最初に
  送り直す（届いた報告は二度送らない）
- 音声レッスンの plan が出さなくなった問いは、キューにも残さない（language-learning-audio #239）: `plan.json` の `review_refined`
  のうち、部分の問いが文に含まれた・同じ答えの問いが一つになった・家のない部分が復習から外れた、の問いをキューから外し、
  それを含む文の問いが入っていなければ入れる（外した問いの期限と未解決の印を引き継ぐ）。#254 より前の plan の問いは、最初の
  `/lesson` で一度だけ `audiolesson refine-review` にかけて整える（`pending_review.json` の `refined` が済んだ印。
  読めなければ、保存したままにして次にもう一度試す）。
- 1 回の振り返りの 3 分の 1 は、期限の来た、前に答えたことのある「言えた / 迷った」の問いに回す（最後に確かめてから一番長いもの
  から。新出の確認と未解決が席を埋めても、定着の確認が飢えないように。language-learning-audio #220, #109）
- 期限の来た問いが 100 件（`BACKLOG_MAX`、1 週間で聞ける数）を超えたら、何度も言えた問いの期限を 14〜27 日先へ送る
  （消さない: 履歴はそのまま。新出・未解決・言えなかった / 迷った・試しの文は送らない）
- 前回確かめてから 3 日以上空いた答えは、その日数を `report --gaps 項目=日数` で一緒に送る（#118）。音声レッスン側は、
  7 日以上空いて「言えた」項目の ease を上げて間隔を伸ばし、3–6 / 7–13 / 14+ 日ごとの定着率を数える（language-learning-audio
  #298）。生成側が `--gaps` をまだ知らなければ日数なしで送り直し、その日数は手放す（#128: 日数はその答えについて測ったもの）
- 旧形式の `pending_review.json`（`{"lesson", "questions"}`）は最初に読んだときに変換する。
  変換した問いはすべて未回答・当日期限で、元のファイルは `pending_review.json.v1.bak` に残る

`/lesson-auto` は振り返りも自己申告もせず、生成と投稿だけをする（自己申告が面倒な人向け）。
language-learning-audio の auto モード（`generate --auto`）で動き、報告がなければ
「できた」とみなしてペースが上がっていく。auto モードは learner.json に残るので、
その後 `/lesson` で振り返って `--failed` を報告すれば、その分ペースは落ちる。

### ユーザーごとの設定（`/lesson-configure`, #92）

希望する人向けのオプション（学習設計の外）。`<LESSON_ROOT>/<user>/lesson_settings.json` に保存する。

- **レッスンの長さ**: 5 / 10 / 15 / 30 分。`/lesson minutes:30` はその 1 回だけの上書きで、保存した設定は変わらない。
  振り返り（問い・カード・必須にする未解決項目の確認）の量もこの長さに比例する（30 分で `LESSON_REVIEW_LIMIT` などの値そのまま）。
- **新出表現の一覧**: 「レッスンと一緒に出す」（投稿への返信で、すぐ）か「フィードバックの後に出す」（今まで。
  その間も「新出表現をすぐ表示」ボタンで出せる）。
- **並び順**: 「新出をまとめて先に → 既出」（`generate --order new-first`）か「混ぜる」（今まで）。
- **フィードバック後の解説**: 「解説する」にすると、フィードバックで「練習が足りなかった」表現を選んで送ったあと、
  選んだ理由（下のフォーム）に合わせた解説（意味・使う場面・音のコツ）をチャンネルに出す。チャットと同じ LLM
  （`GPT_MODEL`）に、表現とその意味と理由だけを送る（メモや学習の記録は送らない）。既定は「解説しない」。
- 15 分より短いレッスンのフィードバックは「量・難しさ」「練習が足りなかった」（とその理由）と送信だけの簡易フォームになる。
- **アイスランド語の指示**（language-learning-audio #429）: 「段階的に進める」（指示を 1 レッスンに 1 つずつアイスランド語に置き換え、
  英語の訳は教えたレッスンと次のレッスンだけ）か「置き換えない」（英語のまま。習った指示の問いも振り返りから外す）。
  レッスンを 10 回終えた人に、`/lesson` の開始時に一度だけ二択で聞く（答えるまで毎回）。答えるまでは `generate --instructions pending`:
  まだ一つも習っていなければ置き換えず、習い始めていれば続ける。習った指示は、振り返りで 🔊 で聞いて意味を答える
  （language-learning-audio #666: 指示は聞いてわかればよく、言う練習はしない。答えの前はアイスランド語を文字で出さない。🔊 がなければ出す）。
- **自己紹介の名前と年齢**（language-learning-audio #428）: 教材の人物（«Ég heiti Yuki.»、20 歳）の代わりに、自分の名前と年齢で
  自己紹介の文を練習する（`generate --own-name`, `--own-age`）。名前はラテン文字の 1 語（「-」で教材の名前に戻す）、年齢は教材にある年齢
  （13〜20、25、30、40 … 90）のときだけ使われる（0 で戻す）。相手の名前やほかの数の練習は変わらない。個人の値なので、
  フィードバックの同期（`FEEDBACK_SYNC_REPO`）では、その記録を作ったときの値（記録の `generate_args`）を教材の人物の値に
  戻してから送る（`src/own.py`）。設定をあとで変えたり消したりしても、前の記録はその記録の値で消される。
- **豆知識の背景**（language-learning-audio #625）: 「日本」（既定。未設定もこれ）は、日本との比較や日本語の言葉（銭湯、お土産など）を
  入れた豆知識をそのまま流す（`generate --background ja`）。「なし」は `--background` を渡さず、その比較を除いた版を流す。
  この bot の画面は日本語なので、使う人は日本語話者として扱う。

設定ができる前からの人（`learner.json` がある）は、設定ファイルを作るまで今までどおり
（`LESSON_MINUTES`・フィードバックの後に一覧・混ぜる）。新しい人の既定は `LESSON_DEFAULT_MINUTES` など（下）。

生成中はチャンネルに「生成中…（経過 3:15）音声合成 120/450」のような 1 通を出し、
15 秒おきに書き換える。初回はすべての文を音声合成するので時間がかかる（キャッシュを
残せば 2 回目以降は新しい文だけ）。

音声がアップロード上限を超えるときは ffmpeg でビットレートを落として送る。

### カード（場面カード・「読んでみよう」）

問いのあと、場面カード（`LESSON_SCENE_CARDS` 枚、既定 3）、「読んでみよう」（読みカード、`LESSON_READING_CARDS` 枚、
既定 3）を 1 枚ずつ出す。場面カードは「答えを見る」→「言えた / 迷った / 言えなかった」。「読んでみよう」は
評価しない（「答えを見る」→「次へ」だけ）: レッスンに出ていない言葉もあり、発音を教える場もないので、
言えた／言えなかったは聞かない。見たカードは「言えた」と同じ間隔で次に回す（別のユーザーの声、2026-10-23）。

- **振り返りの時間は増えない**: 問いの上限をカードの分だけ減らす（既定なら問い 14 + 場面 3 + 読み 3）。
  直前のレッスンの新出の問いと、期限の来た未解決（open）項目の問い（項目ごとに 1 問）は必ず出すので、
  カードはその残りの分だけ（場面カードが先、問いは最低 1 問残す）
- カードは毎回 CLI（`audiolesson scenes` / `audiolesson reading`）の JSON をメモリ上で読むだけで、
  ディスクには書かない。残すのはカード ID ごとの予定（`scene_queue.json` / `reading_queue.json`、
  `src/cards.py`）だけ。読めなかったときはカードなしで振り返る。デッキから消えたカードは出さない
- 出す順: 期限の来たカード（言えなかった → 迷った → 言えた。「読んでみよう」は見たものすべてが「言えた」扱い）→ デッキ順の新しいカード。次の確認までの
  日数は振り返りの問いと同じ。結果は音声レッスン側（`learner.json`）には報告しない
- 🔊 は押した本人にだけ mp3 が届く（edge-tts、`src/speech.py`。公開カードの音声は
  `<LESSON_ROOT>/reading-tts/` にキャッシュ）

#### 場面カード（language-learning-audio #129）

旅行の can-do 場面の一場面を台本どおりに練習する（`src/scenes.py`）。

- 日本語の状況（例:「レジで店員に何か聞かれました」）→ 相手の言葉があれば 🔊 でアイスランド語を聞く
  （答えの前は文字では出さない）→ 声に出して答える →「答えを見る」で相手の言葉の文字と意味、答えの例。
  答えの後の 🔊 は答えの例の発音
- 種類: 相手の言葉に答える（respond）、自分から言う（initiate: 挨拶・トイレの場所など）、分からない
  早口を聞き返す（repair）。店員の決まり文句（«Viltu poka?» «Hvað má bjóða þér?»）は答える場面で聞く
- 出すのは、答えに必要な表現をレッスンで習ったカードだけ（`audiolesson scenes --learner`）。
  年末年始のカードは旅程の設定の `season` が合うときだけ
- **準備状況**: `LESSON_READINESS_DAYS` 日ごと（既定 7 日）に、レッスンの投稿へ場面ごとの状況を添える。
  準備OK（その場面のカードが全部出題でき、最後の評価がどれも言えた）・練習中・未学習（まだ 1 枚も
  出題できない）の数を Tier A / B ごとに。前回添えた日は `readiness_reminder.json`

#### 聞き取りカード（language-learning-audio #672）

現地の人の言うことが分かるか（O2）を、自己評価ではなく最初のタップで測る（`src/listening.py`）。

- 場面カードの枠のうち 1 枚が、まだ出していない聞き取りカードになる（振り返りは増えない）。カードは
  `audiolesson listen-cards --learner` の JSON: 済んだテーマのレベルの相手の言葉で、レッスンでまだ聞いていない言い方のもの
  （数を言う文と、信頼チェックで止まる文は出ない）
- 🔊 で聞く（選ぶ前は文字を出さない）→ 意味を 4 つから番号のボタンで選ぶ → 文字と意味と正誤 →「次へ」
- 最初のタップは答えを見せる前に `listen_log.jsonl` に残す（日付・カード ID・テーマ・見せた選択肢と正解の番号・選んだ番号・正誤・未習の語の数・選ぶ前に 🔊 の音声が届いたか）。正答率に数えるのは、音声が届いてから選んだタップだけ（🔊 を押さなかった、音声を作れなかった、🔊 がなく文字を読んだタップは数えない）。
  一度出したカードは二度と出さない（自分の予定は持たない）。結果は音声レッスン側には報告しない
- 準備状況に、過去 `LESSON_READINESS_DAYS` 日の最初のタップの正答率（テーマ別）を 1 行添える。
  language-learning-audio がこのコマンドを持たない版なら、聞き取りカードは出ない

#### 「読んでみよう」（読みカード、language-learning-audio #133）

音声レッスンは綴りを見せないので、看板・店の言葉・地名などを声に出して読む（`src/reading.py`）。

- 書いてあるものを声に出して読んでみる →「答えを見る」で意味・読み方の目安・成り立ち（地名の部品）→「次へ」。
  🔊 は答えを見た後だけ（先に聞くと読む練習にならない）
- デッキの順: 文字と音 → 看板 → 店 → 地名 → 地名の部品

### 旅程のプロフィール（language-learning-audio #132）

旅程の設定は次のどちらかに書く（両方あれば 1 を使う）:

1. `<LESSON_ROOT>/<名前>/trip.toml`（その人だけの設定。サーバーに手で置く）
2. `/lesson` を実行するチャンネルの**トピック**（同じ旅行の人だけがいるチャンネル向け。スレッドなら
   親チャンネルのトピック）。`[trip]` の行から空行までか、1 行の `trip = { … }` で書く:

   ```text
   アイスランド旅行 🇮🇸
   [trip]
   departure = 2030-01-31
   boost = ["A6", "B2"]
   places = ["Ísafjörður"]
   season = "winter-holidays"
   ```

   ```text
   trip = { departure = 2030-01-31, boost = ["A6", "B2"], season = "winter-holidays" }
   ```

キーはどちらも `departure` / `boost` / `places` / `season`（どれも省略できる。空なら Tier A → B の
順）。意味は language-learning-audio の `audiolesson/trip.py` と `docs/TRAVEL-CANDO.md`。

設定があると:

- 生成に `--trip` で渡す: 旅行の can-do 項目（`season` があればその季節の分も）を先に教える
  順番になる。**ペースは変わらない**（言えた / 迷った / 言えなかったで決まるまま）
- `places` の地名も読みカードになる（ID は `own_1`, `own_2` … と番号だけ）。カードは振り返りの
  チャンネルに出る。trip.toml の地名をチャンネルの他の人に見せたくないなら
  `LESSON_READING_OWN_PLACES = False`
- bot は設定の値をどこにも書かない。trip.toml は CLI に渡すだけ。トピックの設定は決まった形の
  TOML に直して一時ファイルにし、使い終わったら消す。レッスンの記録（`manifest.json`）に残るのは
  `trip_sha256`（どの版で生成したか）だけで、引数のパスはトピックなら `channel-topic` と残る。
  エクスポートにも中身は入らない。自分の地名のカードの 🔊 音声も一時ファイルで、送ったら消す
- トピックの `[trip]` を読めないとき（TOML の誤り、知らないキー、型の違い）は、生成の前に
  「チャンネルのトピックの旅程の設定を読めませんでした: …」と出して旅程なしで生成する。
  案内にはキー名と位置だけを出し、値は出さない
- トピックはチャンネルに入れる人全員に見える。**同じ旅行の人だけがいるチャンネル**で使う

### レバー（チャンネルのトピック）

生成の設定のうち「レバー」（language-learning-audio の `docs/LEVERS.md`）は、`/lesson` を実行する
チャンネルのトピックに `[levers]` の節（または 1 行の `levers = { … }`）を書くと変えられる
（`src/levers.py`）。旅程の `[trip]` と同じトピックに並べて書いてよい（節は空行か次の `[…]` で終わる）:

```text
[levers]
late_unhinted_recall = true  # 新出の最後の確認はヒントなし
pause_multiplier = 1.2       # 答える時間の倍率（0.3〜3）
```

- トピックに `[levers]` があれば、`LESSON_EXTRA_ARGS` にある同じレバーより優先する。書かなかった
  レバーは既定（無効）になる。`[levers]` がなければ `LESSON_EXTRA_ARGS` のまま
- 変わるのは次に生成するレッスンだけ。使った値はレッスンの記録（`manifest.json` の引数と
  `plan.json` の `config.levers`）に残るので、フィードバックと突き合わせられる
- 読めないとき（知らないキー、範囲外の値）は「チャンネルのトピックのレバーの設定を読めませんでした: …」
  と出して `config.py` の設定で生成する
- なくなったレバー（`max_same_situation`）が残っていても、ほかのレバーはそのまま使い、消すよう案内する

### 案内

`/lesson` は、いま何をする時間かを短く案内する。

- 振り返りの最初の問いに「これから定着度チェックです（前回までの表現、全 N 問）」と手順を添える。
- レッスンの投稿に、聞き終えたらフィードバックボタン（または `/lesson-feedback`）で記録するよう添える。

### レッスン後のフィードバック（language-learning-audio #128）

レッスンの手応えを直後に 30 秒ほどで記録し、SSH なしで Discord から取り出す（`src/feedback.py`）。
記録するだけで、v1 では `learner.json`・復習・次のレッスンの生成には一切使わない。

- レッスンの投稿に「フィードバック」ボタンが付く（`/lesson-feedback [lesson]` でも開ける）。
  ボタンは custom_id に学習者とレッスンの記録の ID（`lesson-012`、再生成なら `lesson-012.2`）
  を持つので、自動更新で bot が再起動した後でも、同じ番号を再生成した後でも、押した投稿の
  レッスンに紐付く。押せるのはそのレッスンを受けた人だけ
- フォーム（本人にだけ見える）: 今日の新しい表現の一覧（訳つき）と、レッスンの記録から機械が
  気づいたこと（「後半に出てこなかった気がする」「終わり近くに、ヒントなしで言う場面がなかった」。
  language-learning-audio の plan.json の `review_candidates`。当てはまるかだけ答える）を見ながら
  - 練習が足りなかった・言えなかった表現（複数選択、なければ選ばなくてよい）。今日の新出のあとに、このレッスンで言わせた
    新出以外の項目（想起・つなぎ・文づくりの問いに入ったもの。復習に選ばれた項目に限らない。未解決のものを先に、あとは出た順。
    説明の頭に「復習:」。説明は plan.json の `exercise_items`）も並ぶ（25 件まで。language-learning-audio の lesson 28 で、
    復習で言えなかった表現を選べなかった）。新出の 60% 以上かどうかは新出だけで数える。「覚えた」は聞かない:
    直後の「覚えた」は当てにならず、翌日の振り返りが測る（language-learning-audio の
    docs/LEARNING-DESIGN.md H10）が、「思い出せない」は当てになる。選ばなかった項目は「不満なし」で、
    「十分」ではない。選んだ項目は、送信と同時に `report --sooner` で音声レッスンに報告され（間隔の半分以内に
    もう一度。「迷った」などの結果としては数えず、埋め込みの項目の判定や「報告済み」にも触れない, language-learning-audio #222）、新出の 60% 以上を選んだレッスンは、選んだ負荷が何であっても `load_effective`
    を「重い」として記録する。負荷（`load_effective`）は同じ report 呼び出しの `--load` で送られ（何も選ばなくても送る）、
    ペースの入力になる（language-learning-audio #218）。/lesson の進行中に送信したときは、報告を取っておいて
    /lesson が終わってから送る（learner.json に鍵がないため）。
    以前あった「ほとんど出てこなかった・聞こえなかった表現」の欄は外した（一度も使われなかった, #81）
  - 選んだ表現が難しかった理由（複数選択、選ばなくてよい）: 発音しにくい / 聞き取りにくい / 意味・使う場面が浮かばない /
    覚えにくい。レッスン単位で、選んだ表現すべてについて答える。`sooner_reasons` として記録し（language-learning-audio の
    lesson 27 で、理由がメモにしかなかった）、「フィードバック後の解説」の手がかりにする
  - 今日のレッスンの量・難しさ: 軽い / ちょうどいい / 重い（これだけ必須）
  - 当てはまること・気になった点（機械が気づいたことのほか、同じ表現がくり返し出すぎた・何を答えれば
    いいか分からない問いがあった・テンポが合わない・その他）
  - メモ（任意）
  - 選択肢の文言は記録に残さない（保存するのは `unheard` `sooner` `sooner_reasons` `load` `friction` などのキー。以前の
    フォームの記録には `usable` がある）ので、言い回しを変えても過去の記録とそのまま比べられる
- 「送信」は、押すとすぐ「記録しています…」に変わり、記録が済むと「記録しました」になる。記録の途中で押し直しても
  二度は記録しない。**Discord が「インタラクションに失敗しました」と出したとき**は、押し直さずに少し待つ: 記録できていれば
  チャンネルに「フィードバックは記録しました」と出る。出なければ `/lesson-feedback-report` で記録を確かめてから、
  `/lesson-feedback` で送り直す（同じ内容は二重に記録されない）
- `/lesson-feedback-report [lesson]`: 最新のフィードバックの要約を投稿
- `/lesson-feedback-export [lesson]`: フィードバックとレッスンの記録一式を zip で添付
  （Issue や PR、外部での分析用）。learner.json とメモを含むので本人にだけ見える形で返す
- `lesson` は `12`（その番号の最後の記録）、`12.2` や `lesson-012.2`（再生成した記録）、
  `lesson-012`（1 回目）。省略すると最新
- `/lesson` と同じく、`LESSON_CHANNEL_ID` を指定するとそのチャンネルでだけ使える

置き場所は learner.json と同じ `<LESSON_ROOT>/<名前>/`（git の外なので、自動更新の pull で
消えたり上書きされたりしない）:

```text
lesson_feedback.jsonl     追記のみ。1 行 = 1 回分（記録の ID、bot / language-learning-audio の
                          コミット、transcript・script・生成前 learner.json の sha256、回答、メモ）。
                          電源断で途中で切れた行があっても、読めなくなるのはその行だけ
lesson_manifests/lesson-012/
  manifest.json           生成日時、コミット、各ファイルの sha256、生成に使った引数、
                          旅程のプロフィールを使ったならその sha256（中身は残さない）
  lesson-012.plan.json / .script.json / .transcript.md
  learner.before.json     生成前の learner.json（選ばれ方を後から再現するため）
```

記録は生成したときのまま変えない（同じ番号をもう一度生成したら `lesson-012.2` を別に作る）。
この機能より前に生成したレッスンには記録がないので、フィードバックの対象外。

### フィードバックを非公開のリポジトリへ（`src/feedback_sync.py`）

手でエクスポートしなくても、フィードバックが届くようにする。送信・解説の依頼・レッスンの記録のたびに（10 秒待ってから）、
変わった分だけを `FEEDBACK_SYNC_REPO` に 1 コミットで送る（GitHub の API。機械に clone は要らない）。起動時にも、前回までに
送れなかった分を送る。

```text
learner-1a2b3c4d/lesson-045/   名前の代わりに仮名（名前と、機械にだけある塩 .feedback_sync_salt の HMAC）
  feedback.jsonl               その記録へのフィードバック（名前の欄を除く）
  support_requests.jsonl       解説の依頼（名前の欄を除く）
  manifest.json, ….plan.json, ….transcript.md, learner.before.json, …
                               記録一式（レッスンの再現用）。FEEDBACK_SYNC_FULL の人だけ
```

- ほかの学習者はメモとフォームの回答（と解説の依頼）だけ。`FEEDBACK_SYNC_OTHERS = False` で送らない。
  送ることは、その人に伝えておく
- サーバーのパス（`LESSON_ROOT`、bot のディレクトリ）は、どのファイルでも `<root>` / `<bot>` に置き換える。
  旅程のプロフィールは記録に入らない（`trip_sha256` だけ）。メモは書いたまま送るので、旅程の中身はメモに書かない
- 送れなかったとき（ネットワーク、API）は警告を 1 行ログに出すだけで、次の同期が送り直す（何を送ったかは
  `<LESSON_ROOT>/.feedback_sync.json` に、フォルダーごとの digest で残す）
- 記録のファイルは、変わったものだけを、bot の応答を止めないスレッドで読む（レッスン 54: 全記録を毎回読み直していて、
  その間 bot が数十秒応答せず、「送信」が 5 回記録された）。同じ記録への同じ回答が何行もあれば、送るのは 1 行
- token は封じた secrets の `FEEDBACK_SYNC_TOKEN`（下の「音声合成の鍵を SSH なしで渡す」と同じ手順）。レッスン生成の
  サブプロセスには渡さない。`/version` が「feedback-sync ✓」になる

設定:

1. GitHub に非公開のリポジトリを作る（README だけでよい。空のリポジトリには送れない）
2. fine-grained personal access token を作る: Repository access は **そのリポジトリだけ**、Permissions は
   **Contents: Read and write** だけ（Metadata: Read は自動で付く）。期限は 1 年など
3. bot のリポジトリの secrets に `FEEDBACK_SYNC_TOKEN` として入れ、「Seal secrets」を実行して PR をマージする
   （`AZURE_SPEECH_KEY` / `AZURE_SPEECH_REGION` も一緒に封じ直されるので、そのまま置いておく）
4. `config/config.py` に追記する

   ```python
   FEEDBACK_SYNC_REPO = "Keno42/lla-feedback"
   FEEDBACK_SYNC_FULL = ["yuki"]       # 記録一式も送る学習者名（LESSON_USERS の値）
   FEEDBACK_SYNC_OTHERS = True         # ほかの人のメモとフォームの回答も送る
   ```

5. 次の自動更新と再起動で動き出す（`/version` で feedback-sync ✓ を確かめる）

token を変えるときは 2〜3 をやり直す。

### 週のレポート（/lesson-week）

信号を一画面に並べる。判断（残す・戻す・待つ）は、直近に入れた変更の予測と突き合わせて人が行う
（language-learning-audio の `docs/LEARNING-DESIGN.md` §1「週のたびに」、`src/weekly.py`）。
`/lesson-week [days]`（既定 7 日、最大 60 日）。本人にだけ見える。新しい記録は作らず、すでにある
データを読むだけ:

- **量と長さ**: レッスンごとの新出の数（ペースと並べて）と長さ
- **新出の翌日の確認**: 言えた・迷った・言えなかった・次の振り返り待ち（直前のレッスン）・確認の記録なし
  （古いレッスンで答えが記録されていないもの。音声レッスン側では「言えた」扱い）と、言えなかった・迷った表現
- **言えなかった率**: 1〜2語と3語以上の表現（表現がレッスンの記録に残っている新出だけの目安で、
  数が少ない。3語以上が失敗しやすいかを見る）
- **フィードバック**: 件数、負荷、気になった点、メモ
- **振り返りの所要時間**: `/lesson` の振り返り（問い・場面カード・読みカード）を、1 つ見せてから答えるまで
  の秒数で自動で測る（`review_log.jsonl`、件数と秒だけで、聞かれた中身は入れない）。1 つにつき 2 分を超えた
  分は席を外したとみなして 2 分に切り、その件数も出す。1 回の平均・最長、問い・場面・読みの 1 つあたりの秒、
  途中で終えた回数。「振り返りが長すぎないか」を感覚でなく数字で見る
- **レッスンの中身**（レッスンの記録があるもの、直近 4 回まで）: 練習時間の内訳（単発の想起・相手の言葉が
  あるやり取り・混合復習・新しい文づくり・導入）、復習の項目で 3 回以上出たもの、新出がいちばん長く
  触れられなかった時間（導入後の空白）。「よく知っている表現が何度も出ていないか」「新出が閉じの想起まで
  何分も放っておかれていないか」を、レッスンを実際に聞いた感想と照らして確かめる
- **生成に使った版と引数**: language-learning-audio のコミットと `--auto` などの引数が変わったレッスン
  （どの変更の後で数字が動いたかを見るため。パスは出さない）
- 続けて、場面カードの準備状況（別のメッセージ）

「迷った」はこの学習者はほぼ使わない（すぐ言い切って当たるか外れるか）ので、数字は言えた・言えなかったを
中心に見る。

### サーバーでの初回セットアップ

1. submodule を取得し、依存を入れる

   ```sh
   git submodule update --init
   .venv/bin/pip install -r requirements.txt   # bot を動かしている venv に入れる（edge-tts が増えた）
   which ffmpeg                                 # mp3 化と再圧縮に必要
   ```

   レッスン生成は bot を動かしている Python（`sys.executable`）で実行されるので、
   edge-tts は必ずその venv に入れる。システムの `pip` は Debian / Raspberry Pi OS では
   `externally-managed-environment` で拒否される。venv がまだなければ
   `python3 -m venv .venv` で作り、bot を `.venv/bin/python -m src.bot` で起動する。

   `update_and_restart.sh` にも `git submodule update --init` と
   `.venv/bin/pip install -r requirements.txt` を足しておく（pull で submodule の指す
   コミットが変わったときに追従するため）。

2. `config/config.py` に追記する（`LESSON_ROOT` と `LESSON_USERS` がなければ `/lesson` は無効）

   ```python
   LESSON_ROOT = "/srv/lessons"          # 永続ディレクトリ。<LESSON_ROOT>/<名前>/learner.json
   LESSON_USERS = {123456789012345678: "yuki"}  # Discord ユーザー ID → 学習者名（この人だけ使える）
   LESSON_CHANNEL_ID = 0                 # 0 ならどのチャンネルでも。指定するとそこでだけ
   LESSON_GUILD_ID = 0                   # サーバー ID を入れるとコマンドがすぐ出る（0 だとグローバル同期で反映に時間がかかる）
   LESSON_CURRICULUM = "curricula/is-en" # 以下はパスも含め submodule からの相対
   LESSON_KNOWN = "ja"
   LESSON_PROFILE = "profiles/edge-is-ja.toml"
   LESSON_MINUTES = 30
   LESSON_EXTRA_ARGS = []                # 例: ["--auto"]
   LESSON_KEEP_CACHE = False             # True で TTS キャッシュを <LESSON_ROOT>/tts-cache に残し、全員で共有する。同じ文が何度も出るので 2 回目以降・2 人目以降の生成がずっと速くなる（Raspberry Pi では True 推奨）
   LESSON_TIMEOUT_MIN = 60               # 生成がこれ以上かかったら止めてエラーにする
   LESSON_UPLOAD_LIMIT_MB = 20
   LESSON_REVIEW_LIMIT = 20              # 1 回の振り返りの最大問数（出せなかった分は次回へ）。0 なら期限の来ている問いすべて
   LESSON_SCENE_CARDS = 3                # 振り返りの場面カードの枚数（その分問いを減らす）。0 で出さない
   LESSON_READING_CARDS = 3              # 振り返りの最後の読みカードの枚数（その分問いを減らす）。0 で出さない
   LESSON_READINESS_DAYS = 7             # 場面ごとの準備状況をレッスンの投稿に添える間隔。0 で添えない
   LESSON_DEFAULT_MINUTES = 5            # 新しい人の既定（/lesson-configure で変えられる）。5 / 10 / 15 / 30
   LESSON_DEFAULT_NEW_LIST = "before"    # "before"（レッスンと一緒に出す）| "after"（フィードバックの後に出す）
   LESSON_DEFAULT_ORDER = "new-first"    # "new-first"（新出を先に）| "spread"（混ぜる）。new-first は language-learning-audio #243 以降が必要
   LESSON_READING_OWN_PLACES = True      # 旅程の設定の地名も読みカードにする（trip.toml の地名を見せたくないなら False）
   ```

3. `LESSON_ROOT` を作って bot の実行ユーザーに書き込み権限を付け、`learner.json` を
   バックアップ対象にする

4. これまで PC で生成していたなら、`out/<名前>/learner.json` を
   `<LESSON_ROOT>/<名前>/learner.json` にコピーすると続きから始まる
   （振り返りキューは空から始まる）

5. Discord の Developer Portal: bot を `applications.commands` スコープ付きで招待し直す
   （まだなら）。レッスン用チャンネルでファイル添付の権限があることを確認する

### /version

いつ起動し、どのコミットで動いているかを本人にだけ表示する（`src/version.py`）。自動更新が
効いたかの確認用。

```
起動: 2026-09-29 02:41:30 +0900（稼働 2時間15分）
**bot** `0afcac7`（2026-09-28 17:03）Bump language-learning-audio to #126: …
**language-learning-audio** `b429c96`（2026-09-29 02:37）#29 «Ég á …» family: … (#127)
```

- 値は起動時に一度だけ読む。pull しても再起動するまでは、ディスク上ではなく今動いている版を答える
- language-learning-audio は submodule が実際に指しているコミット（`git submodule update`
  を忘れていると、bot のコミットが新しくてもこちらは古いまま、と分かる）
- 日時はサーバーのローカル時刻。git で読めないときは「不明」
- `/lesson` と同じく `LESSON_ROOT` / `LESSON_USERS` があるときだけ登録される
- 封じた secrets（下）が開けたかを「secrets: azure ✓ / feedback-sync –」のように示す（値は出さない）

### 音声合成の鍵を SSH なしで渡す（Azure Speech, #119）

edge-tts の無料の窓口が断る（403）と、レッスンは Azure Speech の公式 API（同じ声）に切り替わる（language-learning-audio
#299: 同梱の `profiles/edge-*.toml` の `fallback = "azure"`）。その鍵は、bot の機械に入らずにリポジトリの secrets から渡せる:
CI で bot の公開鍵宛てに封じ（libsodium の sealed box）、`main` を通して届け、bot の機械だけが開ける。

1. bot が起動時に鍵対を作る（`LESSON_ROOT` の下の `.bot_secret_key`、mode 600。秘密鍵は機械の外に出ない。PyNaCl が要るので
   `update_and_restart.sh` が `pip install -r requirements.txt` していること）
2. Discord で `/bot-public-key`（登録したユーザーにだけ見える）→ 公開鍵をリポジトリの**変数** `BOT_PUBLIC_KEY` に入れる
3. リポジトリの **secrets** に `AZURE_SPEECH_KEY` と `AZURE_SPEECH_REGION` を入れる。Settings → Actions → General →
   「Allow GitHub Actions to create and approve pull requests」を有効にする
4. Actions タブから「Seal secrets」を実行し、開いた PR（`sealed/secrets.sealed` だけ）をマージする
5. 次の自動更新と再起動で bot が開き、値はメモリにだけ置く。レッスン生成のサブプロセスの環境と、読みカードの 🔊 にだけ使う
   （`os.environ`・ログ・Discord には出さない）。`/version` が「secrets: azure ✓」になる

鍵を変えるときは `.bot_secret_key` を消して再起動し、新しい公開鍵で 2〜4 をやり直す。封じたファイルはリポジトリにあっても
bot の機械でしか開けない。

### language-learning-audio を更新する

submodule は特定のコミットを指す。新しい版を使うときは:

```sh
git submodule update --remote external/language-learning-audio
git add external/language-learning-audio && git commit -m "Bump language-learning-audio"
```

### テスト

```sh
python -m unittest discover -s tests -t .
```

submodule が取得済みなら、stub 音声で 生成 → 投稿 → 振り返り → report → 次の生成 まで通す。
