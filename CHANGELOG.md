# SmartBaby 项目升级与变更档案（CHANGELOG）

记录本项目自初始化以来的每一次架构升级、功能扩展、参数调优、安全加固与实测修复。

---

## 2026-12-30

### 19. 修复 Sonos 唤醒压低后“暂停音乐未恢复原音量”的 Bug（保留唤醒 Ducking + 播放沿用当前音量）
- **根因**：此前 `tools/sonos_tool.py` 在 `pause` 分支错误加入 `_skip_restore_rooms`，导致“播歌（音量 25）→ 唤醒压低至 15 → 说‘停止音乐’”后音量永久停留在 `15`，下次说“继续播放音乐”时声音明显变小。
- **修复**（[tools/sonos_tool.py](tools/sonos_tool.py)、[config/settings.example.yaml](config/settings.example.yaml)、[DESIGN.md](DESIGN.md)）：
  - 保持 `hub.ducking.enabled: true`（唤醒时临时压低至 `15`，对话结束后自动恢复原音量）；
  - 移除 `pause` 分支的 `_skip_restore_rooms`，确保暂停后依然恢复暂停前的原音量，下次播放直接沿用原音量；并用 `setdefault` 防止连续打断唤醒覆盖原始音量记录；
  - 确认所有播放/切歌/歌单指令均不主动改动 Sonos 音量，仅显式音量/静音指令可调音量。

### 18. 远场识别距离扩展至 3 米：`+10 dB` 软限幅增益 + 关闭远场误拦二阶段核验 + VAD 降阈
- **实测根因**：日志显示 2–3 米远场下本地 KWS 实际已经命中 `小叮当`，但客厅混响 + SP92 噪声门会轻微吞掉首字，导致 `Qwen3-ASR` 二阶段把孤立唤醒词听成“名单”等近音词而误拦（全天实测累计误拦 4 次真实唤醒、0 次真电视误触）。
- **3 米远场调优**（[satellite/audio_listener.py](satellite/audio_listener.py)、[hub/server.py](hub/server.py)、[models/wakeword/keywords.example.txt](models/wakeword/keywords.example.txt)、[config/settings.example.yaml](config/settings.example.yaml)）：
  - 将软件拾音增益由 `+6 dB` 提升至 **`+10 dB`（`3.16×`）** 并改用 `0.7` 拐点 `tanh` 软限幅，3 米人声清晰抬升且近距离大声说话绝不破音；
  - 将 `verify_wake_with_asr` 默认切换为 **`false`**（保留开关随时启用），彻底消除远场混响误拦并省去 ~200 ms 响“叮”延迟，同时保留 `wake_detected` 里的 `rms_db` 响度日志；
  - 词表调至 `:2.5 #0.14`（`max_active_paths=12`，经模拟 3 米混响命中 + 常规电视句零误触验证），Silero VAD 门限降至 **`0.35`** 提升 3 米指令起振灵敏度。

### 17. 修复未指明城市查天气误报异地暴雨问题（绑定可配置默认家庭城市）
- **根因定位**：用户问“明天什么天气”未带城市名时，模型直接搜“明天天气”，因出口代理定位偏差导致返回异地天气预报。
- **双层修复**（[config/settings.example.yaml](config/settings.example.yaml)、[hub/server.py](hub/server.py)、[hub/router.py](hub/router.py)、[tools/web_search_tool.py](tools/web_search_tool.py)）：
  - 新增 `hub.default_city` 配置并注入系统提示词，要求未指定城市的天气查询必须带上默认城市名；
  - 在 `WebSearchTool` 内增加代码级兜底 `_normalize_weather_query`：检测到不含城市名的泛天气搜索词（如“明天天气”）自动补全默认城市与“预报”，显式问其他城市（如“上海明天天气”）则保持原样。

### 16. 2 米远场唤醒优化：修复 KWS 束宽剪枝 + `+6 dB` 远场麦克风软件增益
- **根因定位**：
  1. `sherpa-onnx` KWS 默认 `max_active_paths=4`，多条近音变体在低响度（`-50` 至 `-60 dBFS`）远场信号下竞争 4 条路径导致互相剪枝漏检；
  2. WirePlumber 对 Yealink BT51 硬件采集增益封顶 `1.00（0 dB）`，2 米正常音量拾音电平偏低。
