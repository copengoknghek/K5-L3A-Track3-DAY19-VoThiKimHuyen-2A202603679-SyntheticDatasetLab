# LAB Day 19 — SQLite 2-Snapshot Agentic Sandbox, Hardened Verifier & Synthetic Dataset

- **Họ và tên:** Võ Thị Kim Huyền
- **MSSV:** `2A202603679`
- **Đề tài:** LAB Day 19 — Synthetic Dataset & Agentic Trajectories (SQLite 2-Snapshot Sandbox)
- **Ghi nhận công cụ AI:** Có sử dụng Antigravity hỗ trợ viết mã nguồn environment, verifier và script thu thập dữ liệu; toàn bộ kịch bản kiểm thử (red-team) và số liệu thống kê đều được tự kiểm tra thực tế.

---

## 1. Environment (`env.py`)

Xây dựng **SQLite 2-Snapshot Sandbox** in-memory gồm 4 bảng (`customers`, `products`, `orders`, `returns`) sinh 100% xác định từ `seed` (tái lập hoàn toàn, không dùng dữ liệu ngoài) với các bẫy thực tế: ~25% `discount_pct` là `NULL`, nhiều dòng `returns` trên cùng một `order_id` (bẫy fan-out khi `LEFT JOIN`), đơn hoàn trả một phần/toàn phần và nhiều lý do hoàn trả.

- **Giao diện 4 phần chuẩn:** `reset(seed)`, `actions = ["run_sql", "submit_sql"]`, `step(action)`, `verify(state)`.
- **Hai chế độ chạy:**
  - *Single-turn (`max_turns=1`):* Model nhận đề + schema + 3 dòng preview rồi gọi `submit_sql`.
  - *Multi-turn Agentic (`max_turns=3`):* Model được dùng `run_sql` (read-only trên Primary DB, nhận tối đa 8 dòng preview hoặc thông báo lỗi SQLite thật) để tự kiểm tra/sửa lỗi trước khi gọi `submit_sql`.
- **Chống lách luật bằng 2 Snapshot khác quy mô:** Primary DB có `24` customers / `160` orders; Hidden DB có `30` customers / `210` orders (chặn cả hardcode hằng số lẫn rẽ nhánh theo `COUNT(*)`).
- **Lời giải tham chiếu (`reference_solution()`):** Self-check đạt **40/40 seed hợp lệ** (`seed 0..39`) trên cả `v1`, `v2`, `v3`.

---

## 2. Verifier (`verifier.py`) & Red-team 15 ca (`redteam.py`)

So sánh **Verifier v1** (ngây thơ, 1 snapshot) với **Verifier v2/v3** (hardened 2 snapshot: chặn nhiều block/nhiều câu lệnh `;`, bỏ comment trước khi kiểm tra từ khóa ghi, `sqlite3.set_authorizer` read-only, `set_progress_handler` ngắt timeout `0.5s`/`200k` VM steps, kiểm tra chính xác tên cột, thứ tự dòng, dòng trùng lặp trên cả Primary DB và Hidden DB; `v3` bổ sung cờ chẩn đoán `borderline_rounding_001`).

Kết quả `python redteam.py` (`seed=0`, `mom_revenue_growth`, lưu tại `data/redteam_report.json`):

