@echo off
rem Windows acilisinda calisir (Baslangic klasorundeki kisayol). Paneli acmaz; sistem arka planda calisir.
title Kivilcim otomasyon (bu pencere acik kaldikca sistem calisir)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" --no-browser
