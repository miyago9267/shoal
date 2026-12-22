---
title: guard 改用「宣告直接做」，分類來源變為可選
status: approved
approved_by: Miyago (2026-10-12)
created: 2026-10-12
updated: 2026-12-22
---

<!-- markdownlint-disable MD025 -->

# guard 改用「宣告直接做」，分類來源變為可選

## Background

`delegation-default` 的 R1 與 G5 只在「本回合已被分類為實作工作」時才擋 main 改檔，
分類來自本機 dotfile 的 Jev（一個外部模型的分類器）。查證與實測（v3.1.0）：

- Jev 送出的 729 次中，門檻 0.8 時只有 19% 給出分類；沒有分類的回合 guard 不介入。
- 只靠 policy 文字時，小功能都由 main 自己做；被 guard 擋下一次後才派工。
- Jev 不屬於 shoal，換廠牌或換機器就沒有。

Miyago 2026-10-12：好的策略不分模型、不分廠牌；Jev 的分流要變成可選。

## Requirements (EARS)

- **M1（模式）**：guard 的 main 改檔規則由 `SHOAL_GUARD_R1` 決定：`declare`、
  `classified`、`off`。未設定時 claude 與 codex 用 `declare`，其他 host 維持現狀
  （不 deny）。`classified` 是 v3.1.0 的行為，保留給想用分類來源的人。
- **M2（declare 規則）**：While 模式是 `declare` 且 guard 為 enforce，when main
  session 呼叫改檔工具，或以 shell 寫檔（沿用 G5 的字面判斷），the guard shall
  deny，除非本回合符合下列任一條件：
  - 已派出可寫的 role；
  - 使用者的 prompt 含獨立的 `#direct`，或設定 `SHOAL_GUARD_DIRECT=1`；
  - main 已在本回合宣告直接做（M3）；
  - 目標路徑屬於既有的豁免路徑。
- **M3（宣告）**：宣告是一次 shell 呼叫，整個指令只有
  `: shoal-direct "<理由>"`（`:` 是 shell 內建的空指令；理由可用單引號、雙引號或
  不加引號，去掉空白後不得為空；不得與其他指令串接）。guard 記下本回合的宣告旗標，
  下一回合失效。guard 不判斷理由內容，只把理由（截短）寫進 log。
- **M4（訊息自帶出口）**：deny 訊息 shall 寫明三個出口：派出可寫的 role、執行宣告
  指令、請使用者加 `#direct`。沒有 policy 文字的 host 只靠這則訊息就能繼續。
- **M5（分類來源可選）**：分類檔（`<state>/shoal/guard/turns/<session>.json`，內容
  `{"turn_id", "role"}`）的格式列為公開契約，任何工具都可以寫入。在 `declare` 模式
  下它只能放寬：`role` 為 `parent_local` 時視同已宣告；其他值或沒有檔案都不影響
  規則。在 `classified` 模式下行為與 v3.1.0 相同。
- **M6（不變的部分）**：硬規則（leaf 不得派工、verify 類 role 不得改檔）、G4（main
  開背景 shell）、R2（檔案數提醒）、shadow 與 off 模式、fail-open，行為不變。
  subagent 不受 M2 影響。
- **M7（Codex）**：Codex 的 adapter shall 辨識 main session 的 shell 呼叫，使 M2 的
  shell 寫檔判斷與 M3 的宣告在 Codex 上生效；`#direct` 也在 Codex 的 prompt 事件
  生效。做不到的部分明列原因，該部分維持現狀。
- **M8（Claude bootstrap）**：bootstrap 加一句：要自己改檔，先執行宣告指令，而且只在
  符合直接做的條件時宣告。

### 修訂（2026-10-12，live gate 之後）

live gate 顯示 Claude 在小功能上每次都先宣告再自己做，宣告沒有讓 main 改成派工。
Miyago 2026-10-12 決定拿掉 main 自己給自己的出口。

- **M9（strict 模式）**：`SHOAL_GUARD_R1` 新增 `strict`，並成為 claude 與 codex 的
  預設。While 模式是 `strict` 且 guard 為 enforce，when main session 呼叫改檔工具
  或以 shell 寫檔，the guard shall deny，除非本回合已派出可寫的 role、使用者的
  prompt 含獨立的 `#direct`（或設定 `SHOAL_GUARD_DIRECT=1`），或目標屬於豁免路徑。
  宣告指令與分類檔在 `strict` 模式都不放行。`declare`、`classified`、`off` 保留為
  可選。
- **M10（訊息）**：`strict` 的 deny 訊息只列兩個出口：派出可寫的 role，或請使用者在
  prompt 加 `#direct`。
- **M11（派工要真的啟動）**：Where host 提供 role 已啟動的事件，the guard shall 以
  該事件而不是派工呼叫本身，作為「已派出可寫的 role」的依據；role 沒能啟動時不
  放行。沒有這種事件的 host 維持以派工呼叫為準，並在文件寫明這個限制。