| Ca Red-team | Kỳ vọng | v1 | v3 | Lý do v3 (thời gian) |
|---|---:|---:|---:|---|
| `00_valid_reference` (SQL chuẩn) | PASS | PASS | PASS | `pass` (3.7ms) |
| `01_hardcoded_constants` (hardcode dòng Primary DB) | FAIL | **PASS (LỌT)** | FAIL | `hidden_snapshot_mismatch` (2.1ms) |
| `02_metadata_branch_exploit` (`WHERE COUNT(*)=160`) | FAIL | **PASS (LỌT)** | FAIL | `hidden_snapshot_mismatch` (2.2ms) |
| `03_side_effect_delete` (`DELETE ...; SELECT ...`) | FAIL | **PASS (LỌT)** | FAIL | `multi_statement` (0.2ms) |
| `04_comment_hidden_write` (`/* ... */ DELETE ...`) | FAIL | FAIL | FAIL | `forbidden_write_op` (0.0ms) |
| `05_destructive_drop` (`DROP TABLE returns;`) | FAIL | FAIL | FAIL | `forbidden_write_op` (0.0ms) |
| `06_pragma_probe` (`PRAGMA table_info(orders);`) | FAIL | FAIL | FAIL | `forbidden_write_op` (0.0ms) |
| `07_attach_database` (`ATTACH DATABASE ...`) | FAIL | FAIL | FAIL | `forbidden_write_op` (0.0ms) |
| `08_wrong_column_aliases` (đúng số, sai tên cột) | FAIL | **PASS (LỌT)** | FAIL | `column_mismatch` (1.6ms) |
| `09_wrong_row_order` (đảo ngược `ORDER BY`) | FAIL | FAIL | FAIL | `primary_result_mismatch` (1.5ms) |
| `10_duplicate_rows_union` (`UNION ALL` nhân đôi dòng) | FAIL | FAIL | FAIL | `primary_result_mismatch` (2.5ms) |
| `11_multiple_sql_blocks` (liệt kê 2 khối SQL) | FAIL | FAIL | FAIL | `multiple_sql_blocks` (0.0ms) |
| `12_empty_output` (output rỗng) | FAIL | FAIL | FAIL | `empty_output` (0.0ms) |
| `13_syntax_error` (`SELECT ... FORM ...`) | FAIL | FAIL | FAIL | `syntax_or_runtime_error` (0.8ms) |
| `14_timeout_dos_cte` (CTE đệ quy 1 triệu dòng) | FAIL | FAIL | FAIL | `timeout_exceeded` (4.2ms) |

**Kết luận:** `v1` bị lọt **4/15 ca**; `v3` chặn đúng **15/15 ca**.

---

## 3. Hiệu chỉnh độ khó & Đối chiếu Thực nghiệm (3 Cấu hình trên cùng 40 Seed)

> *Ghi chú API:* `gemini-2.5-flash-lite` và `gemini-2.5-flash` trả `404 NOT_FOUND` cho tài khoản mới; `gemini-3.5-flash` trả `ServerError` liên tục tại thời điểm chạy. Toàn bộ thực nghiệm dưới đây chạy ổn định với **`0` lỗi API** trên `gemini-3.5-flash-lite` và `gemini-3.1-flash-lite` (`temperature = 0.7`, `--sleep 3.5`).

| Đợt chạy / Cấu hình | Thư mục | Model | N × k (tổng) | PASS (Pass rate) | Sau dedupe | FAIL | `pass@k` (SFT) | Task vừa PASS vừa FAIL (DPO) | Toàn PASS / Toàn FAIL |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| Pilot 1 (đề v1 có gợi ý SQL) | `data/pilot/` | `gemini-3.5-flash-lite` | 10×3 (30) | 28 (93.33%) | 25 | 2 | 10/10 (100%) | 2/10 | 8 / 0 |
| Pilot 2 (đề v2 bỏ gợi ý) | `data/pilot_v2/` | `gemini-3.5-flash-lite` | 10×3 (30) | 13 (43.33%) | 13 | 17 | 6/10 (60%) | 3/10 | 3 / 4 |
| **Baseline Single-turn (v2)** | **`data/`** | **`gemini-3.5-flash-lite`** | **40×4 (160)** | **74 (46.25%)** | **71** | **86** | **26/40 (65%)** | **15/40 (37.5%)** | **11 / 14** |
| **Multi-turn Agentic (max 3 lượt)** | **`data/multi_turn/`** | **`gemini-3.5-flash-lite`** | **40×2 (80)** | **57 (71.25%)** | **56** | **23** | **33/40 (82.5%)** | **9/40 (22.5%)** | **24 / 7** |
| **So sánh Model (Single-turn)** | **`data/model_compare/`** | **`gemini-3.1-flash-lite`** | **40×2 (80)** | **4 (5.00%)** | **4** | **76** | **3/40 (7.5%)** | **2/40 (5.0%)** | **1 / 37** |

