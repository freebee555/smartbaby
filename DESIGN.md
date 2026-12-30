# 自制家庭智能音箱整套实现方案（v3 现行架构版）

> 每次升级与参数调优的完整历史见变更档案：[CHANGELOG.md](CHANGELOG.md)；验收测试方案见：[TEST_PLAN.md](TEST_PLAN.md)。

本方案基于现有硬件（**Yealink SP92 无线接收器版**、**N100 PVE 主机**、**M3 Ultra Mac Studio 96GB**、**Sonos 多房间音箱**、**Home Assistant** 及本机自托管 **Firecrawl**）构建。

核心思路为：**“两层算力解耦 + 前后端轻协议流式分离 + 统一工具总线 + 纯离线热切换唤醒词 + 全本地音频隐私闭环 + 严格双层权限隔离 + 断电自动恢复”**——N100 虚拟机作为 24 小时常驻的“耳目与安全网关”，Mac Studio 专心提供毫秒级 AI 算力与本地搜索能力，同时通过插件化适配器与 `room_id` 协议为全屋智能家居和多房间语音卫星预留零重构扩展能力。

---

## 一、 总体架构与设备分工

```text
[客厅/沙发旁]                   [N100 PVE：Debian 13 统一中枢 (<VM_IP>)]                 [M3 Ultra Mac Studio：纯算力 (<MAC_STUDIO_IP>)]
  Yealink SP92  ──无线Dongle──▶  [语音前端 Satellite (PipeWire)]
  (仅电源/充电)                   • sherpa-onnx KWS + Silero VAD + 断线重连
                                 • 显式 FSM + 边播边合流水线 + Barge-in 打断
                                        │  本地轻量 WS (room_id + PCM / 流式音频帧 / BARGE_IN)
                                        ▼  (单机走 127.0.0.1，未来多房间无痛扩展)
                                 [中枢网关 Hub (:8765)]                          ──STT (:8900)──▶ Qwen3-ASR-1.7B-8bit MLX (Whisper 备选; 能量门限防幻觉)
                                 • 唤醒联动 Sonos Ducking（压低/恢复音量）         ──LLM (:8900)──▶ oMLX (MainLLM, Function Calling)
                                 • 正则快通道 (Fast Path) + 房间短期记忆          ──TTS (:8900)──▶ Qwen3-TTS-1.7B MLX (11号 Dylan; 保留 5/8/9/10/11)
                                 • 按句切片流式 TTS + 详略自适应                  ──搜索 (:3002)─▶ 本机 Firecrawl /v2/search (SearXNG)
                                 • 双层白名单校验 + 风险分级 + 二次确认窗口
                                        │
                    ┌───────────────────┼───────────────────┬───────────────────┐
                    ▼                   ▼                   ▼                   ▼
             [适配器 1: Sonos]   [适配器 2: HA (<HA_IP>)] [适配器 3: 本地查询]  [适配器 4: 联网搜索]
             三层音源统一路由     严格 8 设备白名单     北京时间 / 日期 /     本机 Firecrawl 按需检索
             (列表>收藏>NAS)     + 风险分级 + 限幅     家里当前实时天气      + 二轮口语总结
```

| 层级 | 硬件/系统 | 核心职责 | 资源与安全定位 |
| :--- | :--- | :--- | :--- |
| **前端 + 中枢** | **Yealink SP92（+接收器款）** + **N100 PVE Debian 13 VM**（`<VM_IP>`，固定内网 DNS `<LAN_DNS_IP>`，`Asia/Shanghai`） | 1. 接收器 USB 直通进 VM，由 **PipeWire**（`voicebot` linger + `XDG_RUNTIME_DIR=/run/user/999`）接管<br>2. 运行纯离线 `sherpa-onnx` KWS + `Silero VAD` + FSM + Barge-in 打断<br>3. 唤醒后发“叮”声、异步压低 Sonos 音量并上传短音频<br>4. 运行中枢路由、正则快通道、按句流式 TTS 调度、Sonos/HA/Firecrawl 工具总线与断电自愈 | **24 小时常驻、最小权限隔离**：专用无 `sudo` 账号 `voicebot:audio`，`systemd` 严格沙盒；音频仅在内存流转，绝不落盘 |
| **纯算力后端** | **M3 Ultra Mac Studio（96GB）**（`<MAC_STUDIO_IP>`） | 1. **STT：** `Qwen3-ASR-1.7B-8bit`（MLX GPU，100–160ms，保留 `mlx-whisper` 一行备选；含内存能量门限防静音幻觉）<br>2. **LLM：** 本机 `oMLX`（`MainLLM`）经 `mac_server` 统一鉴权代理<br>3. **TTS：** `Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit`（当前 **11 号 `Dylan`**，保留 8/9/10/11 及 **5 号 `MeloTTS 44.1kHz 中英双语`**；STT+TTS 均含 `06:00–24:00` 20 分钟空闲静音保活防内存换出）<br>4. **Search：** 同机自托管 `Firecrawl`（`:3002/v2/search`）+ `SearXNG` | **纯内网受控算力节点**：系统级 `LaunchDaemon`（无需登录桌面自动拉起 + 等待外接存储挂载），`HF_HUB_OFFLINE=1`、`pmset sleep 0`、`Bearer Token` + IP 白名单（仅 `<VM_IP>` 与本机） |

