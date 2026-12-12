# DataOps Demo App

Ứng dụng demo end-to-end cho [DataOps Control Plane](https://github.com/AndyAnh174/dataops-control-plane): pipeline Pandas + Great Expectations kiểm tra data contract, Next.js gọi FastAPI qua Caddy, và GitHub Actions self-hosted runner kiểm thử, scan image, publish lên GHCR rồi triển khai lên VPS.

## Live demo

- Ứng dụng: [https://dataops.andyanh.id.vn](https://dataops.andyanh.id.vn)
- Health check: [https://dataops.andyanh.id.vn/api/health](https://dataops.andyanh.id.vn/api/health)
- Nginx gateway: [`ops/nginx/dataops.andyanh.id.vn.conf`](ops/nginx/dataops.andyanh.id.vn.conf)

## Demo chứng minh điều gì?

```text
git push
  -> self-hosted runner nhận job
  -> DataOps Agent đọc dataops.yaml và gửi RUNNING event
  -> Pandas tạo dataset, Great Expectations kiểm tra schema/null/duplicate/range/volume
  -> agent tự upload artifacts/data-quality-report.json về Control Plane
  -> agent chạy test FastAPI + Next.js
  -> agent build, scan và publish Docker images theo commit SHA
  -> agent deploy + health check + rollback nếu lỗi
  -> agent gửi log từng stage và trạng thái SUCCESS / FAILED về Control Plane
```

DataOps Control Plane hiện có thêm luồng recovery M6: RCA đã xác thực được Policy Engine
chuyển thành recovery plan, operator duyệt, Control Plane dispatch workflow
[`DataOps Recovery`](.github/workflows/dataops-recovery.yml), và incident chỉ được đóng sau
callback verification hợp lệ. Mọi bước plan, approval, dispatch và verification đều có audit trail.

Workflow chỉ cần checkout rồi gọi
[`AndyAnh174/dataops-agent@v0`](https://github.com/AndyAnh174/dataops-agent). Toàn bộ
pipeline portable nằm trong [`dataops.yaml`](dataops.yaml); `DATAOPS_TOKEN` được lưu bằng
GitHub Actions secret.

## Chạy local

Backend:

```bash
cd backend
uv sync --group dev
uv run pytest
uv run fastapi dev app/main.py
```

Frontend:

```bash
cd frontend
npm ci
npm test
npm run dev
```

Data pipeline:

```bash
cd data_pipeline
uv sync --group dev
uv run pytest
uv run python -m dataops_demo_pipeline --scenario none \
  --output ../artifacts/data-quality-report.json
```

## Kích hoạt demo lỗi có kiểm soát

Vào tab **Actions**, chọn workflow **CI/CD with DataOps telemetry** rồi **Run workflow**:

- `none`: 6/6 check đạt, pipeline tiếp tục build và deploy.
- `schema_drift`: đổi cột `amount` thành `total_amount`.
- `null_rate`: tạo tỷ lệ null vượt data contract.
- `duplicate`: tạo khóa `customer_id` trùng.
- `range`: tạo tuổi và số tiền ngoài miền hợp lệ.
- `volume`: giảm số dòng xuống dưới ngưỡng tối thiểu.
- `unit_shift`: 25 % số tiền bị gửi theo đơn vị nghìn. Cả 6 check vẫn đạt; chỉ model bất thường
  của Platform bắt được qua profile của batch (lỗi "lặng").

Với một fault scenario, stage `data-quality` vẫn ghi report trước khi thoát mã `2`. DataOps Agent upload report, gửi stage log và trạng thái `FAILED`; các stage publish/deploy phía sau không chạy. Chạy lại với `none` để thấy luồng thành công.

## Báo cáo chất lượng dữ liệu schema 1.1

Mỗi lần chạy, pipeline sinh một batch có biến động thật (số dòng, tuổi, số tiền thay đổi theo
`--seed`, mặc định lấy `GITHUB_RUN_NUMBER`) và ghi thêm `profile` vào report: tỉ lệ null/trùng của
`customer_id`, trung bình và độ lệch của `age`, phân phối `log10(amount)`. Platform lưu các profile
này, train model bất thường riêng cho project khi đủ 30 batch bình thường, và chấm điểm mọi batch sau đó.

## Demo local với DataOps Platform v0.2.0

Không cần runner, VPS hay GitHub: [`scripts/local_demo.py`](scripts/local_demo.py) chạy stage
`data-quality` như runner và báo về Platform bằng client một file
[`ops/dataops/dataops-cli.py`](ops/dataops/dataops-cli.py) (lấy từ `$DATAOPS_URL/agent/dataops-cli.py`).

1. Chạy Platform (`compose.release.yaml` của repo Platform) với
   `DATAOPS_AUTOMATIC_RECOVERY_ENABLED=true` và `DATAOPS_RECOVERY_WEBHOOK_URL=http://host.docker.internal:9099/`.
2. Trên console: tạo project GitHub Actions `AndyAnh174/dataops-demo-app`, tạo Agent token.
   Repository của project phải trùng `DATAOPS_PROJECT_REF` (mặc định `AndyAnh174/dataops-demo-app`);
   khi dùng bản fork, có thể nhập tên fork trên console rồi đặt `DATAOPS_PROJECT_REF` giống hệt.
   Script dừng ngay với thông báo rõ nếu Platform từ chối run (token sai project → 403).
3. Khởi động: 40 lần chạy sạch để Platform học batch bình thường.

   ```bash
   cd data_pipeline
   DATAOPS_URL=http://localhost:8000 DATAOPS_TOKEN=<token> uv run python ../scripts/local_demo.py warmup
   ```

4. Train model trên máy Platform rồi khởi động lại Platform:

   ```bash
   python -m dataops_control_plane.anomaly_cli train --provider github \
     --project-ref <DATAOPS_PROJECT_REF> --out models
   ```

5. Chạy 4 kịch bản (thêm `DATAOPS_RECOVERY_WEBHOOK_SECRET` giống Platform):

   ```bash
   uv run python ../scripts/local_demo.py demo
   ```

| Run | Tình huống | Kết quả |
|---|---|---|
| #41 | batch sạch | 6/6 check đạt, model đồng ý, SUCCESS |
| #42 | thiếu 10 `customer_id` | Great Expectations fail (exit 2) → QUARANTINE tự động |
| #43 | `unit_shift` | 6/6 check đạt nhưng model giữ batch (exit 3) → QUARANTINE tự động |
| #44 | nguồn xuất đơn hàng timeout | RCA `SOURCE_TIMEOUT` → RETRY tự động |

Job phục hồi trong script kiểm tra chữ ký HMAC của webhook, thực sự chạy lại hoặc cách ly batch
bằng code của pipeline, rồi báo kết quả kiểm tra lại bằng `dataops-cli verify`.

## CI thật trên máy mình (runner trong container)

Chạy workflow GitHub Actions thật của repo (hoặc bản fork) trên máy, không cần VPS: Platform và
self-hosted runner cùng chạy bằng `compose.runner.yaml` của
[dataops-control-plane](https://github.com/AndyAnh174/dataops-control-plane) (xem
`deploy/github-runner/README.md` ở repo đó).

1. Trên console: project GitHub Actions với Repository = `<owner>/<repo>` của repo này, tạo Agent token.
2. Runner: `DATAOPS_RUNNER_LABELS=dataops-demo` (nhãn mà workflow yêu cầu), URL và registration
   token của repo, rồi `docker compose -f compose.release.yaml -f compose.runner.yaml up -d --build`.
3. Repo → Settings → Secrets and variables → Actions: secret `DATAOPS_TOKEN`, variable
   `DATAOPS_URL=http://platform:8000`. Với bản fork, mở tab **Actions** và bật workflow.
4. Model bất thường cần ≥ 30 batch bình thường. Mỗi lần CI thật build cả web và API nên chậm; có thể
   nạp nhanh bằng `DATAOPS_PROJECT_REF=<owner>/<repo>` + `scripts/local_demo.py warmup`, train model
   (`--project-ref <owner>/<repo>`) rồi restart Platform.
5. Actions → **CI/CD with DataOps telemetry** → **Run workflow**, chọn `fault_scenario`:
   - `none`: test, build image, quét Trivy, push lên `ghcr.io/<owner>/dataops-demo-*`, deploy; app chạy ở
     `http://localhost:8088`.
   - `null_rate`, `range`, ...: dừng ở `data-quality`, Platform mở incident và (khi có
     `DATAOPS_GITHUB_RECOVERY_TOKEN`) chạy workflow **DataOps Recovery** trên cùng runner.
   - `unit_shift`: kiểm thử đều đạt nhưng cổng bất thường của Agent giữ batch (`anomaly_gate`), không
     build, không deploy.

Trên VPS gốc không cần đổi gì: không có variable `DATAOPS_URL` thì workflow dùng
`http://127.0.0.1:18080`, và `DATAOPS_CI_DIR` không đặt thì vẫn là `/opt/dataops-demo`.

## Recovery M6

Workflow recovery không được gọi trực tiếp trong demo bình thường. Control Plane gọi nó bằng
GitHub API sau khi recovery plan đã được duyệt và truyền một idempotency key duy nhất.

- `RETRY`: chạy lại data pipeline với dataset lành mạnh rồi kiểm tra data contract.
- `QUARANTINE`: loại các dòng vi phạm null/duplicate/range, kiểm tra lại phần dữ liệu được phát hành và báo số dòng đã cách ly.
- `ROLLBACK_IMAGE`: chỉ nhận bộ image immutable dạng `sha-<40 hex>`, triển khai lại bằng script có rollback sẵn rồi health check.

Workflow callback `PASSED` hoặc `FAILED` về Control Plane. Dispatch thành công chưa đủ để đánh dấu
incident là `RESOLVED`; chỉ callback `PASSED` khớp attempt, external reference và idempotency key mới
được phép đóng incident.

## Network và rollback

- Chỉ Caddy expose TCP `80`.
- FastAPI chỉ nằm trong Docker network nội bộ.
- DataOps API bind `127.0.0.1:18080` trên VPS.
- Mỗi release dùng tag `sha-<full-commit>`.
- Nếu Compose hoặc health check thất bại, `deploy/deploy.sh` tự triển khai lại bộ image trước đó.

## License

[MIT](LICENSE) © 2026 AndyAnh174.
