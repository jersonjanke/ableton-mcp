@echo off
rem Starts the terminal spike server without elevation.
rem Open this file from Explorer (or: explorer.exe "<path>\iniciar-servidor.cmd").
title Terminal spike (127.0.0.1:9879)
cd /d "%~dp0..\.."
uv run spikes\terminal\server.py %*
echo.
echo Servidor encerrado. Pode fechar esta janela.
pause >nul
