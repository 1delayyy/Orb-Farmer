@echo off
rem  Orb Farmer double-click launcher:
rem    - real console (not pythonw), script directory as CWD
rem    - window STAYS OPEN afterwards, so menus/errors can be read
rem  Extra args pass through:  OrbFarmer.cmd pick --now
cd /d "%~dp0"
set "PYCMD=python"
where python >nul 2>nul || set "PYCMD=py"
%PYCMD% "%~dp0questfarmer.py" %*
echo.
pause
