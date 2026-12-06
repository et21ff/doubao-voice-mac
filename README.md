# doubao-voice-mac

基于 **火山引擎官方豆包大模型流式语音识别（ASR 2.0）** 的极简 macOS 全局语音输入后台工具，完全通过 **Nix Flake** 隔离 Python 3.12 与所有依赖（无需任何全局 Python / Homebrew 安装）。

## 特性

- **Push-to-Talk 全局热键**：默认按住 **地球键 (`🌐` / `Fn`)** 开始说话，松手自动上屏；录音中按 `Esc`（或触发其他组合键）自动取消。
- **自动锁定 Mac 内置麦克风**：默认 `--mic builtin` 自动锁定 MacBook / Mac 内置麦克风，戴着 AirPods 听歌时说话**绝不触发蓝牙切换通话模式（HFP）**，音乐零卡顿、开口零延迟。
- **官方流式识别 + 通透玻璃悬浮预览条**：直连火山引擎 `api/v3/sauc/bigmodel_async` 双向流式接口（标点 + ITN 数字规范化 + DDC 语义顺滑）；屏幕底部居中通透毛玻璃胶囊（实时跟随 macOS 全局玻璃透明度 `NSGlassTintAmount` 与「降低透明度」设置）+ 4 柱实时声波律动，绝不抢占当前输入框焦点。
- **无痕自动上屏**：通过 `NSPasteboard` 完整快照 + `CGEvent` 发送干净的 `⌘V` 粘贴到任意输入框（终端 / Electron / IDE / 原生 App 全兼容），400ms 后自动还原原剪贴板内容（含图片与富文本）。
- **Nix Flake 完整封装**：支持一行 `nix run github:et21ff/doubao-voice-mac` 即开即用，并提供 `darwinModules.default` 与 `homeManagerModules.default`，可直接固化进你的 `nix-darwin` 或 `home-manager` 配置里做 `launchd` 开机自启（密钥文件保存在 `/nix/store` 外，不泄露）。

---

## 1. 配置火山引擎凭据

登录 **火山引擎控制台 → 豆包语音（语音技术）→ 流式语音识别大模型**（https://console.volcengine.com/speech/app），开通 **豆包流式语音识别模型 2.0**（或 1.0）后，将鉴权信息写入本地配置文件（支持**新版 API Key** 或**旧版 AppID + Access Token** 任意一种）：

### 方式 A：本地配置文件（推荐，适配 `nix run` 与 `launchd` 自启）

```bash
mkdir -p ~/.config/doubao-voice-mac && chmod 700 ~/.config/doubao-voice-mac
```

写入 `~/.config/doubao-voice-mac/volc.json`（建议 `chmod 600 ~/.config/doubao-voice-mac/volc.json`）：

**新版 API Key 写法：**
```json
{
  "api_key": "你的_API_Key",
  "resource_id": "volc.seedasr.sauc.duration"
}
```

**旧版 AppID + Access Token 写法：**
```json
{
  "app_key": "你的_APP_ID",
  "access_key": "你的_Access_Token",
  "resource_id": "volc.seedasr.sauc.duration"
}
```

> `resource_id` 说明：
> - 豆包流式大模型 **2.0**（按时长，默认）：`volc.seedasr.sauc.duration`
> - 豆包流式大模型 **1.0**（按时长）：`volc.bigasr.sauc.duration`
> - 并发版将 `.duration` 改为 `.concurrent` 即可。

### 方式 B：通过环境变量临时测试

```bash
# 新版 API Key
export VOLC_API_KEY="你的_API_Key"

# 或旧版双密钥
export VOLC_APP_KEY="你的_APP_ID"
export VOLC_ACCESS_KEY="你的_Access_Token"
```

---

## 2. 一行直接运行（无需 Clone）

```bash
# 1. 环境与火山鉴权自检（检查内置麦克风、辅助功能权限并实测流式握手）
nix run github:et21ff/doubao-voice-mac -- --check

# 2. 启动后台常驻语音输入（默认按住地球键 🌐 说话，锁定内置麦克风）
nix run github:et21ff/doubao-voice-mac

# 常用自定义示例
nix run github:et21ff/doubao-voice-mac -- --hotkey right_option
nix run github:et21ff/doubao-voice-mac -- --hud-style frosted
nix run github:et21ff/doubao-voice-mac -- --list-mics
```

