# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyễn Minh Đức · MSSV: 2A202603960 · Máy đo (CPU, số lõi, OS, Python): Intel(R) Core(TM) i7-10610U CPU @ 1.80GHz, 8 lõi, Linux 7.2.15-1-omarchy, Python 3.15.2

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT:
- Các SLI chính của dịch vụ gateway CSKH (`submission/slo.json`):
  1. **Availability (`success_rate`)**: tỷ lệ request trả về HTTP `200` thành công, SLO `≥ 0.99` (99%) trong cửa sổ 30 ngày.
  2. **TTFT (`ttft_ms.p95`)**: thời gian từ lúc client gửi request đến khi nhận token đầu tiên ở phân vị thứ 95, SLO `≤ 800 ms`.
  3. **Goodput / `good_rate`**: tỷ lệ request vừa thành công (`200`) vừa đạt `TTFT ≤ 800 ms`.
  4. **TPOT (`tpot_ms.p95`)**: thời gian trung bình sinh mỗi output token tiếp theo trong pha decode.
- **Lý do tách TTFT với TPOT**: Tổng độ trễ (E2E latency) phụ thuộc trực tiếp vào độ dài câu trả lời (`output_tokens`), nên câu trả lời dài tự nhiên có tổng thời gian lớn hơn dù hệ thống không chậm. Tách riêng TTFT và TPOT giúp đo đúng trải nghiệm người dùng (TTFT phản ánh độ nhạy ban đầu; TPOT phản ánh độ mượt khi chữ stream) và định vị đúng nút thắt cổ chai (TTFT tăng là nghẽn hàng đợi, retry, rate limit hoặc prefill; TPOT tăng là nghẽn decode slots trên provider).

**A2.** p95 TTFT tự tính và so với `results/baseline.json`:
- Theo `results/baseline.json` (137 requests, `success_rate = 1.0`, `meets_slo = true`): `ttft_ms.p50 = 124.3 ms`, `ttft_ms.p95 = 169.7 ms`, `tpot_ms.p95 = 8.41 ms`.
- Tự tính lại trực tiếp từ 137 bản ghi trong `results/baseline.requests.jsonl` (sắp xếp `ttft_ms` tăng dần và lấy phân vị 95%): `p50 = 124.3 ms`, `p95 = 169.7 ms` — khớp 100% với `results/baseline.json`.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút):
- Với SLO availability `99%` trong `30 ngày`, quỹ lỗi (error budget) cho phép là `1%` (`0.01`):
  - Quy ra phút: `30 * 24 * 60 * 0.01 = 432 phút`.
  - Quy ra số request lỗi ở mức tải `300 req/phút`: tổng request 30 ngày là `43,200 * 300 = 12,960,000 requests`, nên số request được phép lỗi là `12,960,000 * 0.01 = 129,600 requests`.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 153.4 ms / 1.0x | 0.0 / None / 1.0x | 0.8519 / 174.0 ms / 1.0x |
| + Retry (`backoff_delay`, `is_retryable`, `max_attempts=3`) | 1.0 / 207.8 ms / 1.29x | 0.0 / None / 3.0x | 0.8642 / 354.1 ms / 1.407x |
| + `CircuitBreaker` + `fallback-small` (`results/chaos.json`) | 1.0 / 207.2 ms / 1.29x | 1.0 / 165.4 ms / 1.261x | 0.8642 / 494.4 ms / 1.802x |

- Khi chỉ thêm retry, `errors` tăng `success_rate` từ `0.7681` lên `1.0`, nhưng ở `outage` mọi request đều thử lại 3 lần vào `main-large` đang sập khiến `amplification` vọt lên `3.0x`. Khi bổ sung `CircuitBreaker` (5 lỗi liên tiếp mở mạch trong 2s, half-open cho 1 probe) và `fallback-small`, `outage` đạt `success_rate = 1.0` (`p95 = 165.4 ms`) và `amplification` giảm xuống `1.261x`.

