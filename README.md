# 🎵 Douyin Downloader (抖音无水印视频解析 & 纯音频提取桌面工具)

[![Author](https://img.shields.io/badge/Author-Kimy%E6%96%B9-FE2C55?style=flat-square)](https://wfy.wang)
[![Website](https://img.shields.io/badge/Website-wfy.wang-25F4EE?style=flat-square)](https://wfy.wang)
[![Release](https://img.shields.io/github/v/release/fang-td/douyin-downloader?style=flat-square&color=brightgreen&label=Release)](https://github.com/fang-td/douyin-downloader/releases)
[![Feedback](https://img.shields.io/badge/%F0%9F%92%AC_%E5%8F%8D%E9%A6%88%E4%B8%8E%E7%95%99%E8%A8%80-Issues-FF69B4?style=flat-square)](https://github.com/fang-td/douyin-downloader/issues)
[![GitHub](https://img.shields.io/badge/GitHub-fang--td-181717?style=flat-square&logo=github)](https://github.com/fang-td/douyin-downloader)
[![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)](./LICENSE)

基于 **Python + PySide6 (QtWebEngine) + FFmpeg** 构建的抖音桌面端解析下载工具。支持直接粘贴抖音分享口令、短链或网页链接，**免手动配置登录 Cookie**，即可一键下载高清无水印视频或极速提取纯音频。

---

## ✨ 功能特性

- 🔗 **多格式链接智能识别**：支持直接粘贴整段抖音分享口令文本、`https://v.douyin.com/...` 短链、`https://www.douyin.com/video/...` 长链，支持多行文本一次性批量解析。
- 🛡️ **免登录 Cookie 直下**：内置基于 `QtWebEngine` 的轻量级无感捕获引擎，自动处理前端动态签名并捕获官方无水印播放源与多 CDN 备份节点。
- 🎬 **多档画质自由选择**：支持切换 `1080P H.264`、`2K / 4K H.265`、`720P` 等多档清晰度；若遇到音画分离（DASH）流，自动调用 FFmpeg 无损合并音视频。
- ⚡ **纯音频极速提取**：选择「只出纯音频」时，直接拉取独立高码率原声音轨（无需下载上百 MB 的完整视频文件），支持一键导出为：
  - `MP3`（320kbps 通用高音质）
  - `M4A`（AAC 原生音轨）
  - `WAV`（44.1kHz 无损波形）
  - `FLAC`（无损压缩音频）
- 📦 **音视频同步导出**：支持一次任务同时产出无水印 `.mp4` 视频与对应音频文件。
- 🖥️ **现代化暗黑 UI**：支持作品封面缩略图预览、双击自定义修改输出文件名、空格键批量勾选/取消勾选、无水印直链一键复制与实时进度显示。

---

## 🚀 快速开始

### 方式一：直接下载免安装绿色版（推荐普通用户）

前往 [**Releases 页面**](https://github.com/fang-td/douyin-downloader/releases) 下载最新的 `DouyinDownloader-v*-win64-portable.zip`（已内置 Python 环境与 FFmpeg），解压后直接双击 **`DouyinDownloader.exe`** 即可使用！

---

### 方式二：从源码运行（适合开发者）

#### 1. 环境准备

- **Python**：建议 `Python 3.10` 及以上版本
- **FFmpeg**：用于纯音频转码（MP3/WAV/FLAC）与高画质音画合并
  - 可将 `ffmpeg` 加入系统环境变量 `PATH`
  - 或将 `ffmpeg.exe` 放在项目根目录 / `bin/` 目录下，也可直接在软件界面中手动指定 `ffmpeg.exe` 路径

### 2. 安装依赖

```bash
git clone https://github.com/fang-td/douyin-downloader.git
cd douyin-downloader
pip install -r requirements.txt
```

### 3. 启动程序

```bash
python douyin_gui.py
```

> Windows 用户也可以直接双击运行 **`启动抖音下载器.bat`**。

---

## 📖 使用说明

1. **粘贴口令/链接**：在顶部输入框粘贴从抖音复制的分享文案（支持多条换行），或点击 **📋 粘贴剪贴板**。
2. **选择导出模式**：
   - `🎬 下载无水印视频 (MP4)`
   - `🎵 只出纯音频 (极速提取)`
   - `📦 视频 + 音频同时导出`
3. **解析与下载**：
   - 点击 **⚡ 一键解析并下载**：自动完成解析并按所选模式导出到 `downloads/` 目录。
   - 点击 **🔍 仅解析链接**：先在列表中预览封面、时长、文案，可**双击「输出文件名」列自定义改名**或在下拉框切换画质后，再点击 **⬇ 开始下载勾选项**。

---

## 📁 目录结构

```text
douyin-downloader/
├── douyin_gui.py         # PySide6 图形界面主程序
├── douyin_core.py        # 抖音无水印解析与 FFmpeg 音视频处理引擎
├── 启动抖音下载器.bat      # Windows 快捷启动脚本
├── requirements.txt      # Python 依赖列表
└── LICENSE               # MIT 开源许可证
```

---

## 👨‍💻 作者与交流反馈 (Author & Feedback)

- **Author**：**Kimy方**
- **个人网站**：[https://wfy.wang](https://wfy.wang)
- **GitHub**：[@fang-td](https://github.com/fang-td)
- **问题反馈 / 建议留言**：👉 [**点击这里提交 Issue 留言或功能许愿**](https://github.com/fang-td/douyin-downloader/issues)

如果这个小工具帮到了你，欢迎点一颗 ⭐ **Star** 或在 Issues / Discussions 里留句话支持一下！

---

## ⚠️ 免责声明

1. 本项目仅供个人学习 Python GUI 开发、网络协议分析与音视频流媒体处理技术交流使用，**请勿用于任何商业用途或大规模自动化抓取**。
2. 通过本工具下载的所有视频、音频及封面素材，其知识产权与版权均归抖音平台及原作者所有。请尊重创作者劳动成果，下载内容仅限个人离线学习研究，并请在下载后 24 小时内删除。
3. 使用者因不当使用本工具而产生的任何版权纠纷或法律责任由使用者本人承担，与本项目作者无关。

---

## 📄 开源协议

本项目基于 [MIT License](./LICENSE) 协议开源 © 2026 [Kimy方](https://wfy.wang)。