---

## 二、 唤醒词、音频链路与 Barge-in 语音打断

### 1. 唤醒词设计（纯离线 + 改文本即热切换 + One-Shot 一句话连说）
- 采用纯离线 **`sherpa-onnx` Keyword Spotter**（`sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01`），支持在 `/opt/voicebot/models/wakeword/keywords.txt` 中为每个唤醒词单独设置 `:boost #threshold` 权重与阈值，并通过 `SIGHUP` 信号热重载无需重启服务；
- 当前已校验并同时挂载 3 个备选词：**`小宝小宝`**（`#0.25`）、**`小花小花`**（`#0.25`）、**`小叮当`**（`#0.30`），内置 `0.8s` Debounce 防连触冷却；
- **交互模式**：默认采用传统“喊唤醒词 → 立刻响‘叮’确认 + 压低 Sonos → 说指令”模式（`one_shot_enabled: false`，无额外续说探测延迟；代码侧仍保留 One-Shot 可配置开关随时开启）；
- **二阶段 `Qwen3-ASR` 防误唤醒开关与后台统计**（可配置 `verify_wake_with_asr`，当前客厅 3 米远场默认 `false` 以避免远场混响误拦并省去 ~200 ms 响“叮”延迟；若看电视出现误唤醒可随时切回 `true`）：保留纯内存 `1.5s` 预录音环形缓冲及 `GET /api/v1/stats/wake` 统计接口。

### 2. 音频链路、防回声与状态机（FSM）
- **音频层与断线自愈**：PortAudio 经 **`pipewire`** 虚拟设备统一接管 Yealink BT51（`6993:b204`）录放音（自动完成 16 kHz 收音与 22.05/24 kHz TTS 全双工重采样）；`/etc/modprobe.d/disable-usb-autosuspend.conf` + `/etc/udev/rules.d/99-yealink-no-autosuspend.rules` 永久禁用 USB 自动挂起；KWS 固定 `num_threads=1`（N100 待机仅 ~4% CPU）；`AudioListener` 内置 3 秒断线重连守护与纯内存 `rms_db` 响度日志。
- **Sonos 联动 Ducking**：播放音乐默认沿用 Sonos 当前音量不作改动；唤醒瞬间异步临时压低同房间 Sonos 音量至 `15`，对话结束后自动恢复原音量（即便是“暂停/停止音乐”指令也会在暂停后恢复原音量，避免下次播歌停留在 `15`；仅当用户显式下达调音量/静音指令时不回滚）。
- **VAD 强兜底**：`silero_vad.onnx`（经 `sherpa-onnx` 轻量化运行，无需 PyTorch），最长录音 9 秒、尾部静音 1.0 秒截断。
- **显式状态机与 Barge-in 随时打断**：

```text
IDLE ──(唤醒词)──▶ WAKENED (叮声 + Ducking) ──▶ LISTENING (VAD 收音)
  ▲                  ▲                                 │
  │                  │ (Barge-in: 中途喊唤醒词          ▼
  │                  │  sd.stop + 取消 Hub 剩余 TTS)   THINKING (STT → 快通道 / LLM → 工具)
  │                  └─────────────────────────┐       │
  │  ┌─────────(二次确认 / 追问：6s 免唤醒)── SPEAKING ◀┘ (按句流式边播边合)
  │  ▼
  │ FOLLOW_UP ──(收到回复)──────────────────────▶ THINKING
  └─────────(超时 / 异常 / 正常结束，恢复 Sonos)─────────┘
```

- `barge_in: true`（可一键配置开关）：首句播报保留 `0.4s` 硬件 AEC 收敛保护，后续句子 `0ms` 保护；中途喊“小叮当”立即掐断本地播放并向 Hub 发送 `BARGE_IN` 取消 Mac Studio 剩余句子合成，同时保持 Sonos 压低状态不反复跳变。

---

## 三、 低延迟与播报详略策略

1. **前置正则快通道（Fast Path）**：`config/fast_rules.yaml` 在 STT 后、LLM 前拦截高频指令（播放/暂停/切歌/音量增减/静音/全屋播放），配合本地预缓存 WAV 实现 **200–300 ms** 端到端响应。
2. **简单控制跳过二次 LLM 总结**：Sonos/HA/本地时间天气控制直接输出自然中文模板，仅 `web_search` 走二轮总结（并内置空摘要兜底防泄露原始检索文本）。
3. **按句分段流式 TTS（边播边合）**：[hub/text_split.py](hub/text_split.py) 将长回答按句切片，Mac Studio 合成完第 1 句立即推送开播，其余句子后台并发合成入队，**200 字长回答首句开口延迟从 ~15 秒压至 ~2.2 秒**且全程零卡顿。
4. **字数详略自适应**：日常问答默认简洁（≤ 50–60 字）；当用户明确说“详细一点 / 展开说说”时自动切换 `detail_level=detailed`，检索更多更长摘要并展开至 120–220 字口语讲述。
5. **高拟人多音色保留**：Mac Studio 保留 **11 号 `Dylan`（当前默认）**、**8 号 `Vivian`**、**9 号 `Serena`**、**10 号 `Uncle_Fu`**（`Qwen3-TTS-1.7B` MLX GPU）及 **5 号 `MeloTTS 44.1kHz 中英双语`**，修改 `.env` 一行即可切换。

