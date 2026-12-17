# Codex 模型換代：6.2-sol／6.3-astra 的文字對照

核准：Miyago，2026-12-17（一次性 migration，migration_id `codex-models-6x`）。
理由：codex 模型換代。Astra 現在是最強模型，Sol 是日常主力，`sol-executor` 名稱只是歷史沿用，
實際綁 `gpt-6.3-astra`。舊文字停在 gpt-6 世代的分工，改成符合現況。
`max_lines`、`max_bytes`、required fragments 與 version gate 照舊（hosts/codex 升 3.13.6-beta）。
來源是 `prompts/hosts/codex/policy-addenda/` 與 `descriptions.md`，
由 `tools/render.py --host codex --write` 重產。

| 條款 | 舊 | 新 |
| --- | --- | --- |
| 日常實作 | `sol-executor`（Sol）接一般判斷與有界實作 | `executor`（gpt-6.2-sol）接，理由是成本與速度 |
| 深層邊界 | `executor`（Astra）只在深層架構或衝突證據 | `sol-executor`（gpt-6.3-astra，名稱歷史沿用）接 |
| 判斷與把關 | `verifier`、`plan-critic` 是 Sol | `verifier`、`plan-critic`、`security-*`、`researcher` 都是 gpt-6.3-astra |
| 機械工作 | Luna | 不變：`scout`、`applier`、`watcher` 與 root 仍是 gpt-6-luna |
| 升級路徑 | 先 `sol-executor`，深層才 `executor` | 先 `executor`，深層邊界才 `sol-executor` |
| 語意 | 無變動 | 核准、安全、release 與 fresh-verifier gate、advisory 上限都不變 |
| install prompt | 「Luna/Sol policy」 | 「Luna root policy」，required fragment 同步 |