- **优化落地**（[satellite/wakeword.py](satellite/wakeword.py)、[satellite/audio_listener.py](satellite/audio_listener.py)、[models/wakeword/keywords.example.txt](models/wakeword/keywords.example.txt)、[config/settings.example.yaml](config/settings.example.yaml)）：
  - 将 `max_active_paths` 提升至 **`12`** 并将 `keywords.txt` 精简为 6 条核心词，实测 `-15` 至 `-60 dBFS` 全档位 100% 命中且待机 CPU 保持 `~3.7%`；
  - 在音频采集回调新增可配置远场软件增益 **`input_gain_db: 6.0`**（`2.0x` 线性增益 + 安全限幅），利用 SP92 `-65.8 dBFS` 超低底噪余量将 2 米人声抬升至 KWS / VAD / ASR 最佳响度区；
  - 将 Silero VAD 门限由 `0.5` 微调至 **`0.4`**，改善远场指令收音起振灵敏度。

### 15. 切换回传统“唤醒 → 立刻响‘叮’确认 → 说指令”交互模式
- 根据客厅真机体验反馈，将生产配置（`/opt/voicebot/config/settings.yaml`）与模板（[config/settings.example.yaml](config/settings.example.yaml)）的 `satellite.wake_word.one_shot_enabled` 设为 **`false`**；
- 喊出唤醒词通过复核后跳过 `0.35s` One-Shot 探测，立刻响“叮”确认并压低 Sonos 音量，交互反馈更干脆明确（One-Shot 能力仍保留在代码中可随时通过配置开启）。

### 14. 一句话连说（One-Shot）预录音无缝拼接修复 + 连读降调变体补齐
- **根因定位**：`sherpa-onnx` Zipformer 流式 KWS 约有 `0.35s` 前瞻延迟，连说“小叮当关掉床头灯”时，KWS 命中瞬间前半句指令已在 `pre_roll` 内、后半句在 `WAKE_VERIFY`（~200 ms）期间到达；旧版在核验后清空 `pre_roll` 且未检查 `wake_cmd.text` 尾随指令，导致短连说指令被截断甚至播完“叮”声后清空缓冲而无响应。
- **修复与增强**（[satellite/audio_listener.py](satellite/audio_listener.py)、[satellite/wakeword.py](satellite/wakeword.py)、[hub/router.py](hub/router.py)）：
  - 保留 `pre_chunks`，同时检测 `wake_cmd.text` 是否已含唤醒词后指令 + `_probe_one_shot` 检测 `is_speech_detected() / has_completed_segments()`；
  - 命中 One-Shot 时无缝拼接 `pre_chunks + 续录音频` 一字不丢，若短指令已在核验期说完则免等静音超时立即送 Hub 执行；
  - `IntentRouter.strip_wake_prefix` 升级支持剥离唤醒词近音变体（如“小丁当 / 小订单 / 在叮当”）及句首 1–2 字音乐杂音；
  - `keywords.txt` 补充连读四声变体（`d ìng d āng / d ìng d ān`）提升快语速连说唤醒率。

### 13. Yealink SP92（BT51 接收器）接入、全双工 PipeWire 上线与 40× 待机功耗优化
- **硬件直通与 USB 防挂起加固**：
  - 确认 VM 内识别到 **Yealink BT51（`6993:b204`）**，ALSA 硬件规格为 Playback 2ch / Capture 1ch（`S16_LE`，`8/16/32/48 kHz`）；
  - 新增持久化 udev 规则 [deploy/debian/99-yealink-no-autosuspend.rules](deploy/debian/99-yealink-no-autosuspend.rules)（`/etc/udev/rules.d/99-yealink-no-autosuspend.rules`），精确锁定 `6993:b204` 的 `power/control=on` 与 `power/autosuspend=-1`，并立即生效；
  - 实测客厅环境纯内存麦克风底噪 **`-58.5 dBFS`**、`<80 Hz` 低频能量仅 **`0.2%`**（SP92 硬件 DSP 已滤除工频底噪，无需额外软件 80 Hz 高通）。
