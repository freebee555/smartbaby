# SmartBaby — 自制全本地家庭智能音箱

- 架构与现行设计：[DESIGN.md](DESIGN.md)
- 升级与变更档案：[CHANGELOG.md](CHANGELOG.md)
- 便利性与安全性测试方案：[TEST_PLAN.md](TEST_PLAN.md)

## 目录概览

- `mac_server/`：部署在 **M3 Ultra Mac Studio（`<MAC_STUDIO_IP>:8900`）** 的系统级常驻算力服务（`Qwen3-ASR-1.7B` STT + `Qwen3-TTS / MeloTTS` + `oMLX MainLLM` 代理 + `06:00–24:00` 双模型保活 + Bearer Token & IP 白名单鉴权）。
- `satellite/`：部署在 **N100 Debian 13 VM（`<VM_IP>`）** 的音频前端（PipeWire、离线 `sherpa-onnx` KWS + Silero VAD、显式 FSM、流式边播边合与 Barge-in 打断）。
- `hub/`：中枢网关（Sonos Ducking、正则快通道、按句流式切片 `text_split.py`、按房间短期记忆、两段式总结与离线降级）。
- `tools/`：插件化适配器——`sonos_tool.py`（三层音源优先级）、`ha_tool.py`（双层白名单）、`info_tool.py`（时间/日期/家里实时天气）、`web_search_tool.py`（本机 Firecrawl 按需检索）。
- `config/`：配置模板（`settings.example.yaml`、`devices.example.yaml`、`fast_rules.yaml`）。
- `scripts/`：模型下载、冒烟验证、静默安全测试套件（`run_silent_test_suite.py`）、Sonos 真机测试与本地 WAV 缓存生成脚本。
- `deploy/`：macOS 系统级 `LaunchDaemon` 一键安装脚本与 Debian 13 `systemd` / `logrotate` 模板。

## 常用运维速查

### 1. Mac Studio 切换保留音色（5 / 8 / 9 / 10 / 11 号）
编辑 `.env` 后执行 `pkill -TERM -f mac_server.app`（`LaunchDaemon` 会在 5 秒内自动拉起），再运行 `.venv-mac/bin/python scripts/generate_audio_cache.py` 同步缓存 WAV 到 VM：
- **8 / 9 / 10 / 11 号（Qwen3-TTS MLX GPU）**：`TTS_ENGINE=qwen3_tts`，`TTS_SPEAKER` 可选 `Vivian`（8）、`Serena`（9）、`Uncle_Fu`（10）、`Dylan`（11，当前默认）。
- **5 号（MeloTTS 44.1 kHz 中英双语）**：`TTS_ENGINE=melo_zh_en`。

### 2. Mac Studio 系统级 `LaunchDaemon` 安装（断电无登录自启）
```zsh
./deploy/macos/install_launchdaemon.sh
```

### 3. 运行静默安全与只读便利性自动化回归测试（在 Debian VM 上）
```bash
su -s /bin/bash voicebot -c "/opt/voicebot/venv/bin/python /opt/voicebot/scripts/run_silent_test_suite.py"
```

### 4. 查看唤醒词触发频率与 `Qwen3-ASR` 误唤醒纠正率统计（在 Debian VM 上）
```bash
curl -s http://127.0.0.1:8765/api/v1/stats/wake | python3 -m json.tool
```

### 5. 查看 Yealink SP92（BT51）PipeWire 状态与实时音量调节（在 Debian VM 上）
```bash
su -s /bin/bash -c "XDG_RUNTIME_DIR=/run/user/999 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/999/bus wpctl status" voicebot
# 调节 SP92 播报音量（如 65%）
su -s /bin/bash -c "XDG_RUNTIME_DIR=/run/user/999 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/999/bus wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.65" voicebot
```

## 许可协议

本项目采用 **[MIT + No Capture License (MITNC-1.1)](https://github.com/the-shop/mitnc)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.1`，Source-Available License），完整协议原文见 [LICENSE](LICENSE)。
