@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist .venv (
    echo [1/4] 创建虚拟环境...
    python -m venv .venv || goto :err
)

echo [2/4] 安装依赖...
call .venv\Scripts\activate.bat
pip install -q -r requirements.txt pyinstaller || goto :err

echo [3/4] 打包...
pyinstaller --noconfirm PeriphBattery.spec || goto :err

echo [4/4] 组装便携包...
python package.py || goto :err

echo.
echo 便携包：dist\PeriphBattery-便携版.zip
echo 请将便携包完整解压到普通用户目录后运行，低完整性的构建目录可能无法使用托盘。
pause
exit /b 0

:err
echo.
echo 构建失败，请检查上面的报错。
pause
exit /b 1