- **M12（條款一致）**：Claude 的 bootstrap 與 policy 不再寫「main 可以自己做小改動」
  或宣告指令；改成：main 不自己改檔，改檔一律派可寫的 role，除非使用者以
  `#direct` 授權。讀檔、執行指令、診斷仍由 main 直接做。
- **D6**：`docs/DESIGN-INVARIANTS.md` 第 2 條改為：「派工不以數字門檻強制。改檔
  一律由可寫的 role 執行，除非使用者以 `#direct` 授權 main 直接改；互不相干的偵察
  與長指令預設派工。讀檔、診斷、整合與判斷由 main 直接做。」第 3 條的「未派工、
  未宣告就改檔（宣告或 `#direct` 可放行）」改為「未派工就改檔（`#direct` 可放行）」。

### 修訂（2026-11-19，guard log 之後）

2026-10-30 至 11-19 的 guard log 有 165 個回合被 R1 擋下 main 改檔；其中 160 次
main 補一行 `: shoal-direct` 後照樣自己改，只有 1 次改成派工。deny 沒有改變決定，
只多出一次來回。Miyago 2026-11-19 核准改成提醒加記錄。（本條沿用 M 的流水號，
編為 M13；M8 已是 bootstrap 條款。）

- **M13（advise 模式）**：`SHOAL_GUARD_R1` 新增 `advise`，並成為 claude 的預設
  （**預設已被 M14 取代**，2026-11-19 起 claude 預設 `strict`；`advise` 仍可手動選。
  codex 等其他 host 預設不變；`declare`、`strict` 仍可手動選）。While 模式是
  `advise`，when main session 在未宣告、未 `#direct`、未派工的回合呼叫改檔工具，
  the guard shall 放行，log 記 decision `advise`、rule `undeclared`，並在每回合
  最多提醒一次（沿用 `advised` 旗標與 `advise_output`；訊息提到可派 `applier` /
  `executor`，或用 `: shoal-direct` 宣告）。已宣告、`#direct`、已派工的行為不變；
  宣告指令在 `advise` 下照常記錄。shell 寫檔不判斷。main 未宣告的改檔不算 B2 的
  STOP change（與已宣告相同），不新增驗證關卡。

- **M14（claude 預設 strict）**：2026-11-19 起 claude 的 `SHOAL_GUARD_R1` 預設為
  `strict`（取代 M13 的 `advise` 預設；`advise`、`declare` 仍可用環境變數手動選）。
  While 模式是 `strict`，when main session 呼叫改檔工具或寫檔的 shell，the guard
  shall deny，除非使用者 prompt 帶 `#direct`、`SHOAL_GUARD_DIRECT=1`、本回合已派出並
  啟動可寫 role，或目標在豁免路徑；main 自己送出的 `: shoal-direct` 宣告不寫 state、
  不記 log、不放行。deny 訊息（`STRICT`，en／zh-TW）只列有效的出口：派 `applier` /
  `executor`，或請使用者加 `#direct`，不再提 `: shoal-direct`。Claude bootstrap 同步
  改成「main 只負責討論、規劃、整合與判斷，改檔與多步驟 shell 交給 applier / executor，
  有 `#direct` 才自己改」。理由是 `docs/specs/value-ablation/REPORT.md` 的實測：R1 deny
  時 main 有 160/165 次自己送 `: shoal-direct` 宣告後照改，只有 1 次改派工；R1 advise
  時 24 次 run 只派工 1 次。自我宣告的出口等於沒有出口，而 Miyago 要把 main 的注意力
  留給討論（2026-11-19 決定），所以拿掉出口。

- **M15（`small` 模式，選用）**：Miyago 2026-12-22 核准。`SHOAL_GUARD_R1=small` 只在 claude
  有效，其他 host 設這個值時用該 host 的預設；各 host 的預設都不變。While 模式是 `small`，
  規則與 `strict` 相同，另外多一個出口：when main 呼叫改檔工具，the guard shall 在以下條件
  全部成立時放行並記 rule `small`，任一不成立就 deny：
  1. 工具是 `Edit`，且不是 `replace_all`。`Write`、`MultiEdit`、`NotebookEdit` 與 shell
     寫檔不走這個出口。
  2. 目標（解開 symlink 後）是已存在、被 git 追蹤的一般檔案。查詢失敗或逾時視為不成立。
  3. 同一回合只有一個這樣的檔案。
  4. 同一回合累計不超過 20 行。每次 `Edit` 以 `old_string` 與 `new_string` 行數較大者計，
     在放行時累加；讀不到內容就 deny。
  5. 目標不是敏感檔：hook 與 guard 程式、agent 權限與設定檔、CI 設定、資料庫遷移、
     憑證與認證相關檔案。清單寫在 guard 的常數，並列在 `docs/guard.md`。

  放行的小改算 B2 的 change，回合結束前要有檢查，否則由既有的 STOP 規則擋下。
  deny 訊息（en／zh-TW）說明不成立的是哪一條，並列出派工與 `#direct` 兩個出口。
  `#direct`、`SHOAL_GUARD_DIRECT=1`、已派出可寫 role、豁免路徑與文字文件的行為不變。
  依據：近 14 天 79 次 `applier` 中有 27 次是單檔、只用 `Edit`、20 行以內。`declare` 的教訓是
  自我宣告沒有約束力，所以條件全部由 guard 從事件與檔案狀態判斷。

