@echo off
rem FPGA Studio simulation agent - keep this window open (minimise is fine).
cd /d "%~dp0"
title FPGA Studio Agent
python agent.py
echo.
echo Agent stopped. Press any key to close.
pause >nul
