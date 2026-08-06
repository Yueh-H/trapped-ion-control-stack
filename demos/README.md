# Demos

每個 demo 都是**同一個 platform 的不同用法**，不是各自獨立的小程式。
這是刻意的：demo 各自為政的話，就看不出模組邊界是否真的成立。

完整規格見 [`../demos.yaml`](../demos.yaml)（SSOT）與
[`../docs/DEMO_CATALOG.md`](../docs/DEMO_CATALOG.md)。

## 已實作

| ID | 指令 | 展示 |
|---|---|---|
| D1 | `python demos/d01_live_point/run.py` | live point 的身分綁定、四種故障注入、取消後的 partial 證據 |
| D2 | `python demos/d02_software_sim/run.py` | 確定性重播、三層防護、模擬值拒絕污染校正基準 |

網頁版的 D1：

```bash
python -m tisl.cli serve      # 然後開 http://127.0.0.1:8420
```

## 共通規則

1. 每個 demo 必須**可執行**——只有 screenshot 的說服力接近零。
2. 每個 demo 必須有 **failure injection**——只展示 happy path 等於沒展示可靠性。
3. 每個 demo 產生的證據包必須標 **claim level**。
4. demo **不得定義新契約**（由 `tests/architecture/test_dependency_rules.py::test_a4_*` 強制）。

## 其餘 10 個

D3–D12 已完成規格設計但尚未實作，狀態見
[`../docs/IMPLEMENTATION_ROADMAP.md`](../docs/IMPLEMENTATION_ROADMAP.md)。
沒有實作就標 planned，不會在 README 上寫成已完成。