- **PipeWire 全双工路由与 `systemd` 沙盒适配**：
  - 将 `input_device_hint / output_device_hint` 由 `"Yealink"` 切换为 **`"pipewire"`**（[config/settings.example.yaml](config/settings.example.yaml) 及 VM 生产配置），避免 PortAudio 直连 `hw:0,0` 导致 `24 kHz` `Dylan` TTS / `22.05 kHz` 提示音采样率冲突，实测 16 kHz 录音与 22.05/24 kHz 放音全双工零卡顿；
  - 修复 `systemd` `ProtectHome=true` 会一并隐藏 `/run/user` 导致 `voicebot` 无法接入 PipeWire socket 的问题，改为 **`InaccessiblePaths=/root /home` + `ReadWritePaths=/var/log/voicebot /run/user/999` + `DBUS_SESSION_BUS_ADDRESS`**（[deploy/debian/voicebot.service.example](deploy/debian/voicebot.service.example)），在保持同等目录隔离的前提下恢复完整 PipeWire 音频链路；
  - 将 `voicebot.service` 正式由 `--mode hub` 切换为 **`--mode all`**，已通过 `wpctl status` 验证 `PipeWire ALSA [python3.13]` 持续接入 `Yealink BT51:capture_MONO [active]`（播报音量默认设为 `0.55`、麦增益 `1.00`）。
- **N100 24 小时待机 CPU 40× 降耗修复 + `rms_db` 响度日志**：
  - 发现 `sherpa-onnx` KWS 在 `num_threads=2` 时因 ONNX Runtime 线程自旋空转导致待机占用 ~250% CPU；实测切换 **`num_threads=1`** 后单进程待机 CPU 骤降至 **`~3.8%`**（降耗 40 倍且推理更快），已同步更新默认值（[satellite/wakeword.py](satellite/wakeword.py)、[satellite/audio_listener.py](satellite/audio_listener.py)）；
  - 在 [satellite/audio_listener.py](satellite/audio_listener.py) 与 [hub/server.py](hub/server.py) 增加纯内存 `rms_db` 响度标量日志（写入 `wake_verify` / `utterance_processed` 元数据，绝不落盘音频），便于后续远场阈值微调。

- **客厅真机唤醒实测调优（含 Sonos 播歌背景音场景）**：
  - 针对真实远场口语与 Sonos 外放播歌（音量 30，信噪比逼近 `0 dB`）场景，将 `keywords.txt`（[models/wakeword/keywords.example.txt](models/wakeword/keywords.example.txt)）调优至 **`:2.5 #0.12`** 并补充 `@小叮当` 6 组自然口语变体（`d īng/īn + d āng/ang/ān`），经模拟 `0 dB` 噪声实测可稳定命中；
  - 针对孤立唤醒词及背景音乐遮盖首字（如实测“小订单”“小金丹”“在叮当”）导致 `Qwen3-ASR` 二阶段误拦，在 [hub/server.py](hub/server.py) `_wake_matches_asr` 中扩展近音与核心词（`叮当/丁当`）正则放行，继续拦截“小铃铛”与歌词/电视无关语音；
  - 在 [satellite/audio_listener.py](satellite/audio_listener.py) 播完 `wake_ding.wav` 后增加 `0.12s` 蓝牙尾音清空等待再排空缓冲，防止提示音尾音混入指令首字。

### 12. 二阶段唤醒核验（`Qwen3-ASR` 防误触）+ 后台触发频率与纠正率统计
- **二阶段核验**（[common/protocol.py](common/protocol.py)、[satellite/audio_listener.py](satellite/audio_listener.py)、[hub/server.py](hub/server.py)）：
  - Satellite 新增纯内存 **1.5 秒环形预录音缓冲**（`pre_roll_sec: 1.5`，绝不落盘）；
  - 当本地 KWS 触发时（`verify_wake_with_asr: true`），在响“叮”和压低 Sonos 之前，先经 `WAKE_VERIFY` 将预录音送 Mac Studio `Qwen3-ASR`（~100 ms）复核；
  - 确认为真实唤醒才放行响“叮”与 Ducking；若为电视/歌曲近似误触（如“小铃铛”），直接返回 `RETURN_IDLE` 静默丢弃；Mac 离线时自动 Fail-Open 放行兜底。
- **后台统计接口**（`GET http://127.0.0.1:8765/api/v1/stats/wake`）：
  - 基于脱敏日志 `/var/log/voicebot/events.jsonl` 持久化统计总 KWS 触发次数、核验放行/拦截数、**误唤醒纠正率（`correction_rate_pct`）**、平均核验耗时、近 24 小时触发频率、按唤醒词分项统计，以及最近 10 条被拦截的误触详情（含 `Qwen3-ASR` 实际听到的文本）。

