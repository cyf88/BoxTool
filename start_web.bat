@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动盒子批量管理工具...
python -m boxtool.web
pause
