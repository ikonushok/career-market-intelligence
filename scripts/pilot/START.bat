@echo off
cd /d "%~dp0"
where py >nul 2>nul || goto fallback
for %%v in (3.14 3.13 3.12 3.11) do (
  py -%%v -V >nul 2>nul && (
    py -%%v -I start.py %*
    goto done
  )
)
:fallback
python -I start.py %*
:done
if errorlevel 1 pause