### 11. 唤醒词体验升级：一句话连说（One-Shot）+ 逐词独立阈值 + Debounce + `SIGHUP` 热重载
- **一句话连说（One-Shot）**（[satellite/audio_listener.py](satellite/audio_listener.py)、[hub/router.py](hub/router.py)、[hub/server.py](hub/server.py)）：
  - 唤醒触发后新增 `0.35s` 续说探测（`one_shot_probe_sec`）：若用户紧接唤醒词继续说指令（如“小叮当，把客厅夜灯关了”），自动跳过阻塞“叮”声无缝续录，并由 Hub 剥离句首唤醒词前缀直接执行；若用户喊完停顿，则照常响“叮”等待指令；仅喊唤醒词无后续内容时自然回应“我在，请说。”并进入 `FOLLOW_UP` 窗口。
- **配置化、逐词阈值与热重载**（[satellite/wakeword.py](satellite/wakeword.py)、[models/wakeword/keywords.example.txt](models/wakeword/keywords.example.txt)）：
  - 将 `keywords_score`、`debounce_sec`（`0.8s` 防重复连触冷却）、`one_shot_enabled`、`one_shot_probe_sec` 全部配置化至 `settings.yaml`；
  - `keywords.txt` 启用 `sherpa-onnx` 原生逐词独立调参（4 字词 `#0.25`，3 字词“小叮当” `#0.30`）；
  - 注册 `SIGHUP` 信号处理器，修改 `keywords.txt` 后执行 `kill -HUP` 即可热重载唤醒词，无需重启 Hub。

### 10. STT 语音识别引擎升级为 `Qwen3-ASR-1.7B-8bit` + 双模型日间保活
- 同机盲测对比 `mlx-community/whisper-large-v3-turbo` vs `mlx-community/Qwen3-ASR-1.7B-8bit`：
  - 推理速度提升 **2–3 倍**（热态 `104–162 ms` vs Whisper `210–318 ms`）；
  - 中文家居专有名词准确度显著提升（如“浴霸”一字不差，修复 Whisper 的“预霸”错字），原生支持 20+ 种方言与带口音普通话，且中英混读格式更规范。
- 升级 [mac_server/stt_service.py](mac_server/stt_service.py)、[mac_server/config.py](mac_server/config.py)、[mac_server/app.py](mac_server/app.py) 与 `.env`：
  - 默认切换 `STT_ENGINE=qwen3_asr`（`mlx-community/Qwen3-ASR-1.7B-8bit`），保留 `mlx_whisper`（`whisper-large-v3-turbo`）作为 `.env` 一行切回与加载异常自动兜底；
  - 保留内存 RMS/峰值能量门限防静音幻觉；
  - 将 STT 与 TTS 一并纳入 `06:00–24:00` 的 20 分钟空闲保活调度，彻底消除白天闲置后的冷换入延迟。

### 9. Mac Studio `Qwen3-TTS` 日间定时保活（防长空闲内存页换出）
- 在 [mac_server/config.py](mac_server/config.py)、[mac_server/tts_service.py](mac_server/tts_service.py)、[mac_server/app.py](mac_server/app.py) 与 `.env` 新增定时静音保活调度：
  - 仅在 **`06:00–24:00`** 生效（`TTS_KEEPWARM_START_HOUR=6`、`TTS_KEEPWARM_END_HOUR=24`），凌晨 `00:00–06:00` 完全不唤醒；
  - 仅当距离上次真实 TTS 合成空闲超过 **20 分钟**（`TTS_KEEPWARM_INTERVAL_MIN=20`）时，才以非阻塞锁（绝不抢占真实用户请求）执行一次单字静音前向推理（约 250 ms，音频不落盘不播放），避免隔夜或长时间未用后首句开口出现 ~7s 换入延迟；
  - `/health` 新增 `tts.keepwarm` 状态字段便于观测。

---

## 2026-12-29

