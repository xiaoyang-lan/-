# 文化上市公司治理评价工具｜云端测试版

本项目将「多AI接入版 V3」改造为可部署到 Render 的在线评价工作台。

## 功能

- 新建文化上市公司评价项目
- 上传并解析 PDF、DOCX、TXT、MD 资料
- Gemini、DeepSeek、OpenAI 兼容接口等 AI 服务接入
- 104 项指标的 AI 辅助初评、证据引用核验与待补证判断
- 人工复核、评分计算、CSV/HTML/PDF/JSON 导出

## 版本说明

本工具沿用原 V4 文化上市公司治理评价体系（5 个一级、31 个二级、104 个三级指标）。它是前期工具开发版本，与影视行业论文最终采用的 35 项指标体系不同。工具用于研究方法展示、教学和试用，不作为影视论文最终评价数据的直接来源。

## 部署

推荐使用 Render Blueprint：

1. 将项目上传到 GitHub 私有仓库。
2. 在 Render 选择 New → Blueprint，连接仓库。
3. 设置 `GOVERNANCE_ACCESS_PASSWORD`（至少 12 位，建议 16 位以上）。
4. `GOVERNANCE_SECRET_KEY` 由 Blueprint 自动生成。
5. Render 按 `render.yaml` 构建 Docker Web Service，并将 1GB 持久化磁盘挂载到 `/var/data`。
6. 部署完成后访问 Render 分配的 HTTPS 地址。

完整操作、账号隔离、AI配置和费用说明见《云端部署说明.md》。

## 安全与数据

- 未登录不能访问工作台、API、评价记录或上传文件。
- 每个浏览器登录生成独立工作区；评价资料、结果和 AI Key 按工作区隔离。
- API Key 保存在持久化磁盘的私有目录，不返回给前端。
- 请勿将 `.data/`、`.ai-connection.json`、`.env`、真实 API Key 或企业内部资料提交到 GitHub。
- 建议仅上传公开披露资料。AI 服务商调用会消耗相应账号额度。
- 当前是轻量测试版，不支持多设备同步、多人共同编辑或本地 Ollama 远程连接。

## 本地测试云端模式

```bash
export GOVERNANCE_ACCESS_PASSWORD='your-long-random-password'
export GOVERNANCE_SECRET_KEY='at-least-32-random-characters-here'
export GOVERNANCE_DATA_DIR='./.data'
export GOVERNANCE_COOKIE_SECURE=false
python server.py --cloud --host 127.0.0.1 --port 8765
```

打开 `http://127.0.0.1:8765` 并输入访问密码。正式部署必须使用 HTTPS。