---

## 3. 固化到 `nix-darwin` 或 `home-manager`

### `nix-darwin`

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    nix-darwin.url = "github:LnL7/nix-darwin";
    doubao-voice = {
      url = "github:et21ff/doubao-voice-mac";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { self, nixpkgs, nix-darwin, doubao-voice, ... }: {
    darwinConfigurations.<your-host> = nix-darwin.lib.darwinSystem {
      system = "aarch64-darwin";
      modules = [
        doubao-voice.darwinModules.default
        {
          services.doubao-voice = {
            enable = true;
            provider = "volcengine";
            hotkey = "globe";
            mic = "builtin";
            hudStyle = "auto";
            # 密钥文件保存在 /nix/store 外（也可指向 sops-nix / agenix 解密后的路径）
            volcConfigFile = "/Users/<you>/.config/doubao-voice-mac/volc.json";
          };
        }
      ];
    };
  };
}
```

### `home-manager`

```nix
{
  imports = [ inputs.doubao-voice.homeManagerModules.default ];

  services.doubao-voice = {
    enable = true;
    provider = "volcengine";
    hotkey = "globe";
    mic = "builtin";
    hudStyle = "auto";
    volcConfigFile = "/Users/<you>/.config/doubao-voice-mac/volc.json";
  };
}
```

---

## macOS 一次性权限与地球键设置

1. **系统设置 → 隐私与安全性**：为你的终端 App（或 `launchd` 实际执行的二进制路径）授予：
   - **麦克风**（采集语音）
   - **辅助功能（Accessibility）**（监听全局热键 + 模拟 `⌘V` 自动上屏）
   - **输入监控（Input Monitoring）**（部分 macOS 版本创建 `CGEventTap` 需要此项）
2. **地球键 (`🌐` / `Fn`) 推荐设置**：
   - 到 **系统设置 → 键盘 → 按下 🌐 键以** 改为 **「无操作」**，避免松开地球键时弹出表情符号框或切换输入法；
   - 如果安装了微信 / 微信输入法等同样默认占用 `Fn / 地球键` 的工具，请关闭它们的语音输入快捷键以避免冲突。

---

## 常用参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--provider` | `volcengine` | ASR 后端（`volcengine` 官方 / `doubaoime` 旧逆向协议） |
| `--hotkey` | `globe` | 按住说话的全局热键（`globe`, `fn`, `right_option`, `left_option`, `right_command`, `right_shift`, `right_control`, `f5`, `f6`, `f18`, `f19`） |
| `--mic` | `builtin` | 麦克风选择：`builtin`（锁定 Mac 内置麦克风）/ `default`（系统默认）/ 设备名关键词或编号 |
| `--list-mics` | — | 列出当前所有可用麦克风及将选用的设备后退出 |
| `--hud-style` | `auto` | 悬浮预览条材质（`auto` 跟随全局透明度 / `glass-clear` / `glass-regular` / `frosted` / `none`） |
| `--volc-config` | `~/.config/doubao-voice-mac/volc.json` | 火山凭据配置文件 |
| `--volc-resource-id` | `volc.seedasr.sauc.duration` | 火山资源 ID（2.0 / 1.0 / 并发版） |
| `--no-punctuation` | 关闭 | 禁用自动标点 |
| `--no-itn` | 关闭 | 禁用数字/日期规范化 |
| `--no-ddc` | 关闭 | 禁用语义顺滑（去口语语气词） |
| `--no-sound` | 关闭 | 关闭开始/结束轻提示音 |
| `--no-restore-clipboard` | 关闭 | 粘贴后不还原原剪贴板 |
| `--restore-delay` | `0.40` | 粘贴后延迟还原剪贴板秒数 |
| `--use-proxy` | 关闭 | 允许走系统代理（默认直连低延迟，避免 SOCKS 代理冲突） |
| `--check` | — | 自检环境与火山鉴权握手后退出 |
| `-v / --verbose` | — | 输出详细调试日志 |

---

## License

[MIT](./LICENSE)
