# Team

LAB 19 · Dataset từ environment của bạn. Nhóm 1–3 người · 105 phút trong buổi · nộp 12:45–13:00.

Hai phần: **environment** (task + verifier) và **dataset** (sinh → chấm → lọc). Nộp ba thứ: code, dataset, README một trang. Cách chấm: [RUBRIC.md](RUBRIC.md).

## Thông tin nhóm

- Tên nhóm: `VoThiKimHuyen`
- Lớp: `Track 3A`
- Nơi nộp (repo, notebook hoặc thư mục; hình thức tự do, miễn người khác mở ra và hiểu được): `https://github.com/copengoknghek/K5-L3A-Track3-DAY19-VoThiKimHuyen-2A202603679-SyntheticDatasetLab`
- Task nhóm chọn: SQLite 2-Snapshot Agentic Sandbox — 8 dạng truy vấn phân tích thương mại điện tử sinh 100% từ `seed` (có bẫy `NULL`, fan-out nhiều dòng `returns`, hoàn trả một phần/toàn phần), hỗ trợ cả Single-turn và Multi-turn (`run_sql` + `submit_sql`), chấm bằng Verifier đọc-only trên 2 snapshot DB khác quy mô.

## Thành viên

| STT | Họ và tên | MSSV | Vai |
| --: | --------- | ---- | --- |
|   1 | Võ Thị Kim Huyền | 2A202603679 | Toàn bộ: Environment, Verifier & Red-team, Sinh/Lọc Dataset, Multi-turn, So sánh Model, Audit & README (làm cá nhân) |

## Cá nhân

## VoThiKimHuyen-2A202603679

### Phần việc phụ trách

Phụ trách toàn bộ cả **Phần 1 (Environment, Verifier & Red-team)** và **Phần 2 (Sinh, chấm, lọc dataset, đối chiếu thực nghiệm & viết README)**:
- Phần 1: `env.py`, `verifier.py`, `redteam.py`
- Phần 2 & kiểm thử: `generate.py`, `generate_multiturn.py`, `audit.py`, `export_dataset.py`, `tests/test_lab19.py`, `README.md`, và toàn bộ dữ liệu trong `data/`.

### Đóng góp cụ thể

- **Environment (`env.py`):** Dựng sandbox SQLite in-memory 4 bảng (`customers`, `products`, `orders`, `returns`) sinh xác định từ `seed` (`reset(seed)`, `actions = ["run_sql", "submit_sql"]`, `step(action)`, `verify(state)`). Self-check `reference_solution()` đạt **40/40 seed hợp lệ** (`seed 0..39`) trên cả Primary DB (`160` orders) và Hidden DB (`210` orders).
- **Verifier (`verifier.py`) & Red-team (`redteam.py`):** Xây dựng Verifier `v1` (ngây thơ, 1 snapshot) đối chiếu với `v2`/`v3` (hardened 2 snapshot: chặn nhiều block/nhiều câu lệnh `;`, bỏ comment trước khi lọc từ khóa ghi, `sqlite3.set_authorizer` read-only, `set_progress_handler` ngắt timeout `0.5s`/`200k` bước, kiểm tra chính xác tên cột, thứ tự dòng và đối chiếu kết quả trên cả Primary DB lẫn Hidden DB). Chạy 15 ca red-team: `v1` bị lọt **4/15 ca** (`hardcoded_constants`, `metadata_branch_exploit` rẽ nhánh `COUNT(*)=160`, `side_effect_delete`, `wrong_column_aliases`); `v3` chặn đúng **15/15 ca** (bao gồm `comment_hidden_write`, `pragma_probe`, `attach_database`, `wrong_row_order`, `duplicate_rows_union`, `timeout_dos_cte` ngắt sau `4.2ms`).
- **Dataset & Đối chiếu thực nghiệm (`data/`):**
  - Hiệu chỉnh độ khó: Pilot 1 (`data/pilot/`, đề có gợi ý SQL) đạt `28/30` (**93.33%**) → nâng cấp đề v2 bỏ gợi ý kỹ thuật SQL → Pilot 2 (`data/pilot_v2/`) về vùng vàng `13/30` (**43.33%**).
  - **Baseline Single-turn (`data/`, `gemini-3.5-flash-lite`, `40×4 = 160` lượt, `0` lỗi API):** **74 PASS (46.25%)**, giữ **71** mẫu duy nhất sau dedupe (`3` mẫu trùng bị loại), lưu **86** mẫu FAIL kèm lý do (`80` `primary_result_mismatch`, `6` `syntax_or_runtime_error`); `26/40` task có ≥1 PASS (`pass@4 = 65%`), `15/40` task vừa có PASS vừa có FAIL.
  - **Multi-turn Agentic (`data/multi_turn/`, `gemini-3.5-flash-lite`, `40×2 = 80` episode, `max_turns=3`, `0` lỗi API):** Agent dùng `run_sql` ở `100%` episode (trung bình `2.42` lượt), pass rate tăng lên **57/80 (71.25%, +25.0%)**, giữ **56** trajectory sau dedupe, lưu **23** FAIL.
  - **So sánh Model (`data/model_compare/`, `gemini-3.1-flash-lite`, `40×2 = 80` lượt, `0` lỗi API):** `4/80` (**5.00%**, `37/40` task toàn FAIL).
  - **Audit 30 mẫu (`audit.py`) & Xuất chuẩn TRL (`export_dataset.py`):** Độ đồng thuận người–máy `25/30` (**83.3%**), phát hiện rõ `5` ca lệch borderline `≤ 0.01` do thứ tự làm tròn; xuất `127` hội thoại SFT (`data/exports/sft_messages.jsonl`) và `38` cặp DPO (`data/exports/dpo_pairs.jsonl`).