**B2.** Status được retry và lý do:
- Retry các mã `{429, 500, 502, 503, 504}` vì đây là lỗi tạm thời phía provider/rate-limit, có thể thành công khi thử lại sau khoảng chờ backoff + full jitter.
- Không retry các mã `4xx` khác (`400`, `401`, `403`, `404`...) vì đây là lỗi từ phía client/request (sai API key, sai payload, không có quyền); gửi lại y hệt sẽ luôn thất bại, chỉ làm tăng `amplification` và kéo dài latency vô ích.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:
- Ở kịch bản `ratelimit` (ITPM bị cắt còn 15k/key), việc retry và tôn trọng `retry-after` giúp cứu `success_rate` (tăng từ `0.8519` lên `0.8642`), nhưng thời gian chờ `retry-after` cộng thẳng vào TTFT, đẩy `p95 TTFT` từ `174.0 ms` lên `494.4 ms` và khiến một số request tuy `200` nhưng vượt 800 ms (`good_rate` giữ ở `0.8519`).
- Lựa chọn: Dùng exponential backoff với full jitter nhưng chặn trần `backoff_delay` dưới ngưỡng TTFT SLO (800 ms) để giữ độ trễ ổn định cho đa số request thay vì chờ quá lâu.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:
- Tổng capacity của provider là `~15 req/s`, trong khi `shop` bình thường chỉ gửi `5 req/s` còn `noisy` spam `30 req/s`.
- Chọn `tenant_rate_per_s = 9.0` (đủ rộng trên mức `5 req/s` để `shop` không bị nghẽn, đồng thời kìm `noisy` không chiếm hết capacity) và `tenant_burst = 9` (cho phép burst nhẹ tự nhiên nhưng ngăn `noisy` xả ồ ạt lúc đầu).

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:
- Trước khi sửa (`results/before/fairness.json`): `shop.good_rate = 0.1111`, `p95 TTFT = 9715.6 ms`; `noisy.good_rate = 0.0557`.
- Sau khi sửa (`results/fairness.json`): `shop.good_rate = 0.9444`, `p95 TTFT = 166.7 ms`; `noisy.good_rate = 0.2984`.
- Với SLO TTFT ≤ 800 ms, khi hệ thống đã đầy slot (`inflight >= max_inflight` hoặc `recent_p95_ttft_ms > 700` kèm `inflight > 4`), việc cho request mới xếp hàng chỉ làm hàng đợi phình to khiến cả request mới lẫn request đang chờ đều trượt SLO (> 800 ms). Trả `503` sớm (fail-fast) giúp bảo vệ goodput cho các request đã vào xử lý.

**C3.** Token bucket khi có nhiều replica và bản production:
- Khi triển khai nhiều replica gateway, `TokenBucket` lưu trong RAM của từng process sẽ nhân hạn mức lên theo số replica → bản production cần lưu state tập trung trên **Redis** và dùng **Lua script** để kiểm tra/trừ token nguyên tử (atomic).
- Ngoài ra, bản production phải giới hạn theo **số token (TPM/ITPM)** thay vì chỉ đếm request/s vì 1 prompt dài tốn compute gấp nhiều lần prompt ngắn.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered:
- Theo `results/ramp.csv` và `results/ramp_meta.json`: `max_goodput_rps = 15.33 req/s` (tại bậc `28 req/s`), `first_step_below_slo_rps = 8 req/s` (`good_rate = 0.9737 < 0.99`, tại `4 req/s` đạt `1.0`).
- Nhờ `TokenBucket` và `should_shed`, khi tải tăng vượt đầu gối lên `28 req/s`, goodput không bị sụp đổ mà vẫn duy trì ở **`15.33 req/s` (100% `max_goodput_rps`, vượt ngưỡng ≥ 80%, `p95 TTFT = 241.2 ms`)**.

**D2.** Kiểm Little's law:
- Từ `results/baseline.requests.jsonl`, thời gian phục vụ trung bình `total_ms = 382.93 ms` (`W ≈ 0.383 s`).
- Provider `main-large` có `L = 6` decode slots. Theo định luật Little (`L = λ · W`), thông lượng tối đa lý thuyết là `λ = L / W = 6 / 0.383 ≈ 15.67 req/s`, khớp sát với `max_goodput_rps = 15.33 req/s` đo được trong `results/ramp_meta.json`.

**D3.** Số replica cho 60 req/s và giả định:
- Lấy mức tải an toàn khoảng `12–15 req/s` mỗi cụm (giữ headroom 20–30% cho spike), để đáp ứng `60 req/s` cần `ceil(60 / 12) = 5` replica (hoặc 4 replica theo đỉnh + 1 replica dự phòng N+1 = **5 replica**).
- Giả định: phân phối độ dài prompt/output tương đương baseline (`W ≈ 0.383 s`), load balancer chia đều tải, và phải scale cả **provider (decode slots)** lẫn gateway vì nút thắt nằm ở 6 decode slots của `main-large`.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule:
- Với SLO `99%` trong `30 ngày` (`720 giờ`), error budget = `1%` (`submission/alerts.json`, `results/alerts.json`):
  - `page-fast` (`severity: page`, `long: 60m`, `short: 5m`, `burn_rate: 14.4`): tương ứng error rate ≥ `14.4%`, đốt `14.4 * 1 / 720 = 2%` budget trong 1 giờ. Bắt `fast_burn` (`fast_burn_paged: True`) và lọc nhiễu `blip` 3 phút (`blip_paged: False`).
  - `page-slow` (`severity: page`, `long: 360m`, `short: 30m`, `burn_rate: 6.0`): tương ứng error rate ≥ `6%`, đốt `6 * 6 / 720 = 5%` budget trong 6 giờ. Bắt `slow_burn` (`slow_burn_paged: True`).
  - `ticket-chronic` (`severity: ticket`, `long: 4320m`, `short: 360m`, `burn_rate: 1.0`): tương ứng error rate ≥ `1%`, đốt `10%` budget trong 3 ngày (`72 giờ`). Bắt `chronic` bằng ticket (`chronic_ticketed: True`, `chronic_paged: False`), `noise_pages = 0`.