### 1. 方案审阅与工程骨架初始化（v2 方案落地）
- **文档修订**：将 10 项审阅改进整合进 [DESIGN.md](DESIGN.md)（`sherpa-onnx` 纯离线唤醒、Sonos Ducking、PipeWire、FSM 状态机 + `FOLLOW_UP` 二次确认窗口、三层低延迟优化、HA 双层白名单、Mac Studio 鉴权与降级、Satellite/Hub 轻协议解耦、脱敏元数据日志）。
- **代码骨架**：创建 `common/`、`satellite/`、`hub/`、`tools/`、`mac_server/`、`config/`、`scripts/`、`deploy/` 与 `main.py`。

### 2. Mac Studio（`<MAC_STUDIO_IP>`）算力服务上线
- 独立 Python 3.11 虚拟环境 `.venv-mac`，服务监听 `0.0.0.0:8900`（避开本机 `8000 / 8443 / 18000`）。
- **STT**：`mlx-community/whisper-large-v3-turbo` 纯内存解码推理，离线启动 `HF_HUB_OFFLINE=1`；实测短句转写约 **190–380 ms**。
- **LLM 代理**：对接本机 `omlx-server`（`http://127.0.0.1:18000/v1`），初始测试 `gemma-4-e4b-it-8bit` 后切换为 **`MainLLM`**（显著提升工具调用准确度与同音错字纠偏能力）。
- **安全隔离**：配置强随机 `Bearer Token`（`.env` 权限 `600`），`MAC_SERVER_ALLOWED_IPS` 精确收敛为 `127.0.0.1,::1,<VM_IP>`。
- **断电自愈升级**：由用户级 `LaunchAgent` 升级为系统级 `/Library/LaunchDaemons/com.smartbaby.mac-server.plist`（[deploy/macos/install_launchdaemon.sh](deploy/macos/install_launchdaemon.sh)），内置最长 120 秒等待外接存储挂载循环，实现断电来电无需登录桌面自动拉起。

### 3. N100 Debian 13 VM（`<VM_IP>`）底座与断电自愈加固
- **网络与系统**：强制固定内网 DNS 为 `<LAN_DNS_IP>`（`/etc/dhcpcd.conf` 加 `nohook resolv.conf` + `/etc/resolv.conf` `chattr +i` 防覆写）；时区修正为 `Asia/Shanghai`；预设 `/etc/modprobe.d/disable-usb-autosuspend.conf`（`autosuspend=-1`）。
- **最小权限与音频栈**：安装 PipeWire / WirePlumber / PortAudio / libsndfile / logrotate；创建无 `sudo` 系统用户 `voicebot`（仅属 `audio` 组）并启用 `loginctl enable-linger voicebot`。
- **冷启动加固**：`voicebot.service` 配置 `After/Wants=network-online.target user@999.service`、`Environment=XDG_RUNTIME_DIR=/run/user/999`、`Restart=always`、`StartLimitIntervalSec=0` 及 systemd 严格沙盒（`NoNewPrivileges`、`ProtectSystem=strict`、`InaccessiblePaths=/root /home`）；Hub 新增 Sonos 晚启动 60 秒后台补拉循环。
- **离线唤醒与 VAD**：部署 `sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01` 与 `silero_vad.onnx`；在原有 `小宝小宝`、`小花小花` 基础上新增 **`小叮当`** 并通过实测唤醒校验。

### 4. Sonos 适配器全功能与三层音源升级（[tools/sonos_tool.py](tools/sonos_tool.py)）
- 自动纳管家中 **`sonos-客厅`** 与 **`sonos-卧室`**。
- 支持快通道免 LLM 控播（约 **218–287 ms**）、精确音量、静音、自然中文状态播报、重复暂停幂等容错、睡眠定时、多房间编组/全屋同步/取消联动、播放模式切换与唤醒 Ducking。
- **三层音源统一与优先级**：
  - 自动模式（`source=auto`）：**`Sonos 播放列表（43 个） > 云端收藏夹（Apple Music 19 个 > 网易云音乐 13 个 > QQ 音乐 1 个 > 其他） > 本地 NAS 曲库（25,445 首歌 / 3,945 专辑 / 15 个 .m3u）`**；
  - 支持显式点名来源过滤（`sonos_playlist / favorites / apple_music / netease / qq_music / local_nas`）；
  - 修复 `DidlFavorite.reference` 解包以兼容 Apple Music 专辑/歌单与电台流；内置中英古典/艺人别名展开（如 `巴赫→bach`）；修复多轮连续点歌时短期记忆未标注工具记录导致的口头假执行问题。

