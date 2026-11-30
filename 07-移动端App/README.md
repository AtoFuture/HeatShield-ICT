# HeatShield 移动端原生 App（iOS + Android）

本目录为基于 **React Native + Expo + TypeScript** 完全独立重写的双端原生作业 App，直接对接 HeatShield 后端调度服务（默认局域网 `18176` 端口），同时支持 **iOS** 与 **Android** 真机运行与独立安装包构建。

## 核心原生功能

1. **今日巡检（Tasks）**：实时同步主管端下发的避晒排班、当前气温与热暴露评级、支持 `1~3号队员` 切换、一键「开始巡检 / 完成本站」带原生震动反馈与自动推站、实时接收主管端下发与应急转派通知。
2. **避晒导航（Map）**：原生矢量绘制钱塘下沙真实路网 `最快 / 综合 / 低热避晒` 三条对比轨迹与林荫段标牌、沿程热暴露心电图对比、一键离线中文语音播报路线、一键唤起手机自带高德/苹果地图。
3. **防暑求助（Safety）**：高温不适 3 大症状一键上报调度台（强震动提醒）→ 自动定位最近城管爱心驿站并规划避晒路线 + 极简防暑速查（最多 3 条 1 句精简结论）。
4. **连接设置（Settings）**：自定义后端地址与一键连通测速、户外烈日强光高对比/大字模式开关、原生离线中文语音播报开关与试听。

---

## 一、5 秒真机运行（无需 Xcode / Android Studio）

1. 先确保电脑端 HeatShield 后端已用局域网模式启动：
   ```bash
   cd ../02-本地运行 && ./start-local.sh --lan
   ```
2. 启动移动端 App 开发服务：
   ```bash
   cd ../07-移动端App && ./start-app.sh
   ```
3. 手机与电脑连在同一 Wi-Fi：
   - **iPhone**：在 App Store 安装免费 **Expo Go** → 用系统相机扫描终端二维码即刻打开真机 App。
   - **安卓**：安装 **Expo Go** → 打开 Expo Go 扫描终端二维码即刻运行。
4. 进入底部 **「连接设置」**，确认服务地址为电脑局域网地址（例如 `http://10.150.140.182:18176`），点击 **「保存并测试连接」** 即可与电脑端主管调度台双向实时联动。

---

## 二、打出独立安装包（Android `.apk` / iOS `.ipa`）

### 方式 1：EAS 云端一键打包（无需本机装 Xcode 或 Android Studio）
```bash
cd heatshield-mobile
npx eas-cli login
# 打安卓真机可直接安装的 .apk
npx eas-cli build -p android --profile preview
# 打 iOS 真机安装包
npx eas-cli build -p ios --profile preview
```

### 方式 2：导出标准原生 `ios/` + `android/` 工程本地编译
```bash
cd heatshield-mobile
npx expo prebuild
# 之后可用 Xcode 打开 ios/HeatShield.xcworkspace 或 Android Studio 打开 android/
```
