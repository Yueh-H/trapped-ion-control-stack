# Evidence gallery

每一種證據等級長什麼樣、能證明什麼、**不能**證明什麼。

> ⚠️ **這個目錄裡的所有資料都是合成的。**
> 它們展示的是**機制**（hash 綁定、來源凍結、容差檢查、claim boundary 隨 artifact 走），
> 不是任何真實裝置的量測值。機制為真、資料為假，而這個區分本身就是重點。

## 為什麼合成資料仍然值得看

因為工程能力的展示不在「我有漂亮的數據」，而在
**「我能不能設計出一套讓別人可以重新檢查我結論的機制」**。

資料是誰的不重要；驗收邏輯、hash 鏈、失敗時的行為，才是可以被評估的東西。

## 證據等級

| Level | 這一級能證明 | **不能**證明 |
|---|---|---|
| `unit_tested` | 該行為的斷言成立 | 整個系統跑起來的樣子 |
| `integration_tested` | 跨模組的協作正確 | 硬體行為、即時時序 |
| `software_simulated` | 編排、分析、失敗路徑 | 硬體行為、真實統計、物理參數真值 |
| `photon_simulated` | 真實計數的完整資料流 | 離子物理（沒有離子） |
| `electrically_verified` | 真實電訊號的時序與包絡 | 絕對 RF 相位、光譜純度、光耦合、離子態 fidelity |
| `physical_ion_verified` | 物理正確性 | —（唯一裁決場） |

## 目前的狀態

**本 repo 已公開的 `physical_ion_verified` 證據數 = 0。**

這套控制棧在實驗室透過私有 adapter 用於真離子實驗，但那些原始證據不在本 repo 公開，
所以這裡不標這一級。任何 gate 或 state fidelity 的宣稱都需要這一級的已公開證據；
另外，把 `electrically_verified` 當成 fidelity 是一整類真實發生過的誤讀。

## 證據包長什麼樣

由 demo 產生的證據包在 `runs/` 下（gitignored，跑一次 demo 就會有）。
結構定義見 [`../docs/EVIDENCE_MODEL.md`](../docs/EVIDENCE_MODEL.md) §4。

必填欄位裡最重要的是 `does_not_prove`：**它不得為空**，
而且由 lane 的能力等級推導而來，不是讓呼叫端自由填寫的——
讓每個人自己想「我這次不能證明什麼」，結果必然是有人填空字串。

```bash
python -m tisl.cli run --seed 20260806 --out evidence/runs
python -m tisl.cli trace evidence/runs/<run-id>.json     # 十環節溯源
python -m tisl.cli replay evidence/runs/<run-id>.json    # 逐 byte 重播比對
```