### 5. Home Assistant 双层白名单接入（[tools/ha_tool.py](tools/ha_tool.py)、[tools/info_tool.py](tools/info_tool.py)）
- 对接 `http://<HA_IP>:8123`（令牌仅存 VM `chmod 600` 的 `settings.yaml`），严格仅放行已确认的 **8 个设备 + 1 个只读天气源**：
  - `LOW`：床头灯（开关/亮度/色温）、浴霸灯（开关/亮度/日光月光）、网关夜灯、浴霸换气、浴霸吹风、浴霸模式（待机/干燥/除雾）、空调（开关/模式/16–30℃限幅/风速）、只读天气 `weather.forecast_home`；
  - `CONFIRM`：浴霸暖风（`turn_on` 走 15 秒有效期语音二次确认，`turn_off` 永远 `LOW` 紧急直关）；
  - **坚决排除**：网关警戒布防/警报音、智能摄像机、未授权电源开关、未知用途 Zigbee 插座及硬禁止域（`lock / alarm_control_panel / hassio / shell_command / script / automation`）。

### 6. 静默安全与便利性全套测试（[TEST_PLAN.md](TEST_PLAN.md)、[scripts/run_silent_test_suite.py](scripts/run_silent_test_suite.py)）
- 执行 22 项静默自动化用例与宿主机安全隐私审计，**22/22 全通过**，并修复测试暴露的 3 处隐患：
  1. `mac_server/stt_service.py` 新增 RMS/峰值能量门限与 `no_speech_prob` 过滤，彻底根除 Whisper 静音幻觉（“字幕志愿者 杨栋梁”）；
  2. `tools/sonos_tool.py` 修复跨房间匹配优先级，显式房间名不再被默认房间抢先命中；
  3. `hub/router.py` 强化系统约束，严禁将未登记高危设备近似映射至白名单设备。

### 7. 本机 Firecrawl 联网搜索 + 详略策略（[tools/web_search_tool.py](tools/web_search_tool.py)）
- 对接本机自托管 **Firecrawl（`http://<MAC_STUDIO_IP>:3002/v2/search`）**（底层 SearXNG，单次检索约 500 ms），配置为**自动按需触发** + 两段式口语总结。
- 明确划分天气工具边界：**家里当下室外天气**走本地 HA `info_query`，**指定城市或明天/未来天气预报**走 `web_search`。
- 实现字数详略策略：默认 `concise`（≤50–60 字），用户要求“详细一点 / 展开说说”时自动切换 `detailed`（抓 6 条更长摘要并展开至 120–220 字）；新增二轮总结空输出兜底防止泄露原始检索摘要。

### 8. 高拟人本地 TTS 选型升级与分段流式边播边合 + Barge-in
- 对比试听 12 个离线音色（Matcha 中文/中英、Kokoro v1.1、MeloTTS 中英、VITS 凡尘、Qwen3-TTS 1.7B CustomVoice），最终保留 **5 号（`MeloTTS 44.1kHz 中英双语`）** 与 **8/9/10/11 号（`Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit` MLX GPU：`Vivian / Serena / Uncle_Fu / Dylan`）**，清理其余试听模型与临时环境。
- 当前启用 **11 号（`Dylan`）**，已同步重生成本地提示音 WAV 缓存至 VM，`.env` 一行配置即可在 5 / 8 / 9 / 10 / 11 之间热切换。
- **Barge-in 语音随时打断**：[satellite/state_machine.py](satellite/state_machine.py) 放行 `SPEAKING → WAKENED`，[satellite/audio_listener.py](satellite/audio_listener.py) 支持非阻塞播报期持续监测唤醒词（含 `0.4s` AEC 收敛保护，配置项 `barge_in: true`）。
- **按句分段流式合成 / 边播边合**：新增 [hub/text_split.py](hub/text_split.py)，升级 [common/protocol.py](common/protocol.py)、[hub/server.py](hub/server.py) 与 [satellite/hub_client.py](satellite/hub_client.py)；实测 200 字长回答 TTS 首句开口延迟（TTFA）由 **14.99 s 降至 2.19 s（提速 85%）**，总算力耗时降至 **5.69 s**，全程零断句卡顿，且中途喊“小叮当”立即发送 `BARGE_IN` 取消剩余句子合成。
