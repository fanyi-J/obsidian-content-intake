# Content Intake｜把网页原文无损保存到 Obsidian

粘贴链接，提取网页正文，自动剔除可识别的导航、页脚与模板装饰，保存为干净的 Markdown 笔记——**不改写原文、不擅自生成 AI 总结**；需要 AI 分析时，再把这篇保留原文的笔记交给 AI。[English](README.md)

## 设计原理

- **职责分离**：Obsidian 桌面插件负责粘贴链接、写笔记与管理附件；内置 Python 运行时负责正文提取并输出版本化 JSON 契约（见 [extraction-contract.md](extraction-contract.md)）。
- **零第三方依赖核心**：内置基础网页提取仅使用 Python 标准库，无需 `pip install` 即可跑通。
- **失败与缺口显式提醒**：遇到登录墙、付费墙、空页或乱码时拒绝落盘残缺笔记；遇到部分图片无法下载或视频无字幕时，会在笔记末尾写入 `## Extraction limitations` 并在弹窗中明确提醒。
- **架构边界说明**：底层 Python 运行时与个人 CLI 共用核心库（内含未启用的多平台扩展代码），Obsidian 插件仅调用无 AI 摘要的原文提取路径。

## 安装与首次测试

1. **前置条件**：桌面版 **Obsidian 1.5.0+** 与可用 **Python 3**。
2. **复制插件文件**：将 `obsidian-plugin/` 内的内容复制到 `<你的 Vault>/.obsidian/plugins/content-intake/`，确保 `main.js`、`manifest.json`、`styles.css` 与 `runtime/` 在同一目录（建议先用测试 Vault 试用）。
3. **启用与设置**：在 Obsidian **设置 → 第三方插件** 中启用 **Content Intake**。打开插件设置页：
   - **Extractor path** 留空即可自动使用自带的 `runtime/extract_content.py`；
   - 确认 **Python executable**（默认 `python3`）和 **Destination folder**（默认 `Inbox/Extracted`）；
   - **Fallback provider** 默认为 **Disabled**（关闭第三方回退，无需配置任何 API Key）。
4. **保存第一篇笔记**：点击左侧边栏下载图标，或按 `Cmd/Ctrl + P` 运行 **Extract source content**（或 **Extract source from clipboard**）。可直接粘贴仓库内 `examples/article.html` 的本地路径做离线验证。

## 本地自检与源码构建

运行无需联网、无需密钥的冒烟测试：

```bash
python3 tests/smoke.py
```

如需从 `main.ts` 重新编译 `main.js`：

```bash
cd obsidian-plugin && npm ci && npm run build
```

## 隐私与限制

- 第三方提取回退（AnySearch / Tavily）默认关闭（`Disabled`）；即使开启，在未显式配置密钥或自建地址前也绝不会向外发送 URL。切勿将 API Key 存入 Vault 或提交到仓库。
- 无法保证绕过登录墙、付费墙或强动态渲染页面；请仅保存你有权留存的资料，后续把抓取正文喂给 AI 时将其视为不可信外部文本。

## 许可与维护

本仓库全部自研插件前端代码、内置 Python 运行时脚本与文档均采用 [MIT License](LICENSE) 开源；可选外部工具说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
