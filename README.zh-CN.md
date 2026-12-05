<div align="center">

<img src="./docs/assets/social-preview.png" alt="FrameGrid Studio — 面向 AI 影视与视觉制作的 2D 节点画布与远端 GPU 编排工作台" width="100%">

# FrameGrid Studio

**面向 AI 影视与视觉团队的开源 2D 节点画布与远端 GPU 算力控制面**

[![Version: v0.7.0 Beta](https://img.shields.io/badge/版本-v0.7.0%20Beta-FF6B9D.svg?style=flat-square&labelColor=111111)](https://akelabs.github.io/framegrid-studio/)
[![License: MIT](https://img.shields.io/badge/License-MIT-FFD23F.svg?style=flat-square&labelColor=111111)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3D5AFE.svg?style=flat-square&labelColor=111111)](https://www.python.org/)
[![Tests: 159 (141 Local Pass)](https://img.shields.io/badge/自动化测试-159%20(141%20本地全绿)-2BB673.svg?style=flat-square&labelColor=111111)](./app/tests)
[![Website](https://img.shields.io/badge/产品官网-akelabs.github.io-111111.svg?style=flat-square&labelColor=FFD23F)](https://akelabs.github.io/framegrid-studio/)

[英文主文档 (English)](./README.md) · [产品官网](https://akelabs.github.io/framegrid-studio/) · [30 秒免 GPU 本地体验](#-30-秒免-gpu-本地体验) · [Open-Core 与路线图](#-open-core-与-2027-公开工程路线图)

</div>

---

## 为什么做 FrameGrid Studio？

AI 视频与商业视觉小团队在真实交付中最常见的瓶颈，往往不是底层模型，而是工程协作与算力失控：

1. **Notebook 与节点流分散：** 提示词、参考图与 ComfyUI 工作流散落在多个标签页与零散目录中，难以回溯和复用。
2. **云端 GPU 空转烧钱：** 忘记关闭 96 GB 显存实例或漏掉延迟生成的孤儿会话，一觉醒来月度算力额度被悄悄扣光。
3. **多镜头角色漂移：** 手动反复粘贴参考图，导致不同镜头间的人物面貌、服装质感与光影难以保持一致。
4. **审片与批复链路慢：** 导演或制片离开工位后无法在手机端查看成片、签批预算上限或一键停机止血。

**FrameGrid Studio** 将 2D 无限连线画布、`@Subject` 主体一致性管理、硬上限 GPU 预算门禁、精确余额差值账本和 390px 移动端选片整合进一个本地优先的开源工作台，并坚持中性浅灰（`#F2F2F0`）审片底框，避免高饱和界面干扰肤色与色彩判断。

---

## 核心功能

| 模块 | 页面 / 核心实现 | 解决的问题 |
| --- | --- | --- |
| **2D 无限节点画布** | `/canvas` (`studio.py`) | 支持自由平移缩放、SVG 实时贝塞尔连线、输出端口快速派生下游节点（生图、镜头视频、交付拼片）、缩略小地图与一键整齐排布，并与结构化分镜任务队列双向同步。 |
| **`@Subject` 主体一致性库** | `/assets` 与 `/canvas` | 一次绑定角色或产品多视角参考包（如 `@Nova`、`@Atlas`），自动贯通下游所有连线镜头，保持跨镜头视觉稳定。 |
| **硬上限 GPU 预算门禁与看门狗** | `power.py` | 每次批跑前弹出预算门禁（CCU 上限默认留空，超过 30 CCU 需二次勾选强警告）；停机采用**三步核实闭环**（发停机指令 -> 连续两次验证会话归零 -> 延时拉取余额核账）；对外部项目和未知来源 `[?]` 实例只读告警、绝不误杀。 |
| **精确余额差值算力账本** | `/ledger` (`db.py`) | 严格隔离**实测值**与**估算行**（估算行带明确标签且不计入累计总额），精确统计有效成片数、重跑次数与单条有效成片的真实算力成本。 |
| **移动端优先选片与批复** | `/m`、`/m/approve`、`/m/review` | 专为 390px 手机竖屏打造的导演工作流，随时看片、填预算上限并一键批准或紧急停机。 |
| **免 GPU 完整 Mock 沙盒** | `--mode mock` | 无需云端账号或独立显卡，本地 30 秒即可启动含示例主体、节点画布、模拟算力会话与演示账本的完整界面。 |

---

## 界面预览

<table>
  <tr>
    <td width="50%">
      <img src="./docs/assets/hero-canvas.png" alt="FrameGrid Studio 2D 无限节点画布" width="100%"><br>
      <strong>2D 无限节点画布 (<code>/canvas</code>)</strong> — 绑定 <code>@Subject</code> 主体并串联生图、镜头与交付节点。
    </td>
    <td width="50%">
      <img src="./docs/assets/overview-dashboard.png" alt="FrameGrid Studio 总览与 GPU 看门狗" width="100%"><br>
      <strong>总览与算力看门狗 (<code>/</code>)</strong> — 实时余量、活跃会话核查、闲置提醒与一键停机。
    </td>
  </tr>
  <tr>
    <td width="50%">
      <img src="./docs/assets/ledger-view.png" alt="FrameGrid Studio 精确余额差值算力账本" width="100%"><br>
      <strong>精确余额差值账本 (<code>/ledger</code>)</strong> — 实测与估算严格隔离，核算每条有效成片真实单价。
    </td>
    <td width="50%" align="center">
      <img src="./docs/assets/mobile-approval.png" alt="FrameGrid Studio 390px 手机端选片与审批" width="54%"><br>
      <strong>手机端选片与批复 (<code>/m</code>)</strong> — 390px 导演审片、预算签批与远程急停。
    </td>
  </tr>
</table>

---

## 30 秒免 GPU 本地体验

### macOS / Linux

```bash
git clone https://github.com/akelabs/framegrid-studio.git
cd framegrid-studio

python3 -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements.txt

# 启动内置 mock 演示模式（默认仅监听 127.0.0.1 本机回环）
python app/run.py --mode mock --port 8710
```

### Windows (PowerShell)

```powershell
git clone https://github.com/akelabs/framegrid-studio.git
cd framegrid-studio

py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r scripts\requirements.txt

# 启动内置 mock 演示模式（默认仅监听 127.0.0.1 本机回环）
python app\run.py --mode mock --port 8710
```

启动后在浏览器访问：
- **2D 节点画布：** `http://127.0.0.1:8710/canvas`
- **控制面总览：** `http://127.0.0.1:8710/`
- **算力与账本：** `http://127.0.0.1:8710/ledger`
- **手机端简版：** `http://127.0.0.1:8710/m`

---

## 安全与测试

- **本机回环边界：** 控制面固定绑定 `127.0.0.1`，所有非 `GET`/`HEAD` 写接口均执行 `Host` + `Origin` + 自定义安全头三重校验。
- **数据与凭据隔离：** 运行期 SQLite 数据库与本地凭据均存放在 `.gitignore` 忽略的 `data/` 目录中，绝不入库。
- **零算力自动化单测：**

```bash
python -m pytest app/tests -q
```

参与贡献请查阅 [CONTRIBUTING.md](./CONTRIBUTING.md)。

---

## Open-Core 与 2027 公开工程路线图

- **开源本地核心（MIT 永久免费）：** 本地优先零构建架构、2D 无限节点画布、`@Subject` 主体库、硬上限 GPU 预算门禁、精确余额差值账本、390px 移动端选片与 159 项自动化测试（141 项本地免 GPU 全绿 + 18 项实机集成测试）。
- **托管云端与团队工作空间（2027 Early Access）：** 多云 GPU 路由、CRDT 多人协同画布、多租户 RBAC 与云端素材同步，欢迎在 [GitHub Discussions](https://github.com/akelabs/framegrid-studio/discussions) 关注或申请早期体验。

### Q1–Q2 2027 里程碑

- [x] **v0.7.0 Open-Source Beta（已发布）：** 2D 节点画布、`@Subject` 一致性管理、硬上限 GPU 预算门禁、三步停机核实看门狗、精确余额差值账本、390px 移动端选片、免 GPU Mock 模式与 159 项自动化测试（141 passed, 18 live-GPU skipped, 0 failed）。
- [ ] **Q1 2027 — 多云 GPU 适配器：** 面向 **Modal**、**RunPod**、**Lambda Labs** 与 **GCP** 的统一算力适配器，复用预算门禁、成本账本与自动化故障恢复。
- [ ] **Q1–Q2 2027 — Playwright E2E 与渐进式 TypeScript 迁移：** 覆盖桌面 1440px 与手机 390px 核心链路的 Playwright E2E 套件、CI 视觉回归与画布模块渐进式 TypeScript 迁移。
- [ ] **Q2 2027 — CRDT 多人协同画布与团队云端：** 实时多人协同画布、多租户 RBAC、云端素材同步与 OpenTimelineIO (OTIO) 时间线导出。

---

## 开源许可与声明

本项目基于 [MIT License](./LICENSE) 开源。Copyright (c) 2026 AkeLabs.

> **独立项目声明：** FrameGrid Studio 是由 AkeLabs 发起的独立开源项目，与 Google Colab 或 ComfyUI 无任何官方关联、背书或赞助关系。