**E2.** Runbook cảnh báo page nhanh (`page-fast`):
1. **Triệu chứng & Tác động**: `page-fast` kích hoạt khi burn rate > `14.4×` trên cả cửa sổ 60 phút và 5 phút (đốt ~2% budget/giờ). Request của tenant (`shop`, `bank`, `batch`) gặp tỷ lệ lỗi `502`/`503`/`429` cao hoặc TTFT vượt 800 ms.
2. **Triage (5 phút đầu)**: Kiểm tra log/spans (`results/*.requests.jsonl`, `*.spans.jsonl`) để tách lỗi theo `status` và `reason` (`breaker_open`, `shed`, `tenant_rate_limit`, `provider_503`); kiểm tra trạng thái `CircuitBreaker` của `main-large` và `fallback_share`.
3. **Giảm thiểu (Mitigation)**:
   - Nếu `main-large` sập/lỗi cao: xác nhận traffic đã chuyển sang `fallback-small`; nếu breaker đóng/mở chậm, giảm tạm `breaker_failure_threshold`.
   - Nếu nghẽn do `429` ITPM: kiểm tra `backoff_delay`, giảm tạm `tenant_rate_per_s` của tenant ưu tiên thấp (`batch`) để nhường quota cho `shop`/`bank`.
   - Nếu quá tải slot: hạ `max_inflight` để kích hoạt load shedding `503` sớm, giữ goodput.
4. **Escalation**: Nếu sự cố kéo dài > 15 phút hoặc cả `fallback-small` cũng lỗi → báo SRE Lead và mở ticket khẩn với nhà cung cấp LLM.

**E3.** Postmortem sự cố `fast_burn` (≤ 1 trang):
- **Tóm tắt**: Sự cố `fast_burn` xảy ra ngày 5 trong 60 phút với tỷ lệ lỗi ~25%, đốt ~3.5% error budget 30 ngày, được phát hiện kịp thời bởi cảnh báo `page-fast` (không có báo động giả `noise_pages = 0`).
- **Dòng thời gian**: `T+0m` provider bắt đầu trả 25% lỗi `503`; `T+5m..30m` burn rate vượt `14.4×` ở cả cửa sổ 5m và 60m → `page-fast` gọi on-call; on-call kiểm tra log/span và xác nhận cơ chế retry + circuit breaker/fallback hoạt động; `T+60m` provider phục hồi, sau 5 phút short window hạ xuống và cảnh báo tự đóng.
- **Nguyên nhân gốc rễ (Blameless)**: Sự cố hạ tầng tạm thời từ phía provider kết hợp với việc cần theo dõi sát ngưỡng chuyển đổi sang fallback và tiêu thụ budget theo thời gian thực.
- **Bài học & Action items**:
  - *Điểm tốt*: Hệ thống cảnh báo `page-fast` bắt đúng sự cố thật và không bị nhiễu bởi `blip`.
  - *Cần cải thiện*: Giảm thời gian phản ứng khi provider chập chờn để hạn chế đốt > 2% budget/giờ.
  - *Hành động*: (1) Rà soát ngưỡng `breaker_failure_threshold` và `max_inflight` (SRE, trong tuần); (2) Bổ sung dashboard theo dõi `gen_ai.*` spans và `reason` (Platform, 2 tuần); (3) Diễn tập chaos định kỳ hàng tháng (SRE Lead).

## Ghi chú dùng AI

- Công cụ sử dụng: Antigravity (Google Deepmind AI Lab Mentor).
- Phạm vi hỗ trợ: Giải thích lý thuyết SRE (SLI/SLO, backoff + full jitter, circuit breaker, token bucket, load shedding, Little's law, burn-rate alerts), hướng dẫn cấu trúc code và đối chiếu rubric.
- Cách kiểm tra lại: Toàn bộ cấu hình `submission/policy.py`, `submission/alerts.json` và số liệu trong báo cáo đều do tôi tự chạy trực tiếp trên máy cá nhân bằng `lab.py` (`baseline`, `chaos`, `fairness`, `ramp`, `burn`, `all`) và kiểm chứng lại bằng `python3 -m labkit` cùng `sha256sum -c FROZEN.sha256`.
