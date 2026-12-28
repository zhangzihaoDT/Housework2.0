---
name: housework-bot-deploy
description: housework-feishu-bot 的完整发布流程：跑测试、提交并推送 GitHub、等 GitHub Actions 把镜像推到 GHCR、滚动更新并验证 Sealos 部署；包含本机 GitHub/Docker Hub 网络受限与常见报错的应对。
whenToUse: 用户说“git 同步并推送 Sealos”“发布/部署 housework-feishu-bot”“改完代码重新构建镜像并上线”时。
---

# housework-feishu-bot 发布到 Sealos

## 固定信息

- 仓库：`~/Documents/github/housework-feishu-bot`，分支 `main`
- GitHub：`zhangzihaoDT/Housework2.0`（public），remote `origin`
- 镜像仓库（现用 GHCR）：`ghcr.io/zhangzihaodt/housework-feishu-bot`
  - 注意 Docker 镜像名必须小写：`zhangzihaodt`，不是 GitHub 的显示大小写 `zhangzihaoDT`
  - 每次发布用不可变 tag：完整的 `git rev-parse HEAD`
  - CI 同时更新 `:latest`
- CI：`.github/workflows/publish-image.yml`，push `main` 自动触发，也可 `workflow_dispatch`
  - 用 `GITHUB_TOKEN` 登录 GHCR（workflow 有 `packages: write`）
  - 构建 `linux/amd64,linux/arm64`，Dockerfile 在仓库根
- Sealos：
  - kubeconfig：`~/.sealos/bja.sealos.run/ns-m8unek1g/kubeconfig`
  - namespace：`ns-m8unek1g`
  - deployment：`housework-feishu-bot`
  - container：`housework-feishu-bot`
  - 旧镜像（改动前）是 Docker Hub 的 `byte1717712/housework-feishu-bot:v0.4.0`；现已切到 GHCR
- 当前部署的镜像应该是：`ghcr.io/zhangzihaodt/housework-feishu-bot:<本次提交的完整 SHA>`

安全提醒：

- `.env` 和 Deployment 的 env 里有明文飞书密钥。**不要**输出 `kubectl get deploy -o yaml` 或 `-o json`；只取需要的字段（如 `.spec.template.spec.containers[0].image`）。
- 不要把从 `git credential fill` 拿到的 token 打印到终端或回复里。
- `git add` 要写明确路径，**不要 `git add -A`**。工作区出现过无关未跟踪目录 `.tmp_import/`，不应提交。

## 发布步骤

### 1. 预检

```bash
cd ~/Documents/github/housework-feishu-bot
git status --short
.venv/bin/python -m pytest tests/ -q
```

- 测试必须跑 `tests/` 这个目录。不要直接在仓库根跑 `pytest`：根目录收集会把手写脚本 `scripts/test_llm_parser.py` 当成测试，报 `fixture 'label' not found`（这是已知的旧脚本问题，不是本次回归）。
- 测试失败先停，不要发布。

### 2. Commit 并 push GitHub

```bash
git add <本次明确改动的文件>
git commit -m "fix(...): ..."
SHA=$(git rev-parse HEAD)
git push origin main
```

当前网络下 GitHub 经常正常解析/连接失败。症状：

- `Failed to connect to github.com port 443`，`github.com` 解析到 `127.0.0.1`
- `gnutls_handshake() failed` 或 `Could not resolve host`
- `Empty reply from server` / `Operation too slow`（换一个 IP 重试即可）

绕过办法：**不改 remote，直接给 git 指定可用 IP**。先探测：

```bash
for ip in 140.82.112.3 140.82.114.4 140.82.121.4 20.205.243.166 172.182.252.133; do
  printf '%s ' "$ip"
  curl -sS -m 8 -o /dev/null -w '%{http_code}\n' --resolve github.com:443:$ip https://github.com/ || true
done
```

找 HTTP 200 的 IP，然后：

```bash
git -c http.curloptResolve=github.com:443:$IP push origin main
```

- 之前成功过的 IP：`140.82.112.3`、`172.182.252.133`；它们也会时好时坏，失败就换一个。
- push 成功后 `git log --oneline -1 origin/main` 应指向 `$SHA`。
- 这个 push 会自动触发镜像构建，所以接着做第 3 步；不要立刻再推一个无关提交。

