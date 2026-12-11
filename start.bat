@echo off
title Topluluk pazarlama otomasyonu (bu pencere acik kaldikca sistem calisir)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"
if errorlevel 1 pause