- **Ghi nhận công cụ AI:** Có sử dụng Antigravity hỗ trợ viết mã nguồn environment, verifier và script thu thập dữ liệu; toàn bộ kịch bản kiểm thử (red-team) và số liệu thống kê đều được tự kiểm tra thực tế (đã ghi rõ trong `README.md`).

### Bằng chứng

- **Mã nguồn & dữ liệu:** `env.py`, `verifier.py`, `redteam.py`, `generate.py`, `generate_multiturn.py`, `audit.py`, `export_dataset.py`, `tests/test_lab19.py`, `README.md`, `data/stats.json`, `data/redteam_report.json`, `data/multi_turn/stats.json`, `data/model_compare/stats.json`, `data/exports/audit_30_samples.json`, `data/exports/diversity_report.json`.
- **Lệnh chạy lại & xác minh offline (không cần API key):**
  ```powershell
  python -m pytest -v                          # 8 passed (~1s): kiểm tra 40/40 seed, 15 ca red-team, multi-turn & khớp số liệu JSONL/stats
  python redteam.py                            # đối chiếu trực tiếp Verifier v1 (lọt 4/15) vs v3 (đúng 15/15)
  python generate.py --reverify-only --out-dir data   # chấm lại toàn bộ 160 lượt gốc, tái lập đúng 74 PASS / 71 sau dedupe / 86 FAIL
  ```
- **Phần chưa chạy / giới hạn đã ghi nhận:** Chưa chạy fine-tuning (SFT/DPO) trên dataset xuất ra; verifier chưa chấm chi phí query plan; tại thời điểm thực nghiệm `gemini-2.5-flash-lite`/`gemini-2.5-flash` trả `404 NOT_FOUND` cho tài khoản mới và `gemini-3.5-flash` trả `ServerError` liên tục nên toàn bộ số liệu được đo thực tế trên `gemini-3.5-flash-lite` và `gemini-3.1-flash-lite`.

### Exit ticket

- **Một điều học được:** Chấm một câu SQL chỉ trên 1 snapshot hoặc chỉ kiểm tra kết quả thô dễ lọt exploit (`hardcode`, `COUNT(*)=160`) hoặc đánh rớt các ca làm tròn biên (`0.01`); kết hợp 2 snapshot khác quy mô, cơ chế chặn ghi/timeout, multi-turn `run_sql` và audit thủ công giúp đánh giá sát thực tế hơn nhiều.
- **Một điều còn chưa chắc:** Cách xử lý cân bằng nhất cho sai lệch làm tròn trung gian `≤ 0.01` trên các truy vấn tổng hợp nhiều bước sao cho vừa chống được gian lận vừa không gây false-negative khi chấm tự động.
