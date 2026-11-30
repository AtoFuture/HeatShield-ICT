#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/heatshield-mobile"

if [ ! -d "node_modules" ]; then
  echo "[HeatShield Mobile] 首次启动，正在安装依赖..."
  npm install
fi

echo "============================================================"
echo "  HeatShield 移动端原生 App（React Native · iOS + Android）"
echo "  1) iPhone：用系统相机扫描下方二维码（需在 App Store 装 Expo Go）"
echo "  2) 安卓手机：用 Expo Go 扫描下方二维码即可真机运行"
echo "  3) 按 w 键可在浏览器直接预览移动端原生界面"
echo "============================================================"
npx expo start --lan