---

## 四、 已接入适配器与权限边界

1. **Sonos 适配器（[tools/sonos_tool.py](tools/sonos_tool.py)）**：
   - 纳管 `sonos-客厅` 与 `sonos-卧室`，支持播放控制、精准设音量、跨房间路由、静音、中文状态查询、睡眠定时、多房间编组/全屋同步、循环模式与 Ducking。
   - **三层音源统一与默认优先级**：**`Sonos 播放列表（43） > 云端收藏夹（Apple Music > 网易云音乐 > QQ 音乐 > 其他） > 本地 NAS 曲库（2.5 万首）`**；支持显式指定平台过滤及中英关键词别名展开。
2. **Home Assistant 适配器（[tools/ha_tool.py](tools/ha_tool.py)）**：
   - 对接 `http://<HA_IP>:8123`，仅放行经确认的 **8 个设备**（床头灯、浴霸灯、网关夜灯、浴霸换气、浴霸吹风、浴霸模式、浴霸暖风、空调），支持 `get_state` 状态查询、亮度/色温/空调温度（16–30℃）安全限幅。
   - `浴霸暖风` 设为 **`CONFIRM`**（打开需 15 秒有效期语音二次确认，关闭永远 `LOW` 免确认紧急直关）；网关布防/警报、智能摄像机、未授权电源开关、未知 Zigbee 插座及高危域均**彻底排除**。
3. **本地信息与联网搜索（[tools/info_tool.py](tools/info_tool.py)、[tools/web_search_tool.py](tools/web_search_tool.py)）**：
   - 本地 `info_query` 负责北京时间、日期星期及**家里当前实时室外天气**（`weather.forecast_home`）；
   - 本机 `Firecrawl` `web_search` 在本地答不上来、或询问**指定城市/未来天气预报**、新闻、节假日、赛事时自动提炼脱敏关键词检索并二轮总结。

---

## 五、 安全、隐私、断电自愈与可观测性

1. **全本地音频隐私闭环**：语音转文字、意图理解、TTS 均在局域网完成，原始音频仅留存内存环形缓冲区，绝不落盘、绝不上传云端。
2. **工具与 HA 双层白名单**：无 `bash`/文件工具；HA 仅接受 `devices.yaml` 枚举别名 + `allowed_services` + 参数清洗（剥离恶意 `entity_id` 覆写），并禁止近似映射到非白名单设备。
3. **网络与 OS 最小权限**：Mac Studio 启用 `Bearer Token` + IP 白名单（仅本机与 `<VM_IP>`）；VM 进程以无 `sudo` 的 `voicebot:audio` 运行在 `systemd` 严格沙盒下；含密钥配置文件均为 `600`。
4. **断电自愈与离线降级**：Mac Studio 为系统级 `LaunchDaemon`（无登录自启 + 等外接盘挂载）；VM 固化 DNS、`Restart=always`、`StartLimitIntervalSec=0`、Sonos 60s 后台补拉；Mac 离线时自动播放本地 `offline.wav` 回落 `IDLE`。
5. **脱敏结构化日志**：`/var/log/voicebot/events.jsonl` 仅记录元数据与各阶段耗时（含 `first_tts_ms / tts_chunks / barge_in_cancelled`），经 `logrotate` 按 7 天滚动清理。

---

## 六、 落地进度总览

- ✅ **第二步（Mac Studio 算力服务）**：已完成（`Qwen3-ASR-1.7B-8bit` + `oMLX MainLLM` + `Qwen3-TTS Dylan` + `Firecrawl` + `06:00–24:00` 双模型保活 + 系统级 `LaunchDaemon`）。
- ✅ **第三步（Debian 13 中枢、Sonos 与流式/Barge-in）**：已完成（`voicebot.service` 常驻，Sonos 三层音源、分段流式 TTS、Barge-in 与断电自愈全部实测通过）。
- ✅ **第四步（Home Assistant 白名单、Firecrawl 搜索与静默安全测试）**：已完成（22/22 静默安全与只读便利性用例全通过）。
- ✅ **第五步（Yealink SP92 接入与全链路 `--mode all` 上线）**：已完成（BT51 `6993:b204` USB 防挂起 udev 规则 + PipeWire 全双工验证 + `systemd` 沙盒适配 + `num_threads=1` 降耗至 ~4% CPU + `voicebot.service --mode all` 常驻监听，现已可在客厅直接语音对话并微调最终唤醒词）。