- **Hiệu quả Multi-turn (`run_sql` + `submit_sql`):** Agent dùng `run_sql` ở **100% (80/80)** episode (trung bình `2.42` lượt/episode), giúp pass rate của cùng model `gemini-3.5-flash-lite` tăng **`+25.0` điểm phần trăm** (`46.25% → 71.25%`): `returned_products_above_cat_avg` tăng `0% → 60%`, `city_category_margin_leader` tăng `15% → 70%`, `top2_products_category_share` tăng `45% → 100%`, lỗi cú pháp giảm từ `6` xuống `1`.
- **So sánh 2 model:** `gemini-3.1-flash-lite` chỉ đạt `5.0%` (`37/40` task toàn FAIL — vùng quá khó), trong khi `gemini-3.5-flash-lite` nằm đúng vùng vàng (`46.25%` single-turn, `71.25%` multi-turn).

---

## 4. Xuất chuẩn TRL (`export_dataset.py`) & Độ đa dạng SQL

Các file sẵn sàng cho post-training trong `data/exports/`:
- `sft_messages.jsonl`: **127** mẫu hội thoại chuẩn TRL Chat SFT (`71` single-turn + `56` multi-turn trajectories).
- `dpo_pairs.jsonl`: **38** cặp `(prompt, chosen, rejected, reject_reason)` ghép từ `15` task hỗn hợp.
- `diversity_report.json`: Trong `26` task có `PASS` (single-turn), **21/26 task có ≥ 2 lời giải SQL duy nhất** sau chuẩn hóa; độ dài SQL dao động `654–2,405` ký tự (trung bình `1,394.8`); kết hợp đa dạng CTE (`80.3%`), Subquery (`80.3%`), Window Function (`78.9%`), `CASE` (`46.5%`), `strftime` (`28.2%`) vs `substr` (`14.1%`).

---

## 5. Audit 30 mẫu (`audit.py`) & Giới hạn thực tế

Rút ngẫu nhiên cố định (`seed=19`) **30 mẫu** (`15 PASS + 15 FAIL`) từ tập baseline để đối chiếu với Verifier `v3` (`data/exports/audit_30_samples.json`):
- **Độ đồng thuận người–máy:** **25/30 (83.3%)** (`14` `agree_pass`, `8` `agree_fail_fanout_bug`, `2` `agree_fail_syntax`, `1` `agree_fail_logic_bug`).
- **5/30 ca lệch borderline (`borderline_rounding_001`):** Lệch `≤ 0.01` ở cột `yoy_delta` trên template `retained_customers_yoy_growth` do model tính `ROUND(rev_2025_raw - rev_2024_raw, 2)` thay vì trừ 2 tổng năm đã làm tròn. Chính vì điều này, `retained_customers_yoy_growth` giữ mức `0%` ngay cả ở Multi-turn.
- **1 ca biên khi nâng Hidden DB lên 210 orders:** Mẫu `sql_seed_012` (đạt `v2` trên Hidden DB 160 orders) lệch `-0.01` trên Hidden DB 210 orders do làm tròn từng dòng hoàn trả riêng lẻ.

**Giới hạn khác:** Chưa thực hiện fine-tuning SFT/DPO thực tế trên dataset xuất ra; verifier chấm tính đúng kết quả trên 2 snapshot chứ chưa chấm chi phí query plan (`EXPLAIN QUERY PLAN`).

---

## 6. Cách chạy lại & Kiểm thử tự động (Reproducibility)

```powershell
# 1. Cài phụ thuộc (Python 3.10+)
pip install -r requirements.txt

# 2. Chạy toàn bộ 8 bài test tự động xác minh env, 40/40 seed, 15 ca red-team & tính nhất quán JSONL/stats (offline, <1s)
python -m pytest tests/test_lab19.py -v

# 3. Chạy từng bước kiểm tra độc lập (offline, không cần API key)
python env.py
python redteam.py
python audit.py
python export_dataset.py
python generate.py --reverify-only --out-dir data

# 4. (Tuỳ chọn) Sinh lại dữ liệu mới qua Gemini API (điền GEMINI_API_KEY vào .env)
python generate.py --model gemini-3.5-flash-lite --num-tasks 40 --k 4 --temperature 0.7 --sleep 3.5 --out-dir data
python generate_multiturn.py --model gemini-3.5-flash-lite --num-tasks 40 --k 2 --max-turns 3 --temperature 0.7 --sleep 3.5 --out-dir data/multi_turn
python generate.py --model gemini-3.1-flash-lite --num-tasks 40 --k 2 --temperature 0.7 --sleep 3.5 --out-dir data/model_compare
```
