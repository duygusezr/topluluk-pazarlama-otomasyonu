@echo off
title Kivilcim otomasyon (bu pencere acik kaldikca sistem calisir)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"
if errorlevel 1 pause