### 3. 等 GitHub Actions 构建并推 GHCR

`api.github.com` 也可能解析失败，用 `--resolve`；在本次网络下 `20.205.243.168` 可用（也是 GitHub 亚洲节点）。

```bash
TOKEN=$(printf 'protocol=https\nhost=github.com\n\n' | git credential fill | sed -n 's/^password=//p')
API="https://api.github.com/repos/zhangzihaoDT/Housework2.0"

curl -sS --resolve api.github.com:443:20.205.243.168 \
  -H "Authorization: Bearer $TOKEN" \
  "$API/actions/runs?per_page=5" | python3 -c '
import json,sys
d=json.load(sys.stdin)
for r in d.get("workflow_runs", []):
    print(r["id"], r["name"], r["head_sha"][:8], r["status"], r.get("conclusion"), r["html_url"])
'
```

- 找到 `name == "Publish container image"` 且 `head_sha == $SHA` 的 run；每 10 秒轮询一次，直到 `status=completed, conclusion=success`（本次约耗时 3 分钟）。
- 看各步骤结果：`$API/actions/runs/$RUN_ID/jobs` 的 `steps[].conclusion`。
- 刚 push 完立刻查可能还是 0 条，等 5–10 秒再查。
- **成功之后才能部署**。

常见失败：

- `denied: permission_denied: The token provided does not match expected scopes`：这是本地用 PAT push GHCR 的问题。PAT scopes 只有 `gist, read:org, repo, workflow`（没有 `write:packages`），**不要本地 docker push 到 GHCR**；一定走 workflow 里的 `GITHUB_TOKEN`（`packages: write`）。
- `repository name must be lowercase`：namespace 写 `zhangzihaodt`。
- 登录失败：确认 workflow 有 `permissions: { contents: read, packages: write }` 且用了 `docker/login-action` 登录 `ghcr.io`。
- 没触发 run：确认 workflow 文件在 `main` 上；可等待或调用 workflow_dispatch（`POST $API/actions/workflows/<workflow_id>/dispatches`，body `{"ref":"main"}`），或重新 push。

验证镜像 tag 匿名可拉（期望 HTTP 200）：

```bash
GH_TOKEN=$(curl -sS 'https://ghcr.io/token?service=ghcr.io&scope=repository:zhangzihaodt/housework-feishu-bot:pull' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $GH_TOKEN" \
  -H 'Accept: application/vnd.oci.image.index.v1+json' \
  "https://ghcr.io/v2/zhangzihaodt/housework-feishu-bot/manifests/$SHA"
```

- 期望 200，且 manifest 里应有 `amd64` 和 `arm64`。该 repo 为 public，GHCR 包现在可匿名拉；如果 401，去 GitHub Packages 把包设为 public，或在 cluster 配 imagePullSecret。

### 4. 更新 Sealos 部署

```bash
export KCFG="$HOME/.sealos/bja.sealos.run/ns-m8unek1g/kubeconfig"
KC="kubectl --kubeconfig $KCFG"

$KC get deploy housework-feishu-bot -n ns-m8unek1g \
  -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'

$KC set image deployment/housework-feishu-bot \
  housework-feishu-bot=ghcr.io/zhangzihaodt/housework-feishu-bot:$SHA \
  -n ns-m8unek1g

$KC rollout status deployment/housework-feishu-bot -n ns-m8unek1g --timeout=180s
```

- 会出现一条 `would violate PodSecurity "restricted:v1.25"` warning —— 这是历史就有的，**不是失败**，rollout 仍会成功。
- rollout 期间显示 `1 old replicas are pending termination` 是正常的，等它结束。
- 同 namespace 还有一个 `market-monitor-candidate` deployment，不要动它。
- 如果 `bja.sealos.run` 报 `no such host`：这是瞬时 DNS，稍等重试（已遇到）。若持续失败再 `nslookup bja.sealos.run`。
- 如果 rollout 失败，回滚：

```bash
$KC rollout undo deployment/housework-feishu-bot -n ns-m8unek1g
$KC rollout status deployment/housework-feishu-bot -n ns-m8unek1g --timeout=180s
```

排障时不要 `kubectl describe pod`（可能打印 literal env 密钥）；用限定字段：