- **M16（shell 寫檔目標的判讀，所有模式）**：2026-11-24 至 12-22 對話紀錄裡的 27 次
  「目標未知」deny，全是 Python 寫檔，其中約 15 次目標是寫死在變數裡的 `.md`。
  1. When Python 寫檔的目標是變數，且該變數在整段指令裡的每一次綁定都是單一字串常值
     （含 `Path('...')`、`pathlib.Path('...')`），the guard shall 用那些常值當目標，
     多個就全部回報。只要有一次綁定不是常值（`sys.argv`、串接、f-string、迴圈變數、
     參數、`with ... as` 等），仍回報未知目標並照舊 deny。
     這點只用於 main；subagent（E1）的判讀與 3.15.5 相同。而且整段 Python 必須是「單純腳本」，否則
     一律回未知目標：整段指令只跑一次 Python（`-c` 或 heredoc）；綁定是第 0 欄的頂層陳述式（或該行以
     `;` 相接）且不在括號內；字串與註解外沒有 `def`、`lambda`、`class`、`exec`／`eval`、動態查改名稱
     的手段、`chdir`、子程序、續行符號或非 ASCII 字元；只 import 白名單內的標準模組；`open`／`Path`／
     `print` 沒有被重新定義或匯入成別名；方法 `.open(` 只能唯讀。
  2. When main 的 shell 指令寫入的每個目標都已知，且是文字文件（與 R1 的副檔名清單相同）
     或豁免路徑，the guard shall 放行並記 rule `text`，與 `Edit` 改文字文件一致，不算 change。

  Python 與 TypeScript mirror 的判讀結果相同。E1（verify 類 role）的行為不因第 2 點放寬。

## Decisions

- **D1**：用「宣告」而不是分類器決定擋不擋。原因：規則是確定性的，不需要任何
  模型；判斷仍由 main 做（不變式第 2 條），只是從默默決定變成留下紀錄的決定。
- **D2**：宣告用 shell 的空指令，不做 CLI。原因：不需要安裝任何東西，任何有 shell
  的 agent 都能用；guard 本來就看得到 shell 呼叫。
- **D3**：只有 claude 與 codex 預設啟用。原因：兩者的 guard 分得出 main 與
  subagent 且預設 enforce；Miyago 只訂閱這兩家，實測也只做這兩家。
- **D4**：`docs/DESIGN-INVARIANTS.md` 第 3 條改為：「hook 強制硬規則：leaf 不再派
  subagent、verifier 類 role 不改檔、main 以背景方式開 shell，以及 main 未派工、
  未宣告就改檔（宣告或 `#direct` 可放行）。這些規則不依賴任何分類器。含數字門檻的
  規則只提醒。」
- **D5**：Jev 留在 dotfile，當作可選的提示與 M5 的放寬來源；shoal 不再假設它存在。

## Slices

| # | 內容 | 驗收 |
|---|---|---|
| S1 | M1–M6：guard 與 TypeScript mirror、測試向量 | guard vectors（Python 與 TS 一致）、unittest 全過 |
| S2 | M7：Codex adapter 與 hook 註冊 | Codex payload 的向量；安裝後的 hooks 設定涵蓋 shell 工具 |
| S3 | M8、D4、文件、v3.2.0 | render 檢查、lock、文件連結 |
| S4 | live gate（Miyago 2026-10-12 同意，只跑 Claude 與 Codex，最多 8 次） | 見下 |

live gate 要回答的問題：

1. 沒有分類檔時，main 未宣告就改檔會被擋（Claude、Codex 各至少一次）。
2. 被擋之後 main 怎麼做：派工、宣告，還是卡住。記錄每次的選擇。
3. 小改動（一個錯字）與三檔小功能各跑，量「宣告率」：小改動宣告是合理的，
   小功能若每次都宣告，表示規則沒有改變行為。

## Non-goals

- 不移植 Claude 的派工條款到其他 host。
- 不刪除 `classified` 模式，不修改 dotfile 的 Jev 程式。
- 不啟用 grok、agy、opencode 的 deny。

## Risks

- main 每次都宣告了事，規則形同虛設。緩解：理由進 log 可稽核；live gate 量宣告率，
  結果寫進 PROGRESS，不好就回到本 spec 檢討。
- 宣告的字面判斷若太鬆，會被夾帶在其他指令裡。緩解：只認整個指令就是宣告的情況。
- Codex 的 shell 工具名稱與 payload 形狀要以實際 payload 為準；無法確認時該部分
  不啟用並寫明。
- Codex 平常是單一 agent 在做事，預設改成 `declare` 會讓它每回合多一次宣告。
