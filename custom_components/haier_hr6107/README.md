# Haier HR-6107 Home Assistant 集成

将 `custom_components/haier_hr6107` 复制到 Home Assistant 配置目录的
`custom_components` 后重启，在「设备与服务」中添加 **Haier HR-6107**。

服务地址应填写运行软件终端的家庭网地址，例如 `http://10.10.1.3:8088`；
若后端启用了令牌认证，填入 `.hr6107_api_token`。

## 功能清单

- **实体**：501 来电二元传感器、通话/服务状态传感器、开门按钮（通话中可用，10 秒限频）。
- **iOS 锁屏交互推送（`v0.2.0`）**：
  - 通过 WebSocket 实时监听来电，向所有 `mobile_app_*` 发送 `time-sensitive`（时效性）通知，熄屏/锁屏状态必达。
  - 后端完成来电抓拍（`trigger=ring`）后，自动通过同一 `tag` 原地静默刷新通知并附带门口实时抓拍照片（使用 HA `async_sign_path` 短期签名 URL）。
  - 通知长按支持三个交互按钮：
    - **一键开门**（开启 Face ID / 锁屏密码验证 `authenticationRequired: true`）：自动执行 `接听 → 等待 0.8s → 开门 → 2s 后挂断`，并回推结果通知。
    - **查看画面**：直接跳转 `/door-key/door` 面板。
    - **拒接**：拒接当前来电或挂断当前通话。
- **HA 服务**：
  - `haier_hr6107.quick_unlock`：执行一键开门流程。
  - `haier_hr6107.test_notification`：发送一条带交互按钮的测试通知（可指定单台手机并附带最新抓拍照片）。
- **外网说明**：收通知在任意网络下均正常；若要在外网 4G/5G 下稳定加载通知抓拍照片和回传按钮动作，建议为 HA `external_url` 配置 HTTPS 域名反代。