```bash
$KC get pods -n ns-m8unek1g -l app=housework-feishu-bot -o wide
$KC get pod <pod> -n ns-m8unek1g \
  -o jsonpath='{.status.phase} {.status.containerStatuses[0].state.waiting.reason}{"\n"}'
```

### 5. 验证上线

```bash
$KC get deploy housework-feishu-bot -n ns-m8unek1g \
  -o jsonpath='{.status.readyReplicas}/{.spec.replicas} ready; image={.spec.template.spec.containers[0].image}{"\n"}'

# 注意：rollout 刚完成时旧 Pod 还在 Terminating。
# 不要用 `kubectl logs deployment/...`，它可能挑到旧 Pod，看到旧日志。
# 按 image 字段挑带 $SHA 的新 Pod：
$KC get pods -n ns-m8unek1g -l app=housework-feishu-bot \
  -o jsonpath='{range .items[*]}{.metadata.name}{"  image="}{.spec.containers[0].image}{"  "}{.status.phase}{"\n"}{end}'
$KC logs <new-pod> -n ns-m8unek1g --tail=30
```

成功标志：

- deployment `1/1 ready`，image 是 GHCR 的 `$SHA`
- 新 Pod `Running`、`1/1`、`RESTARTS 0`
- 日志出现 `BOT_RUN_MODE=ws, starting feishu websocket channel ...` 和 `connected to wss://msg-frontier.feishu.cn/...`
- 启动需要 ~30 秒（本次 00:59:45 启动，01:00:15 才连上），别在 5 秒内判定失败
- 不要擅自往群里发测试消息

如果本次改动是解析器，可进新 Pod 复现对应 clause（这是 2026-12-28 修 clarify 时的回归检查）：

```bash
$KC exec -i <new-pod> -n ns-m8unek1g -- python - <<'PY'
from app.llm_parser import _parse_clauses
from app.chore_taxonomy import SUPPORTED_TASK_CODES
raw = {"clauses":[{"quote":"洗碗","actor":"unclear","completion":"none",
 "polarity":"positive","decision":"clarify","task_code":"",
 "candidates":["wash_dishes"],"count":0,"confidence":0.5,
 "reason":"bare_task_name"}]}
r = _parse_clauses(raw, set(SUPPORTED_TASK_CODES), "洗碗")
print("tasks", len(r.tasks), "clarifications", len(r.clarifications), "need_confirm", r.need_confirm)
PY
```

期望：`tasks 0 clarifications 1 need_confirm True`（修复前是 `0 0 False`）。

## 本环境的坑（照着做能省时间）

- **本地 Docker Hub 不通**：`registry-1.docker.io` / `auth.docker.io` / `hub.docker.com` 连接超时，`docker buildx imagetools inspect byte1717712/...` 也 timeout；国内镜像加速站只代理 pull、不支持 push。所以不要再走“本地 docker push Docker Hub”的旧路，直接走 GitHub Actions → GHCR。
- **不要把 Docker Hub 再当主路径**：改完是 GHCR 的 `latest` 和 `$SHA`；旧 Docker Hub `v0.4.0` 已落后。如果用户坚持要 Docker Hub，需要另找可用代理/在仓库配 Docker Hub secrets，目前没有。
- **本地 docker login ghcr.io 会失败**：`error saving credentials: Keychain Error. (100001)`；而直接 docker push 用 PAT 会 `permission_denied ... expected scopes`。不要折腾本地 login，直接看 Actions。
- **GitHub API 可达性走 `api.github.com:443:20.205.243.168`**；`api.github.com` 普通 DNS 可能解析失败。
- **`gh auth status` 可能显示 keyring token invalid**；别依赖它，token 从 `git credential fill` 取。取的 token 可能只有 repo/workflow，无 packages 权限——这正好说明只能让 Actions 的 GITHUB_TOKEN 推 GHCR。
- **pytest 根目录 collection error**见第 1 步，不是回归。
- **DNS 可能临时坏**：`bja.sealos.run` 某次曾 `no such host`，过几秒重试即好；GitHub 直连 IP 也会轮换。
- **部署信息含明文 secret**：只读 jsonpath；不要输出完整 Deployment YAML/JSON、不要发到聊天里。
